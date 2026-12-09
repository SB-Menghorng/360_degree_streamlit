# Project Overview — KFP 360-Degree Evaluation System

> **Source of Truth**: Reflects the implemented codebase after P0 and P0.1 safety hardening. Future design proposals in `docs/360_kfp.pdf` and `docs/system_core_database.dbml` are out of scope unless explicitly implemented.

## 1. Purpose & Business Scope

The KFP 360-Degree Evaluation System prepares, distributes, monitors, validates, reconciles, and exports multi-rater employee evaluation relationships (`Peer`, `Supervisor`, `Subordinate`) across organizational teams using Google Sheets as the operational storage and collaboration layer and a password-gated Streamlit web application (`app.py`) as the operational control plane.

Core capabilities:
1. **Standardization & Relationship Preparation (4A / Configure)**: Clean Google Form/raw evaluation data and Accounting Department master employee rosters, generate deterministic baseline `Peer`/`Supervisor`/`Subordinate` relationships, and distribute per-team Google Spreadsheets (`team_member`, `master_evaluations`, `user`).
2. **Live Collection Monitoring**: Discover/read team spreadsheets across Google Drive, verify evaluation round/year eligibility against `config/spreadsheet_cycles.json` and Accounting working-status authority, detect 25+ issue types, track completion tiers, and persist timestamped snapshots (`reports/collection_monitoring/`).
3. **Interactive Remediation (Quick Actions)**: Provide Admin-only, stale-preview-protected Google Sheets Quick Actions for resolving duplicate roster IDs, missing years, supervisor conflicts, non-working IDs, missing statuses, unknown relationship types, invalid evaluators, missing/extra supervisors, duplicate relationships, missing headers, no-relationship rows, and empty team deletion.
4. **Collection, Validation & Reconciliation**: Collect `master_evaluations` across registered teams, validate against standardized users, reconcile updates cleanly against the baseline checkpoint, verify employees against Accounting lists, and manage staging fixes (`Maintain Team`).
5. **Protected Export & Dual Audit Reporting**:
   - **Master A:N Sync** targeting `FINAL_MASTER_SPREADSHEET_ID` (`A2:N` only, preserving `O:Z` formulas and `"Club\u200b of Peer"`).
   - **Configurable Non-Master Export** targeting separate review spreadsheets with explicit `assert_not_master_spreadsheet()` rejection of Master.
   - **Append-Only Audit Reporting** locally (`reports/`) and to `REPORT_SPREADSHEET_ID`.

## 2. Runtime Stack & Entry Points

| Layer | Technology / Entry Point | Purpose |
| :--- | :--- | :--- |
| **Web Dashboard** | `app.py` (Streamlit `1.68.0`, `start_dashboard.ps1` / `.bat`) | 5-section RBAC dashboard (`Home`, `Overview`, `Collect Updates`, `Data Processing`, `Export`) with optional `ngrok` tunnel |
| **Notebooks** | `notebooks/01_process_and_distribute.ipynb`, `02_collect_and_update_master.ipynb`, `administration.ipynb` | Batch ingestion/distribution, Master reconciliation/backup/upload, Drive cleanup |
| **Google APIs** | `gspread==6.2.1`, `google-auth==2.62.0`, direct Sheets v4 HTTP via `gc.http_client.request` | Batched reads/writes, `values:batchUpdate`, `deleteDimension`, Drive listing/trash |
| **Data Engine** | `pandas==3.1.0`, `altair==6.3.0`, stdlib `zipfile`/`xml.etree.ElementTree` | Strict string-ID DataFrames, OOXML Excel reader preserving leading zeros |
| **Testing** | Python stdlib `unittest` + `streamlit.testing.v1.AppTest` (`tests/`) | 193 offline tests across 18 modules using fake/mocked Sheets backends and temp directories |

## 3. Repository Component Map

```text
360_degree/
├── app.py                              # Streamlit entrypoint, auth gate, sidebar, Admin session persistence
├── AGENTS.md                           # Universal agent safety rules & commands
├── .agents/skills/                     # 5 composable AI agent skills
├── config/
│   ├── team_spreadsheets.json          # Registered team spreadsheet IDs (flat dict)
│   └── spreadsheet_cycles.json         # Verified round/year metadata per team spreadsheet
├── notebooks/                          # Operational Jupyter notebooks (01, 02, administration)
├── src/
│   ├── config.py                       # Paths, spreadsheet IDs, thresholds, schemas, now_phnom_penh()
│   ├── core/                           # Zero-I/O shared domain & safety primitives (extracted in Phase 5)
│   ├── account_data.py                 # OOXML Account Excel & Sheet authority parser
│   ├── data_cleaning.py                # Raw & official roster normalization, Khmer audit
│   ├── relationships.py                # Relationship generation & raw reconstruction
│   ├── team_distribution.py            # Per-team workbook provisioning
│   ├── team_collection.py              # Team evaluation reader & validation
│   ├── team_member_sync.py             # Cycle-independent team_member vs master_evaluations sync
│   ├── collection_monitoring.py        # 5-report monitoring engine, metadata validators, atomic local save
│   ├── monitoring_dashboard.py         # Snapshot loader/parser, live scan, single-team rescan, RBAC passwords
│   ├── sheets_client.py                # OAuth2/SA client, 429 retry, Quick Action read/mutate APIs
│   ├── master_reconciliation.py        # Clean-only reconciliation & checkpoint loader
│   ├── employee_verification.py        # Accounting verification workflow (Check -> Preview -> Update)
│   ├── formalize_dashboard.py          # Formalize pipeline orchestrator, staging edits, Master sync, export, analytics
│   ├── configure_dashboard.py          # Standalone 4A user standardization & distribution adapter
│   ├── export_builder.py               # 14-col A:N Master builder & guarded upload + non-Master export
│   ├── reporting.py                    # Timestamped local CSV/JSON + append-only audit tabs
│   ├── admin_cleanup.py                # Dry-run-by-default Drive trash helpers
│   ├── workflow_state.py               # Navigation, stage status, Admin session isolation, legacy cleanup CLI
│   └── ui/                             # Streamlit presentation pages, tabs, theme, components
└── tests/                              # 18 offline test modules (193 tests)
```
