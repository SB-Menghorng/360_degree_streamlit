# Workflows — KFP 360-Degree Evaluation System

## 1. End-to-End 4A Preparation & Distribution Workflow (`Notebook 01` / `configure_dashboard.py`)

1. **Ingest & Clean**: Load raw master/form export (`clean_and_rename_dataframe`) and official Accounting employee Excel (`clean_official_users(..., drop_last_row=True)`).
2. **Standardize Users**: Build `standardized_users.csv` via `create_unique_standardized_users()`, check missing official users (`get_missing_official_users(..., drop_last_row=False)`), optionally merge missing users (`merge_missing_into_standardized(..., drop_last_row=False)`), and run `check_team_org_consistency()` & `audit_non_khmer_names()`.
3. **Generate Relationships**: Build baseline `Peer`, `Supervisor`, `Subordinate` rows (`relationships.py`) and save `standardized_users.csv` + `master_relationships.csv` checkpoints to `data/checkpoints/`.
4. **Distribute Team Sheets** *(guarded by `RUN_TEAM_SPLIT = False` in Notebook 01)*: Clone/create per-team `KFP_Team_Evaluations2_<Team>` spreadsheets (`team_member`, `master_evaluations`, `user`), register IDs in `config/team_spreadsheets.json`, and share via `team_distribution.py`.

## 2. Live Monitoring & Single-Team Rescan Workflow (`Overview` / `tab_monitor.py`)

1. **Auth & Snapshot Load**: `app.py` gates via password (`viewer` or `admin`). Latest local snapshot loads via `load_monitoring_snapshot()` (restoring `monitoring_metadata` v1: `scan_params`, `global_direct_reports`, `metadata_status`) or Google Sheets fallback (`load_monitoring_snapshot_from_sheets()`).
2. **Full / Partial Live Scan (Admin-only)**:
   - Reads working IDs from Accounting Sheet/Excel (`account_data.py`).
   - Discovers/reads `team_member` & `master_evaluations` across Drive (`_run_inline_live_scan` in background thread with `@st.fragment` polling).
   - Merges `extract_direct_reports_from_users_df()` (if loaded in session state) with `compute_global_direct_reports()`.
   - Atomically saves 5 CSVs + `run_summary_*.json` (with `monitoring_metadata`) to `reports/collection_monitoring/`.
3. **Quick Action Remediation & Single-Team Rescan (Admin-only)**:
   - Admin loads read-only preview (`find_*` → candidate rows + SHA-256 `fingerprint`).
   - Admin confirms action; mutator checks `require_admin`, `_assert_not_protected_system_spreadsheet`, re-reads sheet to verify `expected_fingerprint`, applies batched write (`values:batchUpdate` / `deleteDimension` with protected-cell fallback), and triggers `rescan_single_team_into_snapshot()`.
   - Rescan validates persisted `scan_params` & `global_direct_reports` (refusing malformed metadata via `TeamRescanError`), merges updated team rows, and atomically writes the new snapshot.

## 3. Collect Updates Workflow (`page_collect.py`)

1. **Load Baseline**: Admin loads `standardized_users` + `master_relationships` from local checkpoints (`data/checkpoints/`), Google Sheets (`CHECKPOINT_SPREADSHEET_ID`), or uploaded CSVs.
2. **Collect Team Evaluations**: `plan_team_collection()` plans full or incremental fetch; `collect_selected_teams_and_merge()` reads `master_evaluations` across registered teams, tags provenance (`_source_*`), optionally syncs `COLLECTED_CACHE_SPREADSHEET_ID`, and invalidates downstream validation/export state.

## 4. Data Processing & Reconciliation Workflow (`page_processing.py` / `tab_formalize.py`)

1. **Validate & Reconcile**: Validates collected rows against `standardized_users` and runs `reconcile_master_evaluations()` (`reconcile_input_hash` tracked).
2. **Interactive Staging Remediation**:
   - Fix `INVALID_RELATIONSHIP` typos, `WRONG_TEAM` assignments (`Maintain Team` precedence), duplicate 3-tuple rows, or Accounting employee verification (`employee_verification.py`: Check → Preview → Update).
   - Commit edits via `commit_staging_changes_and_revalidate()`, recomputing `reconcile_input_hash` and clearing `tab2_review_confirmed` / downstream exports.
3. **Review Gate**: Operator reviews clean summary, conflicts, and unreturned baseline rows, and explicitly signs off (`tab2_review_confirmed` + `tab2_review_confirmed_hash`).

## 5. Export & Reporting Workflow (`page_export.py`, `tab_formalize.py`, `Notebook 02`)

1. **Protected Master Sync (`FINAL_MASTER_SPREADSHEET_ID`)**:
   - Builds 14-column `A:N` preview (`build_master_export_dataframe`, `FINAL_MASTER_EXPORT_COLUMNS` with `"Club\u200b of Peer"`).
   - Verifies `A1:N1` and `O:Z` headers, clears/writes `A2:N` only, re-verifies `O:Z`, saves local `A:N` backup, and appends ID-only audit rows to `REPORT_SPREADSHEET_ID`. If audit reporting hits `PARTIAL_FAILURE`, `retry_context` is HMAC-sealed so retry only re-runs reporting.
2. **Configurable Non-Master Export (`page_export.py`)**:
   - Explicitly blocks `FINAL_MASTER_SPREADSHEET_ID` (`assert_not_master_spreadsheet`).
   - Uses `_pending_export_target_ws_name` before widget render (`BUG-03`), stores preview/result in `export_config_*` (`BUG-04`), and exports to user-selected target sheets.
3. **Notebook 02**: Executes collection, validation, reconciliation, local `A:N` backup, and guarded upload (`APPROVE_FINAL_MASTER_UPLOAD = False` by default in Cell 2, no override in Cell 16).
