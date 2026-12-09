# Technical Debt Register — KFP 360-Degree Evaluation System

> Tracks remaining verified architectural and code-quality debt after **P0**, **P0.1**, and `src/core/` extraction hardening. Resolved items (`BUG-01`–`BUG-11`, `SEC-01`, `SEC-03`, `sheets_client.py` triple-duplicated functions, `monitoring_metadata` persistence, legacy session cleanup CLI, and `TD-05` / `TD-07` circular-import & duplicated-primitive consolidation) are noted below.

## 1. God-Modules & Separation of Concerns

| ID | Risk | Location | Finding & Impact | Recommended Remediation |
| :-: | :---: | :--- | :--- | :--- |
| **TD-01** | **MEDIUM** | `src/ui/tab_monitor.py` (~4,229L) | Backend Quick Action orchestrators were extracted into `src/quick_actions_service.py` (with thin facade delegates on `tab_monitor.py`). Remaining ~2,200L consists of 12 repeated UI panel blocks. | Extract shared UI Quick Action panel renderer to deduplicate the remaining panel boilerplate. |
| **TD-02** | **HIGH** | `src/sheets_client.py` (~4,087L) | Mixes ~760L Google Sheets/Drive transport client with ~3,300L of Quick Action find/mutate helpers. | Extract Quick Action domain modules out of `sheets_client.py` into focused `src/remediation/` submodules while re-exporting public symbols from `src/sheets_client.py`. |
| **TD-03** | **MEDIUM** | `src/formalize_dashboard.py` (~2,851L) | Bundles checkpoints, collection, staging fixes, Master sync + HMAC retry, configurable export, and Peer analytics in one module. | Split into cohesive submodules (`peer_analytics.py`, `master_sync.py`, `staging_edits.py`) keeping facade re-exports. |
| **TD-04** | **MEDIUM** | `src/ui/tab_formalize.py` (~2,060L) | Retains legacy wizard UI helpers alongside imported Step 2/3/Master sync components. | Separate legacy wizard code from active Step 2/3/Master sync UI cleanly. |

## 2. Circular Dependencies & Duplicated Primitives

| ID | Risk | Location | Finding & Impact | Recommended Remediation |
| :-: | :---: | :--- | :--- | :--- |
| **TD-05** | **RESOLVED** | `account_data`, `collection_monitoring`, `team_collection`, `sheets_client` | Legacy 3 circular import chains (`account_data <-> sheets_client`, `collection_monitoring <-> sheets_client`, `sheets_client <-> team_collection`) were eliminated by extracting `src/core/`. | Enforced by `tests/test_core_primitives.py` (`test_src_and_app_import_graph_has_zero_cycles`). |
| **TD-06** | **MEDIUM** | `src/config.py` vs `src/monitoring_dashboard.py` | Duplicated `.env` / `st.secrets` loader with **inverted precedence** (`os.environ > st.secrets` vs `st.secrets > .env > os.environ`). | Unify behind one documented configuration helper with explicit precedence tests. |
| **TD-07** | **RESOLVED** | `configure_dashboard`, `formalize_dashboard`, `ui/components`, `reporting`, `collection_monitoring`, `sheets_client` | Consolidated duplicated `assert_admin_role`/`require_admin`, A1 column-letter helpers, non-overwriting path generators, and `NON_WORKING_STATUS_VALUES` into `src/core/` with backward-compatible facade re-exports. | Enforced by `tests/test_core_primitives.py`. |

## 3. Operational, Security & Code-Quality Debt

| ID | Risk | Location | Finding & Impact | Recommended Remediation |
| :-: | :---: | :--- | :--- | :--- |
| **SEC-02** | **HIGH** | `src/team_distribution.py:64, 369` | Team spreadsheets are shared with `perm_type="anyone", role="writer"`. Anyone with the link can view/edit without Google account attribution. | Product-owner policy decision required before changing sharing model. |
| **SEC-04** | **MEDIUM** | `src/monitoring_dashboard.py`, `src/account_data.py` | `retry_forever=True` passed to `call_with_429_retry()` can trap threads on sustained quota exhaustion. | Bound interactive/scan retries or expose configurable max wait/attempts. |
| **SEC-05** | **LOW–MED** | `src/monitoring_dashboard.py`, `src/ui/components.py` | Shared role passwords without brute-force throttling or individual operator identity. | Add login rate-limiting / operator attribution if exposed publicly. |
| **TD-08** | **LOW–MED** | `src/workflow_state.py`, `src/ui/page_home.py` | Production modules sniff `"unittest" in sys.modules` to disable disk writes / caching during tests. | Replace with explicit path/flag dependency injection when refactoring callers. |
| **TD-09** | **LOW** | `src/configure_dashboard.py`, `src/ui/tab_configure.py`, `app.py:73` | Unwired modules/functions (`tab_configure.py`, `configure_dashboard.py` UI, `_render_viewer_readonly_section`, legacy `TAB_*` constants). | Keep or remove cleanly only after confirming external/notebook callers. |
| **TD-10** | **LOW** | `src/config.py:91–92`, `requirements.txt` | Hardcoded source GIDs (`RAW_DATA_WORKSHEET_ID`, `OFFICIAL_USERS_WORKSHEET_ID`); `altair` imported directly without explicit `requirements.txt` pin. | Make source GIDs env-configurable; pin `altair` cleanly. |
