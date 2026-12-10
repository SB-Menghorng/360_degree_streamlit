# Business Logic — KFP 360-Degree Evaluation System

All rules below reflect the **actual verified implementation** in `src/`.

## 1. Employee ID & Employment Authority (`src/account_data.py`)

- **Authoritative Working List**: Accounting Department Excel (`.xlsx` in `data/account_excel/`, ignoring temporary `~$*.xlsx` lock files) or Accounting Google Sheet (`ACCOUNT_SPREADSHEET_ID`).
- **ID Validation (`validate_employee_id`)**:
  - Rejects blank cells (`BLANK`), uncached formulas (`FORMULA_NO_CACHE`), scientific notation (`1.23E+05`) or decimal floats (`AMBIGUOUS_NUMERIC_ID`), and non-standard formats (`MALFORMED_EMPLOYEE_ID`).
  - Preserves leading zeros strictly across Excel shared strings, inline strings, and `number_format` zero-padding.
- **Employment Classification (`classify_employment_status`)**:
  - `WORKING` if normalized ID is in `working_ids`.
  - `NOT_WORKING` if valid ID format is NOT in `working_ids` (excluded from team completion denominators).
  - `UNKNOWN` if ID itself is blank/malformed.

## 2. Monitoring Thresholds & Direct Reports (`src/collection_monitoring.py`)

- **3-Tier Member Evaluation Matrix (`resolve_member_requirements`)**:
  Based on `effective_direct_reports_count = len(global_direct_reports_for_emp | valid_subordinate_eval_ids)`:
  1. `0` direct reports: requires `>= MIN_PEER_COUNT` (default `5`) Peers, `0` Subordinates.
  2. `1` direct report: requires `>= MIN_PEER_COUNT_ONE_SUBORDINATE` (default `4`) Peers, `>= 1` Subordinate.
  3. `>= 2` direct reports: requires `>= MIN_PEER_COUNT_MULTI_SUBORDINATE` (default `1`) Peer, `>= MIN_SUBORDINATE_COUNT_IF_MANAGER` (default `2`) Subordinates.
- **Supervisor Rule**: Requires `== EXACT_SUPERVISOR_COUNT` (default `1`) active `Supervisor` row, unless the member's team is in `NO_SUPERVISOR_TEAMS` (default `("CEO",)`).
- **Cross-Team Direct Reports**: `compute_global_direct_reports()` aggregates working subordinates across all accessible `team_member` tabs, supplemented by `extra_direct_reports` (e.g., `extract_direct_reports_from_users_df()`) and persisted `monitoring_metadata.global_direct_reports` (`R-05` / `BUG-06`).
- **Auto-Subordinate Derivation**: When `auto_derive_subordinates=True`, global direct reports count toward `effective_sub_count` and trigger `N/A (PASS)` / `PASS` without requiring manual `Subordinate` rows when applicable.

## 3. Cycle, Status & Uniqueness Rules (`src/collection_monitoring.py`)

- **Cycle / Round Isolation (`resolve_row_evaluation_round`)**:
  - Default cycle: `DEFAULT_EVALUATION_YEAR = "2026"`, `DEFAULT_EVALUATION_ROUND = 2`.
  - Never infers evaluation round from spreadsheet filename/title.
  - Rows missing `year` emit `MISSING_EVALUATION_YEAR` and are excluded from completion. Rows matching another year are ignored.
  - Rows missing an explicit `evaluation_round` / `round` are accepted into Round 2 **only** when `config/spreadsheet_cycles.json` explicitly marks that `spreadsheet_id` with `verified: true` and `contains_multiple_rounds: false`; otherwise `UNVERIFIED_EVALUATION_ROUND` is raised.
- **Status Normalization**: Only rows with `status == "ACTIVE"` (case-insensitive) count toward completion. `"INACTIVE"` rows are ignored; blank/unknown statuses emit `MISSING_RELATIONSHIP_STATUS` / `UNKNOWN_RELATIONSHIP_STATUS`.
- **Relationship Normalization**: Canonical types are `Peer`, `Supervisor`, `Subordinate`. Known spelling variants (e.g., `Suppervisor`, `Sabodinate`) are normalized with a non-blocking `NORMALIZED_RELATIONSHIP_TYPE` warning; unknown values emit `UNKNOWN_RELATIONSHIP_TYPE`.
- **Monitoring Deduplication**: Evaluated per 5-tuple `(year, round, employee_user_id, evaluator_user_id, relationship_type)`. Duplicate active rows emit `DUPLICATE_RELATIONSHIP`. Additionally, the same `(employee_user_id, evaluator_user_id)` appearing under multiple distinct `relationship_type` values emits `DUPLICATE_EVALUATOR_PAIR`, and duplicate normalized `user_eng_name` values across multiple IDs in `team_member` emit `DUPLICATE_ROSTER_NAME`.
- **Name Alignment & Formula-Error Checks (`src/core/identifiers.py`, `src/collection_monitoring.py`, `src/team_member_sync.py`)**:
  - `team_member.user_eng_name` and `master_evaluations` (`employee_name`, `evaluator_name`) are validated against the global `team_member` roster (with Accounting/snapshot fallback when `team_member` is broken or absent).
  - Spreadsheet formula error tokens (`#REF!`, `#N/A`, `#ERROR!`, `#VALUE!`, `#NAME?`, `#DIV/0!`, `#NUM!`, `#NULL!`, `#GETTING_DATA`, `#SPILL!`, `#CALC!`) emit `BROKEN_ROSTER_NAME`, `BROKEN_EMPLOYEE_NAME`, or `BROKEN_EVALUATOR_NAME` and **block** `COMPLETED` status (`Collection Status = IN_PROGRESS`).
  - Blank names emit `BLANK_ROSTER_NAME`, `BLANK_EMPLOYEE_NAME`, or `BLANK_EVALUATOR_NAME` and **block** `COMPLETED` status.
  - Genuine spelling mismatches (after whitespace normalization and case-insensitive comparison) emit `EMPLOYEE_NAME_MISMATCH` or `EVALUATOR_NAME_MISMATCH` with `Expected Value` vs. `Actual Value` as non-blocking reported issues.
- **Roster Sync (`src/team_member_sync.py`)**: Cycle-independent reconciliation of `team_member` vs `master_evaluations`. Evaluator-only IDs (`evaluator_user_id` not listed as an employee) are **never** promoted into `team_member`.

## 4. Reconciliation, Validation & Accounting Verification (`src/master_reconciliation.py`, `src/employee_verification.py`, `src/formalize_dashboard.py`)

- **Clean-Only Reconciliation (`reconcile_master_evaluations`)**:
  - Blank incoming cells never overwrite non-blank baseline fields.
  - By default (`include_unreturned=False`, `include_conflicted_baseline=False`), unreturned baseline rows and conflicted baseline rows are logged in audit/conflict outputs and excluded from `df_updated_master`.
  - `auto_backfill_subordinate_rows()` preserves the `"Comment"` column (`"Auto-derived from organization hierarchy"`, `BUG-09`).
- **Maintain Team Precedence**: `Team`-level overrides follow `_resolve_maintain_teams`, and hierarchy conflict tie-breaking follows `Subordinate > Supervisor > Peer`.
- **User Standardization (`src/configure_dashboard.py`, `src/data_cleaning.py`)**:
  - `clean_official_users(..., drop_last_row=True)` trims any trailing Excel summary row once; `get_missing_official_users()` and `merge_missing_into_standardized()` default to `drop_last_row=False` to avoid double-dropping the last genuine missing employee (`BUG-10`).
  - `org_inconsistency_teams` reports the distinct union count of teams with inconsistent club or unit values (`BUG-07`).

## 5. Master Export & Quick Action Rules (`src/export_builder.py`, `src/sheets_client.py`)

- **Master `A:N` Contract**:
  - `build_master_export_dataframe()` requires exact 14 headers (`FINAL_MASTER_EXPORT_COLUMNS`), filters to `ACTIVE` rows by default, and resolves supervisor metadata with priority `reconciled Supervisor > user_supervisor_id > reverse Subordinate`.
  - `upload_master_export_a_to_n()` verifies `A1:N1` exact equality, clears `A2:N{row_count}`, and batch-updates `A2:N{end_row}`. `execute_protected_master_sync()` verifies `O:Z` headers (`extra_headers_o_plus`) before and after upload and protects `PARTIAL_FAILURE` audit retries via HMAC-sealed `retry_context`.
- **Quick Actions**: Every live team-sheet Quick Action mutator runs `_assert_not_protected_system_spreadsheet()`, re-fetches and verifies the SHA-256 `expected_fingerprint` to block stale previews, sorts row deletions descending, and falls back from `deleteDimension` to clearing key ID cells if protected formula columns (`team_member` `B:J`, `master_evaluations` `B:D, F:H`) trigger a 400 protected-cell API error.
