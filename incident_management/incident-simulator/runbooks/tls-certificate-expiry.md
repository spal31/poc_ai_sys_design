# TLS Certificate Expiry

| Field | Value |
|---|---|
| Runbook ID | tls-certificate-expiry |
| Severity | SEV1 |
| Services | payment-api, payment-service |
| Owner | payments-edge |
| Related runbooks | high-5xx-error-rate, dns-resolution-network-partition, bad-deployment-config-drift |

## Symptoms

- External clients fail TLS handshakes on payment-api `:8443`. Requests never reach the app, so `api_requests_per_second{service="payment-api"}` drops sharply instead of 5xx rising.
- If an internal (mTLS/gRPC) cert expired: payment-api → payment-service calls fail with `x509: certificate has expired or is not yet valid`, and `http_5xx_rate_percent` jumps to about 100%.
- Onset is a hard step change at an exact timestamp (the cert's `notAfter`), with no gradual degradation.
- Note: certificate metrics come from standard exporters (blackbox_exporter, cert-manager).

## Diagnostic Queries

### Metrics (PromQL)

```promql
# Days until expiry (alert at < 14d warn, < 3d page)
(probe_ssl_earliest_cert_expiry{instance=~".*:8443"} - time()) / 86400

# cert-manager managed certs
(certmanager_certificate_expiration_timestamp_seconds{namespace="payments"} - time()) / 86400
certmanager_certificate_ready_status{namespace="payments", condition="False"}

# Handshake failures
probe_success{job="blackbox-https", instance=~".*:8443"}

# Domain impact: traffic cliff or 5xx step
api_requests_per_second{service="payment-api"}
http_5xx_rate_percent{service="payment-api"}
```

CLI: `openssl s_client -connect <payment-api-host>:8443 -servername <host> </dev/null 2>/dev/null | openssl x509 -noout -dates -issuer`

### Logs (Elasticsearch)

Index pattern: `logs-payments-*`

KQL:
```
message:("certificate has expired" or "x509" or "handshake failure" or "PKIX path validation failed")
```

Query DSL:
```json
{
  "query": {
    "bool": {
      "filter": [ { "range": { "timestamp": { "gte": "now-1h" } } } ],
      "should": [
        { "match_phrase": { "message": "certificate has expired" } },
        { "match_phrase": { "message": "handshake failure" } },
        { "match_phrase": { "message": "PKIX path validation failed" } },
        { "match": { "error": "x509" } }
      ],
      "minimum_should_match": 1
    }
  },
  "aggs": {
    "by_service": { "terms": { "field": "service" } },
    "first_seen": { "min": { "field": "timestamp" } }
  }
}
```

## Root Causes

Ranked from most to least likely:

1. **cert-manager renewal failed** (ACME challenge blocked, issuer credentials expired, rate limit). Confirm: `certmanager_certificate_ready_status{condition="False"}` and `kubectl describe certificate -n payments` shows the failure reason.
2. **Manually managed cert not rotated.** Confirm: the cert has no cert-manager owner, and `notAfter` equals the onset time.
3. **Renewed secret not reloaded** by the running process (Go payment-api or JVM keystore cached at startup). Confirm: the secret's cert is valid but the served cert (openssl) is the old one.
4. **Intermediate CA expired or chain incomplete.** Confirm: the leaf is valid but `openssl verify` fails on the chain.
5. **Clock skew** on nodes (`not yet valid`). Confirm: `node_timex_offset_seconds` greater than 1s.

## Remediation Steps

### Immediate mitigation

1. Force renewal: `kubectl cert-manager renew -n payments <cert-name>` (or delete the Certificate's secret to trigger reissue).
2. If renewal is blocked, install an emergency cert from the backup CA into the TLS secret: `kubectl create secret tls <name> --cert=... --key=... -n payments --dry-run=client -o yaml | kubectl apply -f -`
3. Restart the consumers so they load the new cert: `kubectl rollout restart deploy/payment-api deploy/payment-service -n payments`.
4. Do not disable TLS verification on internal clients as a workaround.

### Permanent fix

- Manage every cert with cert-manager, `renewBefore: 720h` (30 days), and alerts at 14 and 3 days remaining.
- Enable hot reload of certs (file watch) in payment-api and payment-service.
- Add a blackbox probe for every TLS endpoint, including internal gRPC `payment-service:8081`.
- Example Certificate change:

```diff
--- deploy/payment-api-certificate.yaml
+++ deploy/payment-api-certificate.yaml
 spec:
   duration: 2160h
-  renewBefore: 24h
+  renewBefore: 720h
```

- Rollback: if the new cert breaks clients (for example, a chain change), reapply the previous secret version from the secret store. That only works while the old cert is still valid.

## Verification

- `probe_ssl_earliest_cert_expiry - time()` greater than 30 days on all endpoints.
- `probe_success == 1`, and no `x509` logs for 15 minutes.
- `api_requests_per_second` back to baseline and `http_5xx_rate_percent < 0.5`.
