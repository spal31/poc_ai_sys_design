# CLAUDE.md — eval

This file provides guidance to Claude Code (claude.ai/code) when working in `incident_management/eval/`. Project-wide conventions are in [../CLAUDE.md](../CLAUDE.md).

## Purpose

Evaluation of agent output quality against labeled scenarios. The labels are `../incident-simulator/sample-output/<scenario>/ground_truth.json`: `root_cause`, `key_evidence`, `red_herrings`, `expected_runbooks`, and `expected_remediation` (file, key, current, proposed). Proposed values are reasonable targets, not exact answers (runbooks may suggest different sizes), so score ranges and direction, not exact matches. TODO: confirm metrics and how to run an eval.

## Commands

TODO: how to install, run, and (where relevant) test this component.

## Structure

TODO: key modules and how they fit together.
