---
name: kfp-reconciliation-export
description: Protect the Master A:N export contract (including Club\u200b of Peer and O:Z formula preservation), non-Master export isolation, clean-only reconciliation, and append-only audit reporting.
---

# KFP Reconciliation & Master Export

## Purpose
Safeguard all reconciliation, staging edit, Master `A:N` export, non-Master export, and audit reporting contracts.

## When to Use
- Modifying `src/team_collection.py`, `src/master_reconciliation.py`, `src/export_builder.py`, `src/reporting.py`, `src/employee_verification.py`, `src/formalize_dashboard.py`, `src/ui/page_collect.py`, `src/ui/page_processing.py`, `src/ui/page_export.py`, or `notebooks/02_collect_and_update_master.ipynb`.

## Non-Negotiable Contracts
1. **Exact 14-Column Master `A:N` Schema (`FINAL_MASTER_EXPORT_COLUMNS`)**:
   `["No", "ID", "Name", "Position", "Unit", "Club", "Team", "ID Supervisor", "Supervisor's name", "No", "ID Peer", "Name 's Peer", "Club\u200b of Peer", "Team of Peer"]`
   - Never strip `\u200b` from `"Club\u200b of Peer"` (Col M) or collapse duplicate `"No"` headers (Cols A & J).
2. **`O:Z` Formula Protection**:
   - `upload_master_export_a_to_n()` verifies `A1:N1` exact header match, clears ONLY `A2:N{row_count}`, and batch-updates ONLY `A2:N{end_row}`. Never call `ws.clear()`.
   - `execute_protected_master_sync()` verifies `headers_o_plus` before and after upload.
3. **Notebook 02 Upload Guard (`R-01` / `R-07`)**:
   - `APPROVE_FINAL_MASTER_UPLOAD` must default to `False` in Cell 2 with zero `True` overrides in later cells.
4. **Non-Master Isolation**:
   - Configurable exports (`page_export.py`, `write_configurable_export_sheet`, `list_target_spreadsheet_worksheets`) and baseline syncs MUST call `assert_not_master_spreadsheet()` to block `FINAL_MASTER_SPREADSHEET_ID`.
   - Configurable exports use `export_config_*` session keys (`BUG-04`), never overwriting `tab2_export_preview` or `tab2_sync_result`.
5. **Reconciliation & Backfill Integrity**:
   - Blank incoming cells never overwrite non-blank baseline fields.
   - `auto_backfill_subordinate_rows()` preserves `"Comment"` (`"Auto-derived from organization hierarchy"`, `BUG-09`).
   - `get_missing_official_users()` / `merge_missing_into_standardized()` default to `drop_last_row=False` (`BUG-10`).
6. **Append-Only Audit Tabs**:
   - `REPORT_WORKSHEET_NAMES` (`Collection_Report`, `Validation_Report`, `Reconciliation_Report`, `Export_Report`, `Run_Summary`) are append-only, `run_id`-deduplicated, and ID-only (zero employee names/PII). Keep HMAC `retry_context` binding intact on `PARTIAL_FAILURE`.

## Implementation Steps
1. Read all CSVs with `dtype=str, keep_default_na=False` to preserve leading zeros.
2. When mutating staging data (`commit_staging_changes_and_revalidate`), recompute `reconcile_input_hash` and call `invalidate_from_reconciliation()` so stale previews/confirmations clear.
3. Verify `build_master_export_dataframe()` asserts 14 columns and resolves supervisor info (`reconciled Supervisor > user_supervisor_id > reverse Subordinate`).

## Common Mistakes to Avoid
- Calling `ws.clear()` on Master or overwriting row `1` (`A1:N1`).
- Stripping `\u200b` during header cleanup or normalization.
- Sharing `tab2_export_preview` keys with `page_export.py`.

## Required Tests & References
- Run `.venv\Scripts\python.exe -m unittest tests.test_pipeline tests.test_formalize_dashboard tests.test_export_config tests.test_p0_1_hardening -v`.
- Key files: `src/export_builder.py`, `src/master_reconciliation.py`, `src/reporting.py`, `src/formalize_dashboard.py`, `docs/architecture/DATA_MODEL.md`.
