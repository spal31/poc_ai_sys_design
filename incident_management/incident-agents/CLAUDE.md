# CLAUDE.md — incident-agents

This file provides guidance to Claude Code (claude.ai/code) when working in `incident_management/incident-agents/`. Project-wide conventions are in [../CLAUDE.md](../CLAUDE.md).

## Purpose

LLM-powered agents that perform root cause analysis and propose remediations (config diffs, runbook steps). Inputs come from `../incident-simulator/`: telemetry in `sample-output/<scenario>/` (`metrics.json`, `metrics.prom`, `logs.ndjson`, `manifest.json`) and context in `topology/services.yaml`, `configs/`, `runbooks/`. Never give agents `ground_truth.json`. TODO: confirm agent framework, tools, and guardrails.

## Commands

TODO: how to install, run, and (where relevant) test this component.

## Structure

TODO: key modules and how they fit together.
