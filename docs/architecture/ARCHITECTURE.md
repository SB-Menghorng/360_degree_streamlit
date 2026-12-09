# Architecture — KFP 360-Degree Evaluation System

## 1. Architectural Layers

The codebase is organized into five logical layers:

1. **Configuration & Zero-I/O Core Primitives (`src/config.py`, `src/core/`)**
   - `src/config.py` owns environment loading, spreadsheet/worksheet identifiers, evaluation threshold defaults, schema column tuples (`EVALUATION_COLUMNS`, `STANDARDIZED_USER_COLUMNS`, `FINAL_MASTER_EXPORT_COLUMNS`, etc.), and `now_phnom_penh()`.
   - Shared pure primitives (protected-system-spreadsheet assertions, A1 column-letter conversion, Admin RBAC guards, non-overwriting report paths) eliminate cross-layer duplication and circular imports while preserving backward-compatible re-exports on legacy modules.
2. **External Transport & Authority Parsers (`src/sheets_client.py`, `src/account_data.py`, `src/registry.py`)**
   - `src/sheets_client.py` manages Google OAuth2 / Service Account authentication, bounded `call_with_429_retry` backoff, Drive spreadsheet discovery, `values:batchUpdate` / `deleteDimension` / `values:batchClear` primitives, and Quick Action remediation helpers.
   - `src/account_data.py` parses Accounting Excel workbooks via stdlib OOXML (`zipfile` + `xml.etree.ElementTree`) and Accounting Google Sheets without external Excel libs, rejecting uncached formulas and numeric-precision-corrupted IDs.
3. **Domain & Pipeline Engines (`src/data_cleaning.py`, `src/relationships.py`, `src/team_member_sync.py`, `src/collection_monitoring.py`, `src/team_collection.py`, `src/master_reconciliation.py`, `src/employee_verification.py`, `src/export_builder.py`, `src/reporting.py`)**
   - Pure/semi-pure pandas transformations implementing the 4A business rules, 3-tier monitoring thresholds, clean-only reconciliation, Accounting verification, and strict 14-column `A:N` export formatting.
4. **Application & Dashboard Orchestration (`src/monitoring_dashboard.py`, `src/formalize_dashboard.py`, `src/configure_dashboard.py`, `src/workflow_state.py`, `src/admin_cleanup.py`)**
   - Coordinates local snapshot loading/saving (`monitoring_metadata` v1), single-team rescans, staging mutations with hash invalidation, HMAC-sealed Master sync partial-failure retries, and Admin-isolated session persistence.
5. **Presentation Layer (`app.py`, `src/ui/*`)**
   - Streamlit entrypoint (`app.py`) renders the RBAC auth gate, sidebar snapshot selector, workflow stepper, and 5 main pages (`page_home.py`, `page_overview.py`, `page_collect.py`, `page_processing.py`, `page_export.py`), delegating deep panels to `tab_monitor.py` and `tab_formalize.py`.

## 2. Dependency Rules & Import Hygiene

- **Direction**: `ui/*` → orchestration (`monitoring_dashboard`, `formalize_dashboard`, `workflow_state`) → domain engines → `core/` & `config.py`.
- **Legacy Circular Cycles**: Historically, `account_data`, `collection_monitoring`, and `team_collection` had lazy local imports back into `sheets_client`, and `sheets_client` imported back into `collection_monitoring` and `team_collection`. Extracting shared zero-I/O helpers into `src/core/` breaks utility-level coupling cleanly without breaking public module imports.
- **Re-Export Facades**: Public functions moved out of large modules remain re-exported at their original import paths so existing notebooks, tests, and UI callers keep working seamlessly.

## 3. Data Flow & State Ownership

### A. Monitoring Snapshot Lifecycle (`Overview`)
1. `run_live_monitoring_scan()` / `run_collection_monitoring()` computes 5 report DataFrames plus `global_direct_reports` and `scan_params`.
2. `save_monitoring_reports_locally()` atomically writes 5 CSVs and then `run_summary_<ts>.json` (embedding `"monitoring_metadata": {"version": 1, "scan_params": ..., "global_direct_reports": ...}`) via temp files + `os.replace`.
3. `load_monitoring_snapshot()` reads CSVs with `dtype=str, keep_default_na=False` and validates `monitoring_metadata` via `parse_monitoring_metadata()` (`metadata_status`: `"complete" | "partial" | "legacy_missing" | "malformed"`).
4. `rescan_single_team_into_snapshot()` enforces metadata integrity (failing closed on malformed metadata or when `require_metadata=True` on missing metadata) and merges updated team rows into a fresh snapshot copy.

### B. Formalize Pipeline State (`app.py`, `src/workflow_state.py`)
- **In-memory SSOT keys** (`st.session_state`):
  - Stage 1 (Collect): `tab2_df_users`, `tab2_df_master_baseline` (alias `tab2_df_master`), `tab2_df_collected`, `tab2_registry`, `tab2_collection_errors`.
  - Stage 2–3 (Process & Review): `tab2_validation_reconcile` (alias `tab2_val_rec`), `tab2_reconcile_input_hash`, `tab2_review_confirmed`, `tab2_review_confirmed_hash`.
  - Stage 4 (Export — decoupled):
    - Protected Master Sync: `tab2_export_preview`, `tab2_preview_reconcile_hash`, `tab2_sync_result`, `tab2_sync_error`, `tab2_previous_batch`.
    - Configurable Non-Master Export: `export_config_preview`, `export_config_reconcile_hash`, `export_config_result`, `export_config_error`.
- **Disk Crash-Recovery Persistence** (`data/checkpoints/.session_snapshot/sessions/admin_<sid>/`):
  - Scoped per Admin session ID (`st.query_params["sid"]` + `st.session_state["_session_snapshot_id"]`).
  - Viewer sessions and unauthenticated callers are blocked fail-closed (`resolve_session_snapshot_dir` returns `None`).
  - Legacy un-scoped root files under `.session_snapshot/` are never auto-deleted on startup and never restored for Viewers; an explicit Admin-only cleanup utility handles removal.

## 4. Security & RBAC Boundaries

- **Dual Enforcement**: UI hides/disables Admin controls via `is_admin_role(role)` (`src/ui/components.py`), and every mutating backend function independently calls `require_admin()` / `assert_admin_role()` raising `PermissionError`.
- **System Spreadsheet Protection**: `_assert_not_protected_system_spreadsheet()` blocks every Quick Action mutator from targeting `FINAL_MASTER_SPREADSHEET_ID`, `TARGET_SPREADSHEET_ID`, `EXPORT_TARGET_SPREADSHEET_ID`, `CHECKPOINT_SPREADSHEET_ID`, `REPORT_SPREADSHEET_ID`, `ACCOUNT_SPREADSHEET_ID`, `COLLECTED_CACHE_SPREADSHEET_ID`, `SOURCE_SPREADSHEET_ID`, or `TEMPLATE_SPREADSHEET_ID`.
- **Master Protection**: `assert_not_master_spreadsheet()` blocks configurable exports and baseline syncs from `FINAL_MASTER_SPREADSHEET_ID`; Master uploads require explicit Admin confirmation and validate `A1:N1` + `O:Z` headers before/after writing `A2:N`.
