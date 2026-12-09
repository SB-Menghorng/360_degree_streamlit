---
name: kfp-streamlit-ssot-ui
description: Develop safely across the 5-section Streamlit dashboard (app.py, src/workflow_state.py, src/ui/*) while obeying Streamlit widget-key lifecycle rules, RBAC isolation, and thread safety.
---

# KFP Streamlit SSOT UI

## Purpose
Guide UI, navigation, session-state, and Admin-only crash-recovery changes without widget-key crashes, cross-session PII leaks, or stale state bugs.

## When to Use
- Modifying `app.py`, `src/workflow_state.py`, or any module in `src/ui/`.

## Critical Architecture & Streamlit Rules
1. **SSOT Session State Keys**:
   - Pipeline: `nav_active_section`, `tab2_df_users`, `tab2_df_master_baseline` (alias `tab2_df_master`), `tab2_df_collected`, `tab2_validation_reconcile` (alias `tab2_val_rec`), `tab2_reconcile_input_hash`, `tab2_review_confirmed`, `tab2_review_confirmed_hash`.
   - Decoupled Export Keys (`BUG-04`): `tab2_export_preview` / `tab2_preview_reconcile_hash` / `tab2_sync_result` (Master Sync) vs `export_config_preview` / `export_config_reconcile_hash` / `export_config_result` (Configurable Export).
2. **Invalidation Cascade (`src/ui/tab_formalize.py`)**:
   - Upstream mutations must trigger `invalidate_from_checkpoints` → `invalidate_from_collection` → `invalidate_from_reconciliation` (which clears both `tab2_*` and `export_config_*`).
3. **Widget-Key Mutation Rule (`BUG-03`)**:
   - **Never** write `st.session_state[widget_key] = val` *after* a widget with `key=widget_key` has already rendered in that script run (`StreamlitAPIException`).
   - Instead, write `st.session_state[f"_pending_{widget_key}"] = val`, call `st.rerun()`, and pop/apply `_pending_*` *before* instantiating the widget.
4. **Admin Session Snapshot Isolation (`R-04` / `R-06`)**:
   - `save_local_session_snapshot()`, `restore_local_session_snapshot()`, and `clear_local_session_snapshot()` are **Admin-only** and scoped to `.session_snapshot/sessions/admin_<sid>/` using atomic `.tmp` + `os.replace`.
   - Always pass `role=role`; Viewers fail closed (`None`) and must never restore, overwrite, or clear Admin snapshots.
   - Never auto-delete legacy un-scoped root files under `.session_snapshot/` during startup; use `cleanup_legacy_session_snapshot_files(..., confirm=True)` explicitly.
5. **Background Threads & Polling**:
   - Read `st.session_state` on the main Streamlit thread **before** spawning worker threads (`_run_inline_live_scan`). Never call `st.*` inside worker threads; communicate via `threading.Lock` + `threading.Event` and poll via `@st.fragment(run_every=1)`.
6. **UI Consistency & Timezone**:
   - Use `src/ui/components.py` (`render_section_header`, `render_kpi_strip`, `render_readonly_notice`, `render_csv_download`), `src/ui/theme.py` (`format_status_badge`), and `now_phnom_penh()` for all logs/timestamps (`BUG-11`).
   - Ensure Viewer KPI dict keys match backend summary dicts (e.g. `conflict_rows`, `BUG-08`).

## Required Tests & References
- Write `streamlit.testing.v1.AppTest` tests using named functions + `args=(...)` (**never** pass `lambda` to `AppTest.from_function`).
- Run `.venv\Scripts\python.exe -m unittest tests.test_workflow_state tests.test_sidebar_navigation_ui tests.test_formalize_ui tests.test_end_to_end_workflow_ui -v`.
- Key files: `app.py`, `src/workflow_state.py`, `src/ui/page_*.py`, `src/ui/tab_*.py`, `docs/architecture/ARCHITECTURE.md`.
