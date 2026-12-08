# CLAUDE.md — incident-ingestion

This file provides guidance to Claude Code (claude.ai/code) when working in `incident_management/incident-ingestion/`. Project-wide conventions are in [../CLAUDE.md](../CLAUDE.md).

## Purpose

Takes in incident signals (alerts, metrics, logs) and normalizes them into incident records for downstream processing. The first source is `../incident-simulator/` output: `metrics.prom` (OpenMetrics, backfillable into Prometheus), `metrics.json` (Prometheus query_range matrix), and `logs.ndjson` (one JSON log per line; target index pattern `logs-payments-*`). TODO: confirm schema and output destination.

## Commands

TODO: how to install, run, and (where relevant) test this component.

## Structure

TODO: key modules and how they fit together.
