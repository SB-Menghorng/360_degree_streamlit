# 360-Degree Employee Evaluation Data Management

Modular Python pipeline for ingesting, cleaning, standardizing, distributing, reconciling, and reporting 360-degree employee evaluation data via Google Sheets.

## Project Structure

```text
360_degree/
├── docs/                  # Reference specifications (360_kfp.pdf)
├── notebooks/
│   ├── 01_process_and_distribute.ipynb   # Raw ingestion, cleaning, relationships & team distribution
│   ├── 02_collect_and_update_master.ipynb # Team collection, reconciliation, A:N export & dual reporting
│   ├── administration.ipynb               # Registry checks & dry-run Google Drive cleanup
│   ├── 360_degree_evaluation.ipynb        # Legacy single-notebook workflow
│   └── learning.ipynb                     # Python reference exercises
├── src/
│   ├── config.py              # Paths, spreadsheet IDs, and schema constants
│   ├── registry.py            # config/team_spreadsheets.json persistence
│   ├── sheets_client.py       # OAuth2 auth, retry/batch helpers, read/append utilities
│   ├── data_cleaning.py       # Raw & official roster normalization, QC & language checks
│   ├── relationships.py       # Peer, supervisor, subordinate & raw reconstruction builders
│   ├── team_distribution.py   # Per-team spreadsheet creation & summary publishing
│   ├── team_collection.py     # Dynamic collection & validation across team sheets
│   ├── master_reconciliation.py # Checkpoints & clean-only reconciliation engine
│   ├── export_builder.py      # 14-column A:N export builder & guarded upload
│   ├── reporting.py           # Local CSV/JSON + append-only Google Sheets audit reports
│   └── admin_cleanup.py       # Destructive Drive cleanup utilities (dry_run=True default)
├── tests/                 # Offline unit tests
├── config/                # Non-secret app configuration (team_spreadsheets.json)
├── data/                  # Local checkpoints & A:N backups (Git-ignored)
├── reports/               # Local timestamped CSV/JSON execution reports (Git-ignored)
├── secrets/               # Local OAuth credentials & tokens (Git-ignored)
├── .env                   # Local environment overrides (Git-ignored)
├── .env.example           # Safe environment variable template
├── .gitignore             # Git ignore rules protecting secrets, PII data, and venv
└── requirements.txt       # Direct runtime dependencies
```

## Setup

1. Activate `.venv` or install dependencies:
   ```powershell
   pip install -r requirements.txt
   ```
2. Copy `.env.example` to `.env` and place your Google OAuth files in `secrets/`:
   - `secrets/credentials.json`
   - `secrets/authorized_user.json` (generated automatically on first OAuth flow)

## Workflow

1. Run [notebooks/01_process_and_distribute.ipynb](notebooks/01_process_and_distribute.ipynb) to process raw data, validate master relationships, optionally distribute team sheets (`RUN_TEAM_SPLIT = False` by default), and save checkpoints to `data/checkpoints/`.
2. Run [notebooks/02_collect_and_update_master.ipynb](notebooks/02_collect_and_update_master.ipynb) to collect team sheets, validate and reconcile clean updates, export the 14-column A:N dataset (guarded by `APPROVE_FINAL_MASTER_UPLOAD = False`), and publish audit reports locally (`reports/`) and to Google Sheets (`ENABLE_SHEETS_REPORTING = True`).

## Verification & Quality Gates

Run the offline unit test suite:
```powershell
.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Run Ruff lint checks (configured in `pyproject.toml`):
```powershell
.venv\Scripts\python.exe -m ruff check app.py src tests
```

## Documentation & AI Agent Conventions

- [AGENTS.md](AGENTS.md) — Always-on repository safety rules, Master `A:N`/`O:Z` contracts, and test commands.
- `docs/architecture/` — Implemented system overview, architecture, business rules, data contracts, workflows, and technical debt register.
- `.agents/skills/` — Composable domain skills (`kfp-sheets-quick-actions`, `kfp-monitoring-rules`, `kfp-reconciliation-export`, `kfp-streamlit-ssot-ui`, `kfp-offline-testing`).

## Streamlit Monitoring Dashboard (Local & Public via ngrok)

Run a password-protected web dashboard on your Windows PC that reads saved `reports/collection_monitoring/` snapshots immediately and supports Admin-only live Google Drive scans & Google Sheets publishing:

1. **Configure `.env`** (copy from [.env.example](.env.example)):
   - `STREAMLIT_VIEWER_PASSWORD`: Read-only access password for viewing team/member progress and issues.
   - `STREAMLIT_ADMIN_PASSWORD`: Admin access password unlocking **Run Live Google Drive Scan** and **Publish to Google Sheets**.
   - `NGROK_DOMAIN` *(optional)*: Fixed free ngrok domain (e.g., `your-name.ngrok-free.app`); leave empty for an ephemeral ngrok URL.
   - `STREAMLIT_PORT`: Local port (default `8501`).
2. **Start with public HTTPS tunnel (`ngrok`):**
   Double-click [start_dashboard.bat](start_dashboard.bat) or run:
   ```powershell
   .\start_dashboard.ps1
   ```
   Press `Ctrl+C` in the terminal to close both the `ngrok` tunnel and the Streamlit server.
3. **Start locally without exposing a public URL:**
   ```powershell
   .\start_dashboard.ps1 -LocalOnly
   ```
