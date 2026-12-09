---
name: kfp-monitoring-rules
description: Apply exact KFP 360-degree monitoring validation rules, 3-tier Peer/Subordinate thresholds, Accounting Excel/Sheet authority, cycle verification, and persistent BUG-06 metadata handling.
---

# KFP Monitoring Rules

## Purpose
Ensure changes to monitoring scans, issue detection, single-team rescans, and snapshot persistence preserve HR business rules and metadata integrity.

## When to Use
- Editing `src/collection_monitoring.py`, `src/monitoring_dashboard.py`, `src/team_member_sync.py`, `src/account_data.py`, or `config/spreadsheet_cycles.json`.
- Adding a new `Issue Type` or modifying Peer/Supervisor/Subordinate completion criteria.
- Debugging cross-team direct reports, snapshot reload/rescan behavior, or registry lookups.

## Core Rules & Invariants
1. **3-Tier Completion Matrix (`resolve_member_requirements`)**:
   - `0` direct reports: `>= MIN_PEER_COUNT` (`5`) Peers, `0` Subordinates.
   - `1` direct report: `>= MIN_PEER_COUNT_ONE_SUBORDINATE` (`4`) Peers, `>= 1` Subordinate.
   - `>= 2` direct reports: `>= MIN_PEER_COUNT_MULTI_SUBORDINATE` (`1`) Peer, `>= MIN_SUBORDINATE_COUNT_IF_MANAGER` (`2`) Subordinates.
   - Supervisor: `== EXACT_SUPERVISOR_COUNT` (`1`), exempting `NO_SUPERVISOR_TEAMS` (`CEO`).
2. **Strict Cycle & Status Rules**:
   - Never infer round from spreadsheet title (`KFP_Team_Evaluations2_`).
   - Only `status == "ACTIVE"` counts; `"INACTIVE"` is ignored; other-year/other-round rows are ignored.
   - Missing row-level round requires `config/spreadsheet_cycles.json` `verified: true` & `contains_multiple_rounds: false`; otherwise raise `UNVERIFIED_EVALUATION_ROUND`.
3. **Accounting Authority (`src/account_data.py`)**:
   - Always preserve leading zeros; reject uncached formulas (`FORMULA_NO_CACHE`), scientific/decimal numeric ambiguity (`AMBIGUOUS_NUMERIC_ID`), and malformed IDs (`MALFORMED_EMPLOYEE_ID`). Never log employee PII.
4. **Metadata Persistence Across Restarts (`R-05` / `BUG-06`)**:
   - `save_monitoring_reports_locally()` writes CSVs and `run_summary_<ts>.json` atomically (`os.replace`) with `"monitoring_metadata"` (`version: 1`, `scan_params`, `global_direct_reports`).
   - `load_monitoring_snapshot()` validates metadata via `parse_monitoring_metadata()`.
   - `rescan_single_team_into_snapshot()` raises `TeamRescanError` if metadata is `"malformed"` (unless explicitly overridden) or if missing with `require_metadata=True`. On legacy `"legacy_missing"` snapshots without explicit overrides, emit `metadata_warnings` and do **not** write fabricated `scan_params` or partial `global_direct_reports` to disk.
5. **Registry Lookup (`BUG-05`)**: Support both flat `{team: {"spreadsheet_id": ...}}` and nested `{"teams": {...}}` registry formats.
6. **Roster Sync (`src/team_member_sync.py`)**: Never promote evaluator-only IDs into `team_member`.
7. **Timezone (`BUG-02` / `BUG-11`)**: Use `now_phnom_penh()` (`UTC+7`) for all timestamps and run IDs.

## Implementation Steps
1. Verify threshold config constants in `src/config.py`.
2. Emit new issues via `_build_issue(...)` (`ISS-xxxxx` numbering) and decide whether `emp_key` joins `invalid_issue_emps`.
3. When rescanning or removing teams (`rescan_single_team_into_snapshot`, `remove_team_from_registry_and_snapshot`), preserve verified `scan_params` and `global_direct_reports`.
4. Validate metadata changes with `validate_scan_params` and `validate_global_direct_reports`.

## Required Tests & References
- Run `.venv\Scripts\python.exe -m unittest tests.test_collection_monitoring tests.test_monitoring_dashboard tests.test_p0_1_hardening -v`.
- Key files: `src/collection_monitoring.py`, `src/monitoring_dashboard.py`, `src/team_member_sync.py`, `src/account_data.py`, `docs/architecture/BUSINESS_LOGIC.md`, `docs/architecture/DATA_MODEL.md`.
