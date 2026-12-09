# AGENTS.md — KFP 360-Degree Evaluation System

Always-on repository guardrails and conventions for AI coding agents working in `360_degree`.

## 1. Project Purpose & Entry Points

- **Domain**: KFP 360-degree employee evaluation preparation, Google Sheets team collection, live monitoring, reconciliation, and Master workbook export.
- **Primary UI**: `app.py` (Streamlit 5-section Single Source of Truth dashboard: `Home`, `Overview`, `Collect Updates`, `Data Processing`, `Export`) backed by `src/ui/` and `src/workflow_state.py`.
- **Operational Notebooks**:
  - `notebooks/01_process_and_distribute.ipynb` — Raw ingestion, user standardization, relationship generation, and guarded team distribution (`RUN_TEAM_SPLIT = False`).
  - `notebooks/02_collect_and_update_master.ipynb` — Collection, validation, reconciliation, local backup, and guarded Master A:N upload (`APPROVE_FINAL_MASTER_UPLOAD = False`).
  - `notebooks/administration.ipynb` — Registry inspection and dry-run Google Drive cleanup (`dry_run=True`).
- **Scope Boundary**: `docs/360_kfp.pdf` and `docs/system_core_database.dbml` describe future proposals, **not** implemented behavior. Always verify actual behavior in `src/` and `docs/architecture/`.

## 2. Non-Negotiable Production & Data Safety Rules

1. **Never access or mutate live Google Sheets / Drive during development or tests**:
   - All automated checks must use fake/mocked `gspread` clients and temporary directories.
2. **Master `A:N` & `O:Z` Contract (`FINAL_MASTER_SPREADSHEET_ID`, GID `1255188154`)**:
   - Export columns are fixed to `FINAL_MASTER_EXPORT_COLUMNS` (exact 14 columns `A:N`, including duplicate `"No"` in Cols A & J and the literal zero-width space `"Club\u200b of Peer"` in Col M). Never strip `\u200b`.
   - Master uploads must ONLY clear/write `A2:N`. Never call `ws.clear()` or touch `O:Z` formulas.
   - Configurable exports and baseline syncs must call `assert_not_master_spreadsheet()` and reject `FINAL_MASTER_SPREADSHEET_ID`.
   - `APPROVE_FINAL_MASTER_UPLOAD` in Notebook 02 must default to `False` with no hardcoded `True` override.
3. **Append-Only Audit Tabs (`REPORT_SPREADSHEET_ID`)**:
   - Never overwrite `Collection_Report`, `Validation_Report`, `Reconciliation_Report`, `Export_Report`, `Run_Summary`, or `Run_History`.
   - Execution audit reports must remain ID-only (no employee PII names).
4. **Quick Action Remediation Guards (`src/sheets_client.py`, `src/ui/tab_monitor.py`)**:
   - Every mutator must enforce Admin RBAC (`require_admin` / `assert_admin_role`), `_assert_not_protected_system_spreadsheet(spreadsheet_id)`, SHA-256 `expected_fingerprint` re-read validation, and `_is_protected_cell_error` fallback.
5. **Session & PII Hygiene**:
   - Never read, print, commit, or paste `.env`, `.streamlit/secrets.toml`, `secrets/`, `data/`, or `reports/`.
   - Session snapshots (`src/workflow_state.py`) are Admin-only and isolated under `.session_snapshot/sessions/admin_<sid>/`. Never expose Admin PII to Viewers or auto-delete legacy files on startup.
6. **Timezone Standard**:
   - Always use `src.config.now_phnom_penh()` (UTC+7 / `Asia/Phnom_Penh`) for timestamps, run IDs, and logs — never `datetime.now(timezone.utc)`.

## 3. Development, Linting & Testing Commands (Windows PowerShell)

Use PowerShell-safe command separators (`;`, never `&&` or `||`):

```powershell
# Run full offline regression suite
.venv\Scripts\python.exe -m unittest discover -s tests -v

# Run targeted test module
.venv\Scripts\python.exe -m unittest tests.test_p0_safety_fixes tests.test_p0_1_hardening -v

# Inspect legacy un-scoped .session_snapshot root files (non-destructive, Admin-only)
.venv\Scripts\python.exe -m src.workflow_state --inspect-legacy-snapshots

# Lint (when ruff is installed)
.venv\Scripts\python.exe -m ruff check src tests app.py
```

## 4. Coding & Architecture Conventions

- **Backward-Compatible Refactoring**: Keep public symbols re-exported from legacy facade modules (`src/sheets_client.py`, `src/formalize_dashboard.py`, `src/ui/tab_monitor.py`, `src/ui/tab_formalize.py`) when extracting cohesive helpers so existing callers, notebooks, and tests remain compatible.
- **CSV Leading-Zero Preservation**: Always read IDs with `pd.read_csv(..., dtype=str, keep_default_na=False)`.
- **Streamlit Widget-Key Rule**: Never mutate `st.session_state[widget_key]` after the widget renders in the same rerun; stage into a `_pending_*` key and call `st.rerun()`. Never call `st.*` inside background threads.
- **No Test-Env Sniffing in New Code**: Prefer explicit path/flag dependency injection over `"unittest" in sys.modules`.
- **Focused Agent Skills**: Load task-specific instructions from `.agents/skills/<skill-name>/SKILL.md` (`kfp-monitoring-rules`, `kfp-sheets-quick-actions`, `kfp-reconciliation-export`, `kfp-streamlit-ssot-ui`, `kfp-offline-testing`).
