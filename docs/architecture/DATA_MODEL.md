# Data Model & Contracts — KFP 360-Degree Evaluation System

All tables and JSON schemas below reflect the verified production structures in `src/config.py`, `src/collection_monitoring.py`, `src/monitoring_dashboard.py`, and `src/workflow_state.py`.

## 1. Core Tabular Schemas (`src/config.py`)

### Standardized User (`STANDARDIZED_USER_COLUMNS`, 10 columns)
- `user_id` *(PK, exact leading-zero string)*
- `user_kh_name`, `user_eng_name`
- `user_supervisor_id` *(FK → `user_id`)*, `supervisor_name`
- `role`, `club`, `team`, `unit`
- `status` *(default `"working"`)*

### Evaluation Relationships (`EVALUATION_COLUMNS`, 12 columns)
- `employee_user_id`, `employee_name`, `employee_club`, `employee_team`
- `evaluator_user_id`, `evaluator_name`, `evaluator_club`, `evaluator_team`
- `relationship_type` (`"Peer" | "Supervisor" | "Subordinate"`)
- `strength` (`"1"`), `status` (`"ACTIVE"` / `"INACTIVE"`), `year` (`"2026"`)
- Optional runtime/sheet metadata columns preserved during collection/reconciliation: `evaluation_round` / `round`, `Comment` (`auto_backfill_subordinate_rows`), `_source_team`, `_source_spreadsheet_id`, `_source_row_number`.

### Master Final Export (`FINAL_MASTER_EXPORT_COLUMNS`, exact 14 columns `A:N`)
`["No", "ID", "Name", "Position", "Unit", "Club", "Team", "ID Supervisor", "Supervisor's name", "No", "ID Peer", "Name 's Peer", "Club\u200b of Peer", "Team of Peer"]`
- **Critical invariants**: Duplicate `"No"` headers (Cols A and J) and literal `\u200b` zero-width space in `"Club\u200b of Peer"` (Col M). Columns `O:Z` contain live Google Sheets formulas and must never be cleared or overwritten.

### Official Roster Schema (`OFFICIAL_EXPECTED_COLUMNS`, 17 positional columns)
`fingerprint_id, id, group, name_kh, name_eng, sex, nationality, dob, age, start_date, resign_date, location, building, extra_building, unit, team, position`

## 2. Monitoring Report Schemas (`src/collection_monitoring.py`)

| Report Key | Worksheet Tab (`MONITORING_WORKSHEET_NAMES`) | Key Columns |
| :--- | :--- | :--- |
| `project_tracker` | `Project_Tracker` (25 cols) | `Evaluation Year`, `Evaluation Round`, `Team Name`, `Spreadsheet ID`, `Discovery Status`, `Access Status`, `Progress Percentage`, `Progress Bar` (dynamic `SPARKLINE`), `Team Progress Status`, `Last Checked` |
| `member_progress` | `Member_Progress` (19 cols) | `Team`, `Employee ID`, `Employment Status`, `Collection Status`, `Peer Count`, `Supervisor Count`, `Subordinate Count`, `Peer/Supervisor/Subordinate Requirement Status`, `Overall Member Status` |
| `issue_details` | `Issue_Details` | `Evaluation Year`, `Evaluation Round`, `Issue ID` (`ISS-00001`), `Team`, `Employee ID`, `Issue Type`, `Relationship Type`, `Expected Value`, `Actual Value`, `Description` |
| `team_member_sync` | `Team_Member_Sync` | `Team`, `Employee ID`, `Sync Status`, `Team Member Name`, `Master Evaluations Name` |
| `run_history` | `Run_History` (append-only) | `Run ID` (`MON_YYYYMMDD_HHMMSS_HEX`), `Execution Timestamp` (UTC+7), `Total Discovered Teams`, `Completed Members`, `Total Issues` |

## 3. Persisted JSON Contracts

### Registry (`config/team_spreadsheets.json`) & Cycles (`config/spreadsheet_cycles.json`)
- **Production registry**: flat mapping `{ "<team_name>": { "spreadsheet_id": "..." } }` (with `rescan_single_team_into_snapshot` also tolerating nested `{"teams": {...}}` in mocks).
- **Cycles**: `{ "<spreadsheet_id>": { "evaluation_round": 2, "verified": true, "contains_multiple_rounds": false } }`.

### Monitoring Snapshot Summary (`reports/collection_monitoring/run_summary_<ts>.json`)
- Includes run summary counters, `local_files` paths, and `monitoring_metadata` (v1):
  ```json
  {
    "version": 1,
    "scan_params": {
      "min_peer_count": 5,
      "min_peer_count_one_subordinate": 4,
      "min_peer_count_multi_subordinate": 1,
      "exact_supervisor_count": 1,
      "min_subordinate_count_if_manager": 2,
      "auto_derive_subordinates": true,
      "no_supervisor_teams": ["CEO"]
    },
    "global_direct_reports": { "MGR001": ["EMP001", "EMP002"] }
  }
  ```

### Admin Session Snapshot (`data/checkpoints/.session_snapshot/sessions/admin_<sid>/`)
- Isolated per Admin session (`owner_role: "admin"`, `session_id: "<sid>"`).
- Contains `meta.json` (workflow navigation/hash flags, `saved_at` in `+07:00`) and atomic CSVs (`tab2_df_users.csv`, `tab2_df_master_baseline.csv`, `tab2_df_collected.csv`).
- Legacy un-scoped root files under `.session_snapshot/` are ignored on restore and removable only via explicit Admin cleanup (`cleanup_legacy_session_snapshot_files`).

## 4. Audit Report Tabs (`REPORT_SPREADSHEET_ID`, `REPORT_WORKSHEET_NAMES`)
- `Collection_Report`, `Validation_Report`, `Reconciliation_Report`, `Export_Report`, `Run_Summary`: **append-only** audit logs containing **IDs and counts only** (zero employee names/PII).
