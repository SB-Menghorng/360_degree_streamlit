"""Offline unit and Streamlit AppTest tests for the Collection Monitoring Dashboard."""

import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import pandas as pd
import streamlit as st
from streamlit.testing.v1 import AppTest

from src.account_data import load_account_employees_from_sheet
from src.collection_monitoring import run_collection_monitoring, save_monitoring_reports_locally
from src.monitoring_dashboard import (
    filter_issue_details,
    filter_member_progress,
    filter_project_tracker,
    list_monitoring_runs,
    load_monitoring_snapshot,
    load_monitoring_snapshot_from_sheets,
    parse_progress_percentage,
    read_dashboard_passwords,
    run_live_monitoring_scan,
    verify_access_password,
)
from src.sheets_client import (
    _get_streamlit_service_account_info,
    _normalize_service_account_info,
    get_authenticated_gspread_client,
)
from src.ui.components import require_admin
from src.ui.tab_configure import render_configure_tab
from src.ui.tab_formalize import render_formalize_tab
from src.ui.tab_monitor import (
    TRACKER_CURATED_COLUMNS,
    apply_tracker_preset_filter,
    build_publish_impact_plan,
    execute_verified_publish,
    filter_detail_frames_for_team,
    is_team_visible_in_tracker,
    resolve_selected_team_state,
    select_tracker_display_columns,
    sort_project_tracker_exception_first,
    summarize_publish_result,
)
from src.ui.theme import format_status_badge


def _create_synthetic_snapshot(reports_dir: Path) -> Path:
    working_ids = {"00123", "EMP02", "EMP03", "EMP04", "EMP05", "EMP06", "SUP01"}
    eval_rows = [
        {
            "employee_user_id": "00123",
            "employee_name": "Synthetic User A",
            "employee_club": "Club A",
            "employee_team": "Alpha",
            "evaluator_user_id": ev,
            "evaluator_name": f"Evaluator {ev}",
            "evaluator_club": "Club A",
            "evaluator_team": "Alpha",
            "relationship_type": "Peer",
            "strength": "1",
            "status": "ACTIVE",
            "year": "2026",
            "evaluation_round": "2",
        }
        for ev in ("EMP02", "EMP03", "EMP04", "EMP05", "EMP06")
    ]
    eval_rows.append({
        "employee_user_id": "00123",
        "employee_name": "Synthetic User A",
        "employee_club": "Club A",
        "employee_team": "Alpha",
        "evaluator_user_id": "SUP01",
        "evaluator_name": "Supervisor One",
        "evaluator_club": "Club A",
        "evaluator_team": "Alpha",
        "relationship_type": "Supervisor",
        "strength": "1",
        "status": "ACTIVE",
        "year": "2026",
        "evaluation_round": "2",
    })
    teams_data = [
        {
            "team_name": "Alpha",
            "spreadsheet_id": "sid_alpha",
            "spreadsheet_url": "https://docs.google.com/spreadsheets/d/sid_alpha",
            "discovery_status": "REGISTERED",
            "access_status": "OK",
            "worksheet_status": "OK",
            "team_member_status": "OK",
            "master_evaluations_status": "OK",
            "df_team_member": pd.DataFrame([
                {
                    "user_id": "00123",
                    "user_eng_name": "Synthetic User A",
                    "user_supervisor_id": "SUP01",
                    "club": "Club A",
                    "team": "Alpha",
                    "unit": "Unit 1",
                    "status": "working",
                },
                {
                    "user_id": "EMP02",
                    "user_eng_name": "Synthetic User B",
                    "user_supervisor_id": "SUP01",
                    "club": "Club A",
                    "team": "Alpha",
                    "unit": "Unit 1",
                    "status": "working",
                },
            ]),
            "df_master_evaluations": pd.DataFrame(eval_rows),
        },
        {
            "team_name": "Beta",
            "spreadsheet_id": "sid_beta",
            "spreadsheet_url": "https://docs.google.com/spreadsheets/d/sid_beta",
            "discovery_status": "REGISTERED",
            "access_status": "OK",
            "worksheet_status": "OK",
            "team_member_status": "OK",
            "master_evaluations_status": "OK",
            "df_team_member": pd.DataFrame(columns=[
                "user_id",
                "user_eng_name",
                "user_supervisor_id",
                "club",
                "team",
                "unit",
                "status",
            ]),
            "df_master_evaluations": pd.DataFrame(columns=[
                "employee_user_id",
                "evaluator_user_id",
                "relationship_type",
                "status",
                "year",
                "evaluation_round",
            ]),
        },
    ]
    res = run_collection_monitoring(
        teams_data=teams_data,
        working_ids=working_ids,
        evaluation_year="2026",
        evaluation_round=2,
    )
    paths = save_monitoring_reports_locally(res, reports_dir=reports_dir)
    return paths["summary"]


class TestMonitoringDashboardBackend(unittest.TestCase):
    def test_verify_access_password_and_fail_closed(self):
        self.assertEqual(verify_access_password("admin-secret", "view-secret", "admin-secret"), "admin")
        self.assertEqual(verify_access_password("view-secret", "view-secret", "admin-secret"), "viewer")
        self.assertIsNone(verify_access_password("wrong", "view-secret", "admin-secret"))
        self.assertIsNone(verify_access_password("", "view-secret", "admin-secret"))
        self.assertIsNone(verify_access_password("", "", ""))

        with tempfile.TemporaryDirectory() as tmpdir:
            env_file = Path(tmpdir) / ".env"
            env_file.write_text(
                'STREAMLIT_VIEWER_PASSWORD="v1"\nSTREAMLIT_ADMIN_PASSWORD=a1\n',
                encoding="utf-8",
            )
            self.assertEqual(read_dashboard_passwords(env_file), ("v1", "a1"))

    def test_load_snapshot_preserves_leading_zeros_and_parses_progress(self):
        self.assertEqual(parse_progress_percentage("75.0%"), 75.0)
        self.assertIsNone(parse_progress_percentage("N/A"))
        self.assertIsNone(parse_progress_percentage(""))

        with tempfile.TemporaryDirectory() as tmpdir:
            rdir = Path(tmpdir)
            summary_path = _create_synthetic_snapshot(rdir)
            runs = list_monitoring_runs(rdir)
            self.assertEqual(len(runs), 1)

            snap = load_monitoring_snapshot(summary_path=summary_path, reports_dir=rdir)
            self.assertIsNotNone(snap)

            # Leading zero on Employee ID must remain exact string '00123'
            mp = snap["reports"]["member_progress"]
            self.assertIn("00123", set(mp["Employee ID"]))
            self.assertNotIn("123", set(mp["Employee ID"]))

            # Project tracker display converts 50.0% -> 50.0 and N/A -> NaN
            disp = snap["project_tracker_display"].set_index("Team Name")
            self.assertEqual(disp.loc["Alpha", "Progress (%)"], 50.0)
            self.assertTrue(math.isnan(disp.loc["Beta", "Progress (%)"]))
            self.assertNotIn("Progress Bar", disp.columns)

            # Filter helpers
            ft = filter_project_tracker(snap["project_tracker_display"], statuses=["IN_PROGRESS"], search_query="alpha")
            self.assertEqual(list(ft["Team Name"]), ["Alpha"])

            fm = filter_member_progress(mp, teams=["Alpha"], search_query="00123")
            self.assertEqual(list(fm["Employee ID"]), ["00123"])

            fi = filter_issue_details(snap["reports"]["issue_details"], issue_types=["NO_RELATIONSHIPS"], search_query="EMP02")
            self.assertEqual(list(fi["Employee ID"]), ["EMP02"])

    def test_run_live_monitoring_scan_reports_progress_and_saves_locally(self):
        progress_events: list[tuple[int, int, str]] = []
        mock_gc = MagicMock()

        with tempfile.TemporaryDirectory() as tmpdir:
            rdir = Path(tmpdir)
            with (
                patch("src.monitoring_dashboard.MONITORING_REPORTS_DIR", rdir),
                patch("src.monitoring_dashboard.get_dashboard_setting", return_value=""),
                patch(
                    "src.monitoring_dashboard.load_account_employees",
                    return_value={"working_ids": {"EMP01", "SUP01"}, "source_file": "EmployeeList-test.xlsx"},
                ),
                patch(
                    "src.monitoring_dashboard.load_spreadsheet_registry",
                    return_value={"Alpha": {"spreadsheet_id": "sid_alpha"}},
                ),
                patch(
                    "src.monitoring_dashboard.load_spreadsheet_cycles",
                    return_value={
                        "sid_alpha": {
                            "team_name": "Alpha",
                            "evaluation_year": "2026",
                            "evaluation_round": 2,
                            "contains_multiple_rounds": False,
                            "verified": True,
                        }
                    },
                ),
                patch("src.monitoring_dashboard.get_authenticated_gspread_client", return_value=mock_gc),
                patch(
                    "src.monitoring_dashboard.discover_team_spreadsheets",
                    return_value=[{
                        "team_name": "Alpha",
                        "spreadsheet_id": "sid_alpha",
                        "spreadsheet_title": "KFP_Team_Evaluations2_Alpha",
                        "spreadsheet_url": "https://docs.google.com/spreadsheets/d/sid_alpha",
                    }],
                ),
                patch(
                    "src.monitoring_dashboard.read_spreadsheet_tabs_with_retry",
                    return_value=(
                        {"team_member", "master_evaluations"},
                        {
                            "team_member": pd.DataFrame([{"user_id": "EMP01", "user_supervisor_id": "SUP01"}]),
                            "master_evaluations": pd.DataFrame(columns=["employee_user_id", "evaluator_user_id"]),
                        },
                    ),
                ),
            ):
                out = run_live_monitoring_scan(
                    progress_callback=lambda c, t, name: progress_events.append((c, t, name)),
                    delay_seconds=0.0,
                )

            self.assertEqual(progress_events, [(1, 1, "Alpha")])
            self.assertEqual(out["account_source_file"], "EmployeeList-test.xlsx")
            self.assertTrue(out["local_paths"]["summary"].exists())

    def test_cloud_service_account_and_sheets_snapshot_and_account_sheet(self):
        # 0. Escaped newlines & space-collapsed PEM in private_key from Secrets UI are normalized
        norm = _normalize_service_account_info({"private_key": "-----BEGIN PRIVATE KEY-----\\nABC\\n-----END PRIVATE KEY-----\\n"})
        self.assertEqual(norm["private_key"], "-----BEGIN PRIVATE KEY-----\nABC\n-----END PRIVATE KEY-----\n")
        norm_spaces = _normalize_service_account_info({"private_key": "-----BEGIN PRIVATE KEY----- ABCD EFGH -----END PRIVATE KEY-----"})
        self.assertEqual(norm_spaces["private_key"], "-----BEGIN PRIVATE KEY-----\nABCDEFGH\n-----END PRIVATE KEY-----\n")

        # 0b. GCP_SERVICE_ACCOUNT_HEX decodes cleanly even with mixed case/whitespace
        hex_payload = '{"type": "service_account", "client_email": "x@y"}'.encode("utf-8").hex().upper()
        with patch.object(st, "secrets", {"GCP_SERVICE_ACCOUNT_HEX": f"  {hex_payload}  "}):
            decoded_sa = _get_streamlit_service_account_info()
        self.assertEqual(decoded_sa, {"type": "service_account", "client_email": "x@y"})

        # 1. Service account auth via st.secrets dict
        with (
            patch("src.sheets_client._get_streamlit_service_account_info", return_value={"type": "service_account"}),
            patch("src.sheets_client.gspread.service_account_from_dict", return_value="sa_client") as mock_sa,
        ):
            client = get_authenticated_gspread_client()
        self.assertEqual(client, "sa_client")
        mock_sa.assert_called_once_with({"type": "service_account"})

        # 2. load_account_employees_from_sheet preserves leading zeros & detects duplicates
        meta_resp = MagicMock()
        meta_resp.status_code = 200
        meta_resp.json.return_value = {
            "properties": {"title": "Account_Employees"},
            "sheets": [{"properties": {"title": "Employees"}}],
        }
        meta_resp.raise_for_status.return_value = None

        mock_gc = MagicMock()
        mock_gc.http_client.request.return_value = meta_resp
        with patch(
            "src.sheets_client.read_spreadsheet_tabs_with_retry",
            return_value=(
                {"Employees"},
                {"Employees": pd.DataFrame([{"Code": "00123"}, {"Code": "00123"}, {"Code": "EMP02"}, {"Code": ""}])},
            ),
        ):
            acc = load_account_employees_from_sheet(mock_gc, "acc_sid")
        self.assertEqual(acc["working_ids"], {"00123", "EMP02"})
        self.assertEqual(acc["counts"]["duplicate_count"], 1)

        # 3. load_monitoring_snapshot_from_sheets reads published tabs for Streamlit Cloud
        tabs = {
            "Project_Tracker": pd.DataFrame([{
                "Evaluation Year": "2026",
                "Evaluation Round": "2",
                "Team Name": "Alpha",
                "Progress Percentage": "80.0%",
                "Progress Bar": "=SPARKLINE(...)",
                "Team Progress Status": "IN_PROGRESS",
            }]),
            "Member_Progress": pd.DataFrame([{
                "Team": "Alpha",
                "Employee ID": "00123",
                "Employment Status": "WORKING",
                "Overall Member Status": "COMPLETED",
            }]),
            "Issue_Details": pd.DataFrame(columns=["Team", "Employee ID", "Issue Type", "Description"]),
            "Team_Member_Sync": pd.DataFrame(columns=["Team", "Employee ID"]),
            "Monitoring_Run_History": pd.DataFrame([{
                "Run ID": "MON_CLOUD_1",
                "Execution Timestamp": "2026-12-07T21:00:00",
                "Evaluation Year": "2026",
                "Evaluation Round": "2",
                "Total Discovered Teams": "1",
                "Teams Completed": "0",
                "Total Expected Working Members": "1",
                "Completed Members": "1",
                "In Progress Members": "0",
                "Not Started Members": "0",
                "Total Issues": "0",
            }]),
        }
        with patch(
            "src.monitoring_dashboard.read_spreadsheet_tabs_with_retry",
            return_value=(set(tabs.keys()), tabs),
        ):
            snap = load_monitoring_snapshot_from_sheets("rep_sid", gc=mock_gc)
        self.assertIsNotNone(snap)
        self.assertEqual(snap["source"], "google_sheets")
        self.assertEqual(snap["run_id"], "MON_CLOUD_1")
        self.assertEqual(snap["project_tracker_display"].iloc[0]["Progress (%)"], 80.0)
        self.assertIn("00123", set(snap["reports"]["member_progress"]["Employee ID"]))

    def test_skip_completed_scans_only_incomplete_and_merges_snapshot(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rdir = Path(tmpdir)
            existing_snapshot = {
                "run_id": "MON_OLD",
                "execution_timestamp": "2026-12-08T00:00:00",
                "evaluation_year": "2026",
                "evaluation_round": "2",
                "reports": {
                    "project_tracker": pd.DataFrame([
                        {"Team Name": "CompletedTeam", "Spreadsheet ID": "sid_done", "Team Progress Status": "COMPLETED", "Working Members": "1", "Completed Members": "1"},
                        {"Team Name": "PendingTeam", "Spreadsheet ID": "sid_pend", "Team Progress Status": "IN_PROGRESS", "Working Members": "1", "Completed Members": "0"},
                    ]),
                    "member_progress": pd.DataFrame([
                        {"Team": "CompletedTeam", "Employee ID": "001", "Overall Member Status": "COMPLETED"},
                        {"Team": "PendingTeam", "Employee ID": "002", "Overall Member Status": "IN_PROGRESS"},
                    ]),
                    "issue_details": pd.DataFrame([
                        {"Issue ID": "ISS-00001", "Team": "PendingTeam", "Employee ID": "002", "Issue Type": "NO_RELATIONSHIPS"},
                    ]),
                    "team_member_sync": pd.DataFrame(),
                },
            }
            discovered = [
                {"team_name": "CompletedTeam", "spreadsheet_id": "sid_done", "spreadsheet_title": "KFP_Team_Evaluations2_CompletedTeam", "spreadsheet_url": "u1"},
                {"team_name": "PendingTeam", "spreadsheet_id": "sid_pend", "spreadsheet_title": "KFP_Team_Evaluations2_PendingTeam", "spreadsheet_url": "u2"},
            ]
            read_calls: list[str] = []

            def fake_read(gc, sid, tabs, retry_forever=True):
                read_calls.append(sid)
                return set(tabs), {
                    "team_member": pd.DataFrame([{"user_id": "002", "user_eng_name": "Bob", "user_kh_name": "Bob", "club": "C", "team": "PendingTeam", "role": "Staff", "user_supervisor_id": ""}]),
                    "master_evaluations": pd.DataFrame(columns=["employee_user_id", "evaluator_user_id", "relationship_type", "status", "year"]),
                }

            with (
                patch("src.monitoring_dashboard.MONITORING_REPORTS_DIR", rdir),
                patch("src.monitoring_dashboard.get_authenticated_gspread_client", return_value=MagicMock()),
                patch("src.monitoring_dashboard.get_dashboard_setting", return_value=""),
                patch("src.monitoring_dashboard.load_account_employees", return_value={"working_ids": {"001", "002"}, "source_file": "acc.xlsx"}),
                patch("src.monitoring_dashboard.load_spreadsheet_registry", return_value={"CompletedTeam": {"spreadsheet_id": "sid_done"}, "PendingTeam": {"spreadsheet_id": "sid_pend"}}),
                patch("src.monitoring_dashboard.load_spreadsheet_cycles", return_value={}),
                patch("src.monitoring_dashboard.discover_team_spreadsheets", return_value=discovered),
                patch("src.monitoring_dashboard.read_spreadsheet_tabs_with_retry", side_effect=fake_read),
            ):
                res = run_live_monitoring_scan(
                    delay_seconds=0.0,
                    skip_completed=True,
                    existing_snapshot=existing_snapshot,
                )

            self.assertEqual(read_calls, ["sid_pend"])
            self.assertEqual(res["scanned_teams_count"], 1)
            self.assertEqual(res["skipped_completed_count"], 1)
            merged_teams = set(res["monitoring_result"]["reports"]["project_tracker"]["Team Name"])
            self.assertEqual(merged_teams, {"CompletedTeam", "PendingTeam"})

    def test_supervisor_conflict_preview_resolve_expected_actual_stale_and_rbac(self):
        from src.sheets_client import find_supervisor_conflict_rows, resolve_supervisor_conflict_cells
        from src.ui.tab_monitor import (
            execute_supervisor_conflict_resolution,
            load_supervisor_conflict_preview,
        )

        tm_values = [
            ["user_id", "user_supervisor_id"],
            ["G4B-585", "G4A-109"],
        ]
        me_values = [
            ["employee_user_id", "evaluator_user_id", "relationship_type"],
            ["G4B-585", "G4A-161", "Supervisor"],
        ]
        mock_gc = MagicMock()
        post_calls: list[dict] = []

        def fake_request(method, url, **kwargs):
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            if method == "get":
                if "team_member" in url:
                    resp.json.return_value = {"values": tm_values}
                else:
                    resp.json.return_value = {"values": me_values}
            elif method == "post":
                post_calls.append(kwargs["json"])
                resp.json.return_value = {}
            return resp

        mock_gc.http_client.request.side_effect = fake_request

        prev = find_supervisor_conflict_rows(mock_gc, "sid_kj", employee_ids=["G4B-585"])
        self.assertEqual(len(prev["rows"]), 1)
        self.assertEqual(prev["rows"][0]["expected_value"], "G4A-109")
        self.assertEqual(prev["rows"][0]["actual_value"], "G4A-161")

        # Stale fingerprint must block update
        with self.assertRaises(RuntimeError):
            resolve_supervisor_conflict_cells(
                mock_gc, "sid_kj", "expected", ["G4B-585"], expected_fingerprint="stale_fp"
            )

        # Keep Expected -> updates master_evaluations.evaluator_user_id
        res_exp = resolve_supervisor_conflict_cells(
            mock_gc, "sid_kj", "expected", ["G4B-585"], expected_fingerprint=prev["fingerprint"]
        )
        self.assertEqual(res_exp["updated_count"], 1)
        self.assertEqual(post_calls[-1]["data"][0]["range"], "'master_evaluations'!B2")
        self.assertEqual(post_calls[-1]["data"][0]["values"], [["G4A-109"]])

        # Keep Actual -> updates team_member.user_supervisor_id
        res_act = resolve_supervisor_conflict_cells(
            mock_gc, "sid_kj", "actual", ["G4B-585"], expected_fingerprint=prev["fingerprint"]
        )
        self.assertEqual(res_act["updated_count"], 1)
        self.assertEqual(post_calls[-1]["data"][0]["range"], "'team_member'!B2")
        self.assertEqual(post_calls[-1]["data"][0]["values"], [["G4A-161"]])

        # Viewer RBAC blocked
        snap = {"reports": {"project_tracker": pd.DataFrame([{"Team Name": "Building KJ", "Spreadsheet ID": "sid_kj"}])}}
        with self.assertRaises(PermissionError):
            load_supervisor_conflict_preview("viewer", snap, "Building KJ")
        with self.assertRaises(PermissionError):
            execute_supervisor_conflict_resolution("viewer", snap, "Building KJ", "expected", ["G4B-585"], prev["fingerprint"])

    def test_not_working_preview_delete_stale_and_rbac(self):
        from src.sheets_client import delete_not_working_rows, find_not_working_rows
        from src.ui.tab_monitor import execute_not_working_resolution, load_not_working_preview

        me_values = [
            ["employee_user_id", "evaluator_user_id", "relationship_type"],
            ["G4B-2230", "G4B-1942", "Peer"],
            ["G4B-1771", "G4B-1942", "Peer"],
            ["G4B-1942", "G4B-2230", "Supervisor"],
            ["KFP1-070", "KFP3-508", "Peer"],
        ]
        tm_values = [
            ["user_id", "user_name", "user_status"],
            ["G4B-2230", "Active Emp", "WORKING"],
            ["G4B-1942", "Left Emp", "NOT_WORKING"],
        ]
        post_calls = []
        mock_gc = MagicMock()

        def fake_request(method, url, **kwargs):
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            if method == "get":
                if "team_member" in url:
                    resp.json.return_value = {"values": tm_values}
                elif "master_evaluations" in url:
                    resp.json.return_value = {"values": me_values}
                else:
                    resp.json.return_value = {
                        "sheets": [
                            {"properties": {"title": "master_evaluations", "sheetId": 101}},
                            {"properties": {"title": "team_member", "sheetId": 202}},
                        ]
                    }
            elif method == "post":
                post_calls.append((url, kwargs["json"]))
                resp.json.return_value = {}
            return resp

        mock_gc.http_client.request.side_effect = fake_request

        prev = find_not_working_rows(mock_gc, "sid_fg", target_user_ids=["G4B-1942"], include_team_member=True)
        self.assertEqual(prev["master_evaluations_count"], 3)
        self.assertEqual(prev["team_member_count"], 1)
        self.assertEqual(prev["total_count"], 4)
        self.assertEqual([r["sheet_row_number"] for r in prev["master_evaluations_rows"]], [2, 3, 4])
        self.assertEqual([r["sheet_row_number"] for r in prev["team_member_rows"]], [3])

        # Stale fingerprint must block deletion
        with self.assertRaises(ValueError):
            delete_not_working_rows(
                mock_gc,
                "sid_fg",
                target_user_ids=["G4B-1942"],
                expected_fingerprint="stale_fp",
                include_team_member=True,
            )

        # Valid deletion deletes descending row numbers in master_evaluations and team_member
        res = delete_not_working_rows(
            mock_gc,
            "sid_fg",
            target_user_ids=["G4B-1942"],
            expected_fingerprint=prev["fingerprint"],
            include_team_member=True,
        )
        self.assertEqual(res["deleted_master_evaluations_rows"], [4, 3, 2])
        self.assertEqual(res["deleted_team_member_rows"], [3])
        self.assertEqual(res["total_deleted_count"], 4)
        self.assertEqual(len(post_calls), 2)
        me_reqs = post_calls[0][1]["requests"]
        self.assertEqual([r["deleteDimension"]["range"]["startIndex"] for r in me_reqs], [3, 2, 1])
        self.assertEqual(me_reqs[0]["deleteDimension"]["range"]["sheetId"], 101)
        tm_reqs = post_calls[1][1]["requests"]
        self.assertEqual([r["deleteDimension"]["range"]["startIndex"] for r in tm_reqs], [2])
        self.assertEqual(tm_reqs[0]["deleteDimension"]["range"]["sheetId"], 202)

        # Viewer RBAC blocked
        snap = {"reports": {"project_tracker": pd.DataFrame([{"Team Name": "Finish Goods", "Spreadsheet ID": "sid_fg"}])}}
        with self.assertRaises(PermissionError):
            load_not_working_preview("viewer", snap, "Finish Goods", ["G4B-1942"])
        with self.assertRaises(PermissionError):
            execute_not_working_resolution("viewer", snap, "Finish Goods", ["G4B-1942"], prev["fingerprint"])

    def test_missing_relationship_status_preview_fill_stale_and_rbac(self):
        from src.sheets_client import (
            fill_missing_relationship_status_cells,
            find_missing_relationship_status_rows,
        )
        from src.ui.tab_monitor import execute_missing_status_resolution, load_missing_status_preview

        me_values = [
            ["employee_user_id", "evaluator_user_id", "relationship_type", "status", "year", "round"],
            ["G4A-291", "G4A-286", "Peer", "", "2026", "2"],
            ["G4A-291", "G4A-287", "Peer", "ACTIVE", "2026", "2"],
            ["G4A-286", "G4A-291", "Peer", "", "2026", "2"],
        ]
        post_calls = []
        mock_gc = MagicMock()

        def fake_request(method, url, **kwargs):
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            if method == "get":
                resp.json.return_value = {"values": me_values}
            elif method == "post":
                post_calls.append(kwargs["json"])
                resp.json.return_value = {}
            return resp

        mock_gc.http_client.request.side_effect = fake_request

        prev = find_missing_relationship_status_rows(mock_gc, "sid_elec")
        self.assertEqual(prev["match_count"], 2)
        self.assertEqual([r["sheet_row_number"] for r in prev["rows"]], [2, 4])
        self.assertEqual(prev["status_col_letter"], "D")

        # Stale fingerprint must block update
        with self.assertRaises(ValueError):
            fill_missing_relationship_status_cells(
                mock_gc,
                "sid_elec",
                target_status="ACTIVE",
                row_numbers=[2, 4],
                expected_fingerprint="stale_fp",
            )

        # Valid update writes ACTIVE to column D rows 2 and 4
        res = fill_missing_relationship_status_cells(
            mock_gc,
            "sid_elec",
            target_status="ACTIVE",
            row_numbers=[2, 4],
            expected_fingerprint=prev["fingerprint"],
        )
        self.assertEqual(res["updated_count"], 2)
        self.assertEqual(res["target_status"], "ACTIVE")
        self.assertEqual(post_calls[-1]["data"][0]["range"], "'master_evaluations'!D2")
        self.assertEqual(post_calls[-1]["data"][1]["range"], "'master_evaluations'!D4")
        self.assertEqual(post_calls[-1]["data"][0]["values"], [["ACTIVE"]])

        # Viewer RBAC blocked
        snap = {"reports": {"project_tracker": pd.DataFrame([{"Team Name": "Electrical", "Spreadsheet ID": "sid_elec"}])}}
        with self.assertRaises(PermissionError):
            load_missing_status_preview("viewer", snap, "Electrical")
        with self.assertRaises(PermissionError):
            execute_missing_status_resolution("viewer", snap, "Electrical", "ACTIVE", [2, 4], prev["fingerprint"])

    def test_unknown_relationship_type_preview_infer_apply_stale_and_rbac(self):
        from src.sheets_client import (
            fill_unknown_relationship_type_cells,
            find_unknown_relationship_type_rows,
        )
        from src.ui.tab_monitor import execute_unknown_rel_resolution, load_unknown_rel_preview

        tm_values = [
            ["user_id", "user_supervisor_id"],
            ["KFP1-010", "G4A-100"],  # KFP1-010 reports to G4A-100
            ["KFP1-011", "KFP1-010"],  # KFP1-011 reports to KFP1-010
            ["KFP1-012", "G4A-100"],  # Peer of KFP1-010
        ]
        me_values = [
            ["employee_user_id", "evaluator_user_id", "relationship_type", "status", "year", "round"],
            ["KFP1-010", "KFP1-011", "", "ACTIVE", "2026", "2"],        # row 2 -> Subordinate (KFP1-011 reports to KFP1-010)
            ["KFP1-010", "G4A-100", "??", "ACTIVE", "2026", "2"],       # row 3 -> Supervisor (KFP1-010 reports to G4A-100)
            ["KFP1-010", "KFP1-012", "", "ACTIVE", "2026", "2"],        # row 4 -> Peer (fallback)
            ["KFP1-010", "KFP1-013", "Peer", "ACTIVE", "2026", "2"],    # row 5 -> valid, ignored
        ]
        post_calls = []
        mock_gc = MagicMock()

        def fake_request(method, url, **kwargs):
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            if method == "get":
                if "team_member" in url:
                    resp.json.return_value = {"values": tm_values}
                else:
                    resp.json.return_value = {"values": me_values}
            elif method == "post":
                post_calls.append(kwargs["json"])
                resp.json.return_value = {}
            return resp

        mock_gc.http_client.request.side_effect = fake_request

        prev = find_unknown_relationship_type_rows(mock_gc, "sid_ga")
        self.assertEqual(prev["match_count"], 3)
        self.assertEqual(prev["rel_col_letter"], "C")
        inferred = [r["inferred_relationship_type"] for r in prev["rows"]]
        self.assertEqual(inferred, ["Subordinate", "Supervisor", "Peer"])

        updates = [
            {"sheet_row_number": r["sheet_row_number"], "relationship_type": r["inferred_relationship_type"]}
            for r in prev["rows"]
        ]

        # Stale fingerprint must block update
        with self.assertRaises(ValueError):
            fill_unknown_relationship_type_cells(
                mock_gc,
                "sid_ga",
                row_updates=updates,
                expected_fingerprint="stale_fp",
            )

        # Valid update writes Subordinate, Supervisor, Peer to column C
        res = fill_unknown_relationship_type_cells(
            mock_gc,
            "sid_ga",
            row_updates=updates,
            expected_fingerprint=prev["fingerprint"],
        )
        self.assertEqual(res["updated_count"], 3)
        self.assertEqual(
            post_calls[-1]["data"],
            [
                {"range": "'master_evaluations'!C2", "values": [["Subordinate"]]},
                {"range": "'master_evaluations'!C3", "values": [["Supervisor"]]},
                {"range": "'master_evaluations'!C4", "values": [["Peer"]]},
            ],
        )

        # Viewer RBAC blocked
        snap = {"reports": {"project_tracker": pd.DataFrame([{"Team Name": "General Accounting", "Spreadsheet ID": "sid_ga"}])}}
        with self.assertRaises(PermissionError):
            load_unknown_rel_preview("viewer", snap, "General Accounting")
        with self.assertRaises(PermissionError):
            execute_unknown_rel_resolution("viewer", snap, "General Accounting", updates, prev["fingerprint"])

        # Typo standardization mode ("normalized") e.g. 'Sabodinate' -> 'Subordinate'
        me_values.append(["KFP1-013", "KFP1-014", "Sabodinate", "ACTIVE", "2026", "2"])
        norm_prev = find_unknown_relationship_type_rows(mock_gc, "sid_fm", mode="normalized")
        self.assertEqual(norm_prev["match_count"], 1)
        self.assertEqual(norm_prev["rows"][0]["inferred_relationship_type"], "Subordinate")
        norm_res = fill_unknown_relationship_type_cells(
            mock_gc,
            "sid_fm",
            row_updates=[{"sheet_row_number": norm_prev["rows"][0]["sheet_row_number"], "relationship_type": "Subordinate"}],
            expected_fingerprint=norm_prev["fingerprint"],
            mode="normalized",
        )
        self.assertEqual(norm_res["updated_count"], 1)
        self.assertEqual(post_calls[-1]["data"], [{"range": "'master_evaluations'!C6", "values": [["Subordinate"]]}])

    def test_invalid_evaluator_preview_delete_stale_and_rbac(self):
        from src.sheets_client import delete_invalid_evaluator_rows, find_invalid_evaluator_rows
        from src.ui.tab_monitor import execute_invalid_evaluator_resolution, load_invalid_evaluator_preview

        me_values = [
            ["employee_user_id", "evaluator_user_id", "relationship_type", "year", "round"],
            ["KFP1-010", "", "Peer", "2026", "2"],       # row 2 -> BLANK
            ["KFP1-010", "BAD ID!", "Peer", "2026", "2"], # row 3 -> MALFORMED
            ["KFP1-010", "G4A-100", "Peer", "2026", "2"], # row 4 -> valid
        ]
        post_calls = []
        mock_gc = MagicMock()

        def fake_request(method, url, **kwargs):
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            if method == "get":
                if "master_evaluations" in url:
                    resp.json.return_value = {"values": me_values}
                else:
                    resp.json.return_value = {
                        "sheets": [{"properties": {"title": "master_evaluations", "sheetId": 303}}]
                    }
            elif method == "post":
                post_calls.append(kwargs["json"])
                resp.json.return_value = {}
            return resp

        mock_gc.http_client.request.side_effect = fake_request

        prev = find_invalid_evaluator_rows(mock_gc, "sid_ga")
        self.assertEqual(prev["match_count"], 2)
        self.assertEqual([r["sheet_row_number"] for r in prev["rows"]], [2, 3])

        # Stale fingerprint must block deletion
        with self.assertRaises(ValueError):
            delete_invalid_evaluator_rows(
                mock_gc,
                "sid_ga",
                row_numbers=[2, 3],
                expected_fingerprint="stale_fp",
            )

        # Valid deletion deletes descending rows 3, 2
        res = delete_invalid_evaluator_rows(
            mock_gc,
            "sid_ga",
            row_numbers=[2, 3],
            expected_fingerprint=prev["fingerprint"],
        )
        self.assertEqual(res["deleted_row_numbers"], [3, 2])
        self.assertEqual(res["deleted_count"], 2)
        reqs = post_calls[-1]["requests"]
        self.assertEqual([r["deleteDimension"]["range"]["startIndex"] for r in reqs], [2, 1])
        self.assertEqual(reqs[0]["deleteDimension"]["range"]["sheetId"], 303)

        # Viewer RBAC blocked
        snap = {"reports": {"project_tracker": pd.DataFrame([{"Team Name": "General Accounting", "Spreadsheet ID": "sid_ga"}])}}
        with self.assertRaises(PermissionError):
            load_invalid_evaluator_preview("viewer", snap, "General Accounting")
        with self.assertRaises(PermissionError):
            execute_invalid_evaluator_resolution("viewer", snap, "General Accounting", [2, 3], prev["fingerprint"])

        # Self-evaluation mode ("self_evaluation")
        me_values.append(["G4B-700", "G4B-700", "Peer", "2026", "2"])  # row 5 -> self-eval
        self_prev = find_invalid_evaluator_rows(mock_gc, "sid_simi", mode="self_evaluation")
        self.assertEqual(self_prev["match_count"], 1)
        self.assertEqual(self_prev["rows"][0]["sheet_row_number"], 5)
        self_res = delete_invalid_evaluator_rows(
            mock_gc,
            "sid_simi",
            row_numbers=[5],
            expected_fingerprint=self_prev["fingerprint"],
            mode="self_evaluation",
        )
        self.assertEqual(self_res["deleted_row_numbers"], [5])
        self.assertEqual(post_calls[-1]["requests"][0]["deleteDimension"]["range"]["startIndex"], 4)

    def test_extra_supervisor_preview_delete_stale_and_rbac(self):
        from src.sheets_client import delete_extra_supervisor_rows, find_extra_supervisor_rows
        from src.ui.tab_monitor import execute_extra_supervisor_resolution, load_extra_supervisor_preview

        tm_values = [
            ["user_id", "user_supervisor_id"],
            ["G4B-494", "G4A-100"],
        ]
        me_values = [
            ["employee_user_id", "evaluator_user_id", "evaluator_name", "relationship_type", "status", "year", "round"],
            ["G4B-494", "G4A-100", "Real Sup", "Supervisor", "ACTIVE", "2026", "2"],   # row 2 -> matches team_member
            ["G4B-494", "G4A-200", "Extra Sup", "Supervisor", "ACTIVE", "2026", "2"],  # row 3 -> extra
            ["G4B-494", "G4A-300", "Peer One", "Peer", "ACTIVE", "2026", "2"],         # row 4 -> Peer
        ]
        post_calls = []
        mock_gc = MagicMock()

        def fake_request(method, url, **kwargs):
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            if method == "get":
                if "team_member" in url:
                    resp.json.return_value = {"values": tm_values}
                elif "master_evaluations" in url:
                    resp.json.return_value = {"values": me_values}
                else:
                    resp.json.return_value = {
                        "sheets": [{"properties": {"title": "master_evaluations", "sheetId": 404}}]
                    }
            elif method == "post":
                post_calls.append(kwargs["json"])
                resp.json.return_value = {}
            return resp

        mock_gc.http_client.request.side_effect = fake_request

        prev = find_extra_supervisor_rows(mock_gc, "sid_it", "G4B-494")
        self.assertEqual(prev["match_count"], 2)
        self.assertEqual(prev["roster_supervisor_id"], "G4A-100")
        self.assertTrue(prev["rows"][0]["matches_team_member_supervisor"])
        self.assertFalse(prev["rows"][1]["matches_team_member_supervisor"])

        # Stale fingerprint must block deletion
        with self.assertRaises(ValueError):
            delete_extra_supervisor_rows(
                mock_gc,
                "sid_it",
                "G4B-494",
                keep_row_number=2,
                delete_row_numbers=[3],
                expected_fingerprint="stale_fp",
            )

        # Keep row 2, delete row 3
        res = delete_extra_supervisor_rows(
            mock_gc,
            "sid_it",
            "G4B-494",
            keep_row_number=2,
            delete_row_numbers=[3],
            expected_fingerprint=prev["fingerprint"],
        )
        self.assertEqual(res["kept_row_number"], 2)
        self.assertEqual(res["deleted_row_numbers"], [3])
        reqs = post_calls[-1]["requests"]
        self.assertEqual([r["deleteDimension"]["range"]["startIndex"] for r in reqs], [2])
        self.assertEqual(reqs[0]["deleteDimension"]["range"]["sheetId"], 404)

        # Viewer RBAC blocked
        snap = {"reports": {"project_tracker": pd.DataFrame([{"Team Name": "IT", "Spreadsheet ID": "sid_it"}])}}
        with self.assertRaises(PermissionError):
            load_extra_supervisor_preview("viewer", snap, "IT", "G4B-494")
        with self.assertRaises(PermissionError):
            execute_extra_supervisor_resolution("viewer", snap, "IT", "G4B-494", 2, [3], prev["fingerprint"])

    def test_duplicate_relationship_preview_delete_stale_and_rbac(self):
        from src.sheets_client import delete_duplicate_relationship_rows, find_duplicate_relationship_rows
        from src.ui.tab_monitor import (
            execute_duplicate_relationship_resolution,
            load_duplicate_relationship_preview,
        )

        me_values = [
            ["employee_user_id", "evaluator_user_id", "relationship_type", "status", "year", "round"],
            ["KFP1-011", "G4A-130", "Subordinate", "ACTIVE", "2026", "2"],  # row 2 -> kept
            ["KFP1-011", "G4A-130", "Subordinate", "ACTIVE", "2026", "2"],  # row 3 -> duplicate
            ["KFP1-011", "G4A-099", "Subordinate", "ACTIVE", "2026", "2"],  # row 4 -> kept
            ["KFP1-011", "G4A-099", "Subordinate", "ACTIVE", "2026", "2"],  # row 5 -> duplicate
            ["KFP1-011", "G4A-130", "Peer", "ACTIVE", "2026", "2"],         # row 6 -> different rel, unique
        ]
        post_calls = []
        mock_gc = MagicMock()

        def fake_request(method, url, **kwargs):
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            if method == "get":
                if "master_evaluations" in url:
                    resp.json.return_value = {"values": me_values}
                else:
                    resp.json.return_value = {
                        "sheets": [{"properties": {"title": "master_evaluations", "sheetId": 505}}]
                    }
            elif method == "post":
                post_calls.append(kwargs["json"])
                resp.json.return_value = {}
            return resp

        mock_gc.http_client.request.side_effect = fake_request

        prev = find_duplicate_relationship_rows(mock_gc, "sid_bc")
        self.assertEqual(prev["match_count"], 2)
        self.assertEqual(prev["duplicate_group_count"], 2)
        self.assertEqual([r["sheet_row_number"] for r in prev["rows"]], [3, 5])
        self.assertEqual([r["kept_row_number"] for r in prev["rows"]], [2, 4])

        # Stale fingerprint must block deletion
        with self.assertRaises(ValueError):
            delete_duplicate_relationship_rows(
                mock_gc,
                "sid_bc",
                row_numbers=[3, 5],
                expected_fingerprint="stale_fp",
            )

        # Valid deletion deletes descending rows 5, 3
        res = delete_duplicate_relationship_rows(
            mock_gc,
            "sid_bc",
            row_numbers=[3, 5],
            expected_fingerprint=prev["fingerprint"],
        )
        self.assertEqual(res["deleted_row_numbers"], [5, 3])
        self.assertEqual(res["deleted_count"], 2)
        reqs = post_calls[-1]["requests"]
        self.assertEqual([r["deleteDimension"]["range"]["startIndex"] for r in reqs], [4, 2])
        self.assertEqual(reqs[0]["deleteDimension"]["range"]["sheetId"], 505)

        # Viewer RBAC blocked
        snap = {"reports": {"project_tracker": pd.DataFrame([{"Team Name": "Building BC", "Spreadsheet ID": "sid_bc"}])}}
        with self.assertRaises(PermissionError):
            load_duplicate_relationship_preview("viewer", snap, "Building BC")
        with self.assertRaises(PermissionError):
            execute_duplicate_relationship_resolution("viewer", snap, "Building BC", [3, 5], prev["fingerprint"])

    def test_missing_supervisor_preview_add_stale_and_rbac(self):
        from src.sheets_client import add_missing_supervisor_rows, find_missing_supervisor_candidates
        from src.ui.tab_monitor import execute_missing_supervisor_resolution, load_missing_supervisor_preview

        tm_values = [
            ["user_id", "user_name", "user_club", "user_team", "user_supervisor_id"],
            ["KFP3-369", "Emp A", "Simi", "Simi", "G4A-100"],  # from team_member.user_supervisor_id
            ["G4B-342", "Emp B", "Simi", "Simi", ""],          # blank in team_member -> reverse Subordinate
            ["G4A-100", "Sup A", "Simi", "Simi", ""],
            ["G4A-200", "Sup B", "Simi", "Simi", ""],
        ]
        me_values = [
            ["employee_user_id", "evaluator_user_id", "relationship_type", "strength", "status", "year", "round"],
            ["G4A-200", "G4B-342", "Subordinate", "1", "ACTIVE", "2026", "2"],
        ]
        post_calls = []
        mock_gc = MagicMock()

        def fake_request(method, url, **kwargs):
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            if method == "get":
                if "team_member" in url:
                    resp.json.return_value = {"values": tm_values}
                else:
                    resp.json.return_value = {"values": me_values}
            elif method == "post":
                post_calls.append((url, kwargs["json"]))
                resp.json.return_value = {}
            return resp

        mock_gc.http_client.request.side_effect = fake_request

        prev = find_missing_supervisor_candidates(
            mock_gc,
            "sid_simi",
            employee_ids=["KFP3-369", "G4B-342"],
            default_year="2026",
            default_round="2",
        )
        self.assertEqual(prev["matched_count"], 2)
        by_emp = {r["employee_user_id"]: r for r in prev["rows"]}
        self.assertEqual(by_emp["KFP3-369"]["supervisor_user_id"], "G4A-100")
        self.assertEqual(by_emp["KFP3-369"]["source"], "team_member.user_supervisor_id")
        self.assertEqual(by_emp["G4B-342"]["supervisor_user_id"], "G4A-200")
        self.assertEqual(by_emp["G4B-342"]["source"], "master_evaluations (reverse Subordinate)")

        rows_to_add = [
            {
                "employee_user_id": r["employee_user_id"],
                "supervisor_user_id": r["supervisor_user_id"],
                "year": r["year"],
                "round": r["round"],
            }
            for r in prev["rows"]
        ]

        # Stale fingerprint must block append
        with self.assertRaises(ValueError):
            add_missing_supervisor_rows(
                mock_gc,
                "sid_simi",
                rows_to_add=rows_to_add,
                expected_fingerprint="stale_fp",
                employee_ids=["KFP3-369", "G4B-342"],
                default_year="2026",
                default_round="2",
            )

        # Valid append writes Supervisor rows aligned with headers
        res = add_missing_supervisor_rows(
            mock_gc,
            "sid_simi",
            rows_to_add=rows_to_add,
            expected_fingerprint=prev["fingerprint"],
            employee_ids=["KFP3-369", "G4B-342"],
            default_year="2026",
            default_round="2",
        )
        self.assertEqual(res["added_count"], 2)
        app_url, app_body = post_calls[-1]
        self.assertIn(":append", app_url)
        self.assertEqual(
            app_body["values"],
            [
                ["G4B-342", "G4A-200", "Supervisor", "1", "ACTIVE", "2026", "2"],
                ["KFP3-369", "G4A-100", "Supervisor", "1", "ACTIVE", "2026", "2"],
            ],
        )

        # Viewer RBAC blocked
        snap = {"reports": {"project_tracker": pd.DataFrame([{"Team Name": "simi", "Spreadsheet ID": "sid_simi"}])}}
        with self.assertRaises(PermissionError):
            load_missing_supervisor_preview("viewer", snap, "simi")
        with self.assertRaises(PermissionError):
            execute_missing_supervisor_resolution("viewer", snap, "simi", rows_to_add, prev["fingerprint"])


class TestMonitoringDashboardApp(unittest.TestCase):
    def test_auth_gate_and_role_views(self):
        st.cache_data.clear()
        with tempfile.TemporaryDirectory() as tmpdir:
            rdir = Path(tmpdir)
            _create_synthetic_snapshot(rdir)

            with (
                patch("src.config.MONITORING_REPORTS_DIR", rdir),
                patch("src.monitoring_dashboard.MONITORING_REPORTS_DIR", rdir),
                patch("src.monitoring_dashboard.read_dashboard_passwords", return_value=("view-pass", "admin-pass")),
            ):
                app_path = str(Path(__file__).resolve().parent.parent / "app.py")
                # 1. Unauthenticated view blocks data & shows login form
                at = AppTest.from_file(app_path, default_timeout=10)
                at.run()
                self.assertEqual(len(at.text_input), 1)
                self.assertEqual(len(at.metric), 0)
                self.assertEqual(len(at.dataframe), 0)

                # 2. Wrong password keeps data hidden
                at.text_input(key="login_password").set_value("bad-pass")
                at.button[0].click().run()
                self.assertEqual(len(at.metric), 0)
                self.assertTrue(any("Invalid password" in e.value for e in at.error))

                # 3. Viewer password unlocks all 5 sidebar sections; Overview shows 6 metrics & no admin controls
                at.text_input(key="login_password").set_value("view-pass")
                at.button[0].click().run()
                at.sidebar.button(key="nav_btn_overview").click().run()
                self.assertGreaterEqual(len(at.metric), 6)
                all_viewer_btn_labels = [b.label for b in at.button]
                self.assertNotIn("Run Live Google Drive Scan", all_viewer_btn_labels)
                self.assertNotIn("Publish to Google Sheets", all_viewer_btn_labels)
                viewer_nav_keys = [b.key for b in at.sidebar.button if b.key and b.key.startswith("nav_btn_")]
                self.assertEqual(
                    viewer_nav_keys,
                    [
                        "nav_btn_home",
                        "nav_btn_overview",
                        "nav_btn_collect_updates",
                        "nav_btn_data_processing",
                        "nav_btn_export",
                    ],
                )

                # 4. Admin password unlocks all 5 sidebar sections & Overview inline toolbar (not sidebar)
                at_admin = AppTest.from_file(app_path, default_timeout=10)
                at_admin.run()
                at_admin.text_input(key="login_password").set_value("admin-pass")
                at_admin.button[0].click().run()
                at_admin.sidebar.button(key="nav_btn_overview").click().run()
                self.assertGreaterEqual(len(at_admin.metric), 6)
                sidebar_admin_btns = [b.label for b in at_admin.sidebar.button]
                main_admin_btns = [b.label for b in at_admin.main.button]
                self.assertNotIn("Run Live Google Drive Scan", sidebar_admin_btns)
                self.assertNotIn("Publish to Google Sheets", sidebar_admin_btns)
                self.assertIn("Run Live Google Drive Scan", main_admin_btns)
                self.assertIn("Publish to Google Sheets", main_admin_btns)
                admin_nav_keys = [b.key for b in at_admin.sidebar.button if b.key and b.key.startswith("nav_btn_")]
                self.assertEqual(
                    admin_nav_keys,
                    [
                        "nav_btn_home",
                        "nav_btn_overview",
                        "nav_btn_collect_updates",
                        "nav_btn_data_processing",
                        "nav_btn_export",
                    ],
                )

    def test_phase1_theme_badges_and_operation_level_rbac(self):
        self.assertEqual(format_status_badge("COMPLETED"), ":green-badge[COMPLETED]")
        self.assertEqual(format_status_badge("INSPECTION_FAILED"), ":red-badge[INSPECTION_FAILED]")
        self.assertEqual(format_status_badge("UNKNOWN_CUSTOM"), ":gray-badge[UNKNOWN_CUSTOM]")

        require_admin("admin", "unit test")
        for bad_role in ("viewer", "", None):
            with self.assertRaises(PermissionError):
                require_admin(bad_role, "unit test")
            with self.assertRaises(PermissionError):
                render_configure_tab(bad_role)
            with self.assertRaises(PermissionError):
                render_formalize_tab(bad_role)

    def test_task_2a_exception_first_sorting_presets_and_column_selection(self):
        raw_df = pd.DataFrame([
            {
                "Team Name": "DoneTeam",
                "Team Progress Status": "COMPLETED",
                "Progress (%)": 100.0,
                "Completed Members": "5",
                "Working Members": "5",
                "Members With Issues": "0",
                "Ready To Add": "0",
                "Missing From Team Member": "0",
                "Spreadsheet URL": "https://example.com/done",
                "Extra Column": "keep-me",
            },
            {
                "Team Name": "MidTeam",
                "Team Progress Status": "IN_PROGRESS",
                "Progress (%)": 80.0,
                "Completed Members": "4",
                "Working Members": "5",
                "Members With Issues": "1",
                "Ready To Add": "0",
                "Missing From Team Member": "0",
                "Spreadsheet URL": "https://example.com/mid",
                "Extra Column": "keep-me",
            },
            {
                "Team Name": "LowTeam",
                "Team Progress Status": "IN_PROGRESS",
                "Progress (%)": 20.0,
                "Completed Members": "1",
                "Working Members": "5",
                "Members With Issues": "4",
                "Ready To Add": "2",
                "Missing From Team Member": "2",
                "Spreadsheet URL": "https://example.com/low",
                "Extra Column": "keep-me",
            },
            {
                "Team Name": "FailTeam",
                "Team Progress Status": "INSPECTION_FAILED",
                "Progress (%)": float("nan"),
                "Completed Members": "0",
                "Working Members": "0",
                "Members With Issues": "0",
                "Ready To Add": "0",
                "Missing From Team Member": "0",
                "Spreadsheet URL": "https://example.com/fail",
                "Extra Column": "keep-me",
            },
            {
                "Team Name": "NotStartedTeam",
                "Team Progress Status": "NOT_STARTED",
                "Progress (%)": 0.0,
                "Completed Members": "0",
                "Working Members": "3",
                "Members With Issues": "3",
                "Ready To Add": "0",
                "Missing From Team Member": "0",
                "Spreadsheet URL": "https://example.com/ns",
                "Extra Column": "keep-me",
            },
        ])
        original_cols = list(raw_df.columns)

        sorted_df = sort_project_tracker_exception_first(raw_df)
        self.assertEqual(
            list(sorted_df["Team Name"]),
            ["FailTeam", "NotStartedTeam", "LowTeam", "MidTeam", "DoneTeam"],
        )

        # Presets filter deterministically without mutating original DataFrame
        self.assertEqual(len(apply_tracker_preset_filter(raw_df, "All")), 5)
        self.assertEqual(
            set(apply_tracker_preset_filter(raw_df, "Needs Attention")["Team Name"]),
            {"FailTeam", "NotStartedTeam", "LowTeam", "MidTeam"},
        )
        self.assertEqual(
            list(apply_tracker_preset_filter(raw_df, "Completed")["Team Name"]),
            ["DoneTeam"],
        )
        self.assertEqual(
            list(apply_tracker_preset_filter(raw_df, "Has Sync Candidates")["Team Name"]),
            ["LowTeam"],
        )

        # Curated vs All Columns toggle preserves source dataset
        curated = select_tracker_display_columns(sorted_df, show_all_columns=False)
        self.assertEqual(list(curated.columns), TRACKER_CURATED_COLUMNS)
        self.assertNotIn("Extra Column", curated.columns)

        restored = select_tracker_display_columns(sorted_df, show_all_columns=True)
        self.assertEqual(list(restored.columns), original_cols)
        self.assertIn("Extra Column", restored.columns)

        # Empty dataset safety
        empty_df = pd.DataFrame(columns=original_cols)
        self.assertTrue(sort_project_tracker_exception_first(empty_df).empty)
        self.assertTrue(apply_tracker_preset_filter(empty_df, "Needs Attention").empty)
        self.assertEqual(
            list(select_tracker_display_columns(empty_df, show_all_columns=False).columns),
            TRACKER_CURATED_COLUMNS,
        )

    def test_task_2a_app_curated_columns_toggle_and_preset_ui(self):
        st.cache_data.clear()
        with tempfile.TemporaryDirectory() as tmpdir:
            rdir = Path(tmpdir)
            _create_synthetic_snapshot(rdir)
            with (
                patch("src.config.MONITORING_REPORTS_DIR", rdir),
                patch("src.monitoring_dashboard.MONITORING_REPORTS_DIR", rdir),
                patch("src.monitoring_dashboard.read_dashboard_passwords", return_value=("view-pass", "admin-pass")),
            ):
                app_path = str(Path(__file__).resolve().parent.parent / "app.py")
                at = AppTest.from_file(app_path, default_timeout=10).run()
                at.text_input(key="login_password").set_value("view-pass")
                at.button[0].click().run()
                at.sidebar.button(key="nav_btn_overview").click().run()
                self.assertEqual(at.exception, [])

                # Default: curated 8 columns in Project_Tracker dataframe
                tracker_df_default = at.dataframe[0].value
                self.assertEqual(list(tracker_df_default.columns), TRACKER_CURATED_COLUMNS)

                # Toggle All Columns -> restores full 24 columns (incl. Progress (%))
                at.toggle(key="tracker_show_all_cols").set_value(True).run()
                self.assertEqual(at.exception, [])
                tracker_df_all = at.dataframe[0].value
                self.assertGreater(len(tracker_df_all.columns), len(TRACKER_CURATED_COLUMNS))
                self.assertIn("Evaluation Year", tracker_df_all.columns)

    def test_task_2b_publish_plan_verification_rbac_and_ui_flows(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rdir = Path(tmpdir)
            summary_path = _create_synthetic_snapshot(rdir)
            snap = load_monitoring_snapshot(summary_path=summary_path, reports_dir=rdir)
            self.assertIsNotNone(snap)

            # 1. Operation-level authorization blocks Viewer publish
            with self.assertRaises(PermissionError):
                execute_verified_publish("viewer", snap, "rep_123", gc=MagicMock())

            # 2. Impact plan distinguishes Replace Snapshot vs Append (Run ID Dedup)
            plan = build_publish_impact_plan(snap, "rep_123")
            self.assertEqual(len(plan), 5)
            ops_by_ws = {row["Worksheet"]: row["Operation"] for row in plan}
            self.assertEqual(ops_by_ws["Project_Tracker"], "Replace Snapshot")
            self.assertEqual(ops_by_ws["Monitoring_Run_History"], "Append (Run ID Dedup)")

            # 3. Result classification: success, duplicate skip, and failure
            ok_summary = summarize_publish_result(
                {
                    "status": "PUBLISHED",
                    "worksheets": {
                        "project_tracker": {"status": "replaced", "rows_written": 2},
                        "member_progress": {"status": "replaced", "rows_written": 2},
                        "issue_details": {"status": "replaced", "rows_written": 1},
                        "team_member_sync": {"status": "replaced", "rows_written": 0},
                        "run_history": {"status": "appended", "rows_appended": 1},
                    },
                },
                snap["run_id"],
            )
            self.assertTrue(ok_summary["verified"])
            self.assertEqual(len(ok_summary["replaced"]), 4)
            self.assertEqual(ok_summary["appended"], ["Monitoring_Run_History"])

            dup_summary = summarize_publish_result(
                {
                    "status": "PUBLISHED",
                    "worksheets": {
                        "project_tracker": {"status": "replaced", "rows_written": 2},
                        "member_progress": {"status": "replaced", "rows_written": 2},
                        "issue_details": {"status": "replaced", "rows_written": 1},
                        "team_member_sync": {"status": "replaced", "rows_written": 0},
                        "run_history": {"status": "skipped_duplicate_run_id", "rows_appended": 0},
                    },
                },
                snap["run_id"],
            )
            self.assertTrue(dup_summary["verified"])
            self.assertEqual(dup_summary["skipped_duplicate"], ["Monitoring_Run_History"])

            fail_summary = summarize_publish_result(
                {"status": "PUBLISHED", "worksheets": {"project_tracker": {"status": "replaced", "rows_written": 2}}},
                snap["run_id"],
            )
            self.assertFalse(fail_summary["verified"])
            self.assertEqual(len(fail_summary["failed"]), 4)

            # 4. execute_verified_publish passes authenticated gc cleanly
            mock_gc = MagicMock()
            with patch(
                "src.ui.tab_monitor.publish_monitoring_reports_to_sheets",
                return_value={
                    "status": "PUBLISHED",
                    "worksheets": {
                        "project_tracker": {"status": "replaced", "rows_written": 2},
                        "member_progress": {"status": "replaced", "rows_written": 2},
                        "issue_details": {"status": "replaced", "rows_written": 1},
                        "team_member_sync": {"status": "replaced", "rows_written": 0},
                        "run_history": {"status": "initialized", "rows_appended": 1},
                    },
                },
            ) as mock_pub:
                verified = execute_verified_publish("admin", snap, "rep_123", gc=mock_gc)
            self.assertTrue(verified["verified"])
            mock_pub.assert_called_once()
            self.assertIs(mock_pub.call_args.kwargs["gc"], mock_gc)

            # 5. AppTest: Live scan failure preserves diagnostics & Publish dialog cancel writes nothing
            st.cache_data.clear()
            with (
                patch("src.config.MONITORING_REPORTS_DIR", rdir),
                patch("src.monitoring_dashboard.MONITORING_REPORTS_DIR", rdir),
                patch("src.monitoring_dashboard.read_dashboard_passwords", return_value=("view-pass", "admin-pass")),
                patch("src.ui.tab_monitor.run_live_monitoring_scan", side_effect=RuntimeError("Quota test error")),
                patch("src.ui.tab_monitor.publish_monitoring_reports_to_sheets") as mock_pub_ui,
            ):
                app_path = str(Path(__file__).resolve().parent.parent / "app.py")
                at_admin = AppTest.from_file(app_path, default_timeout=10).run()
                at_admin.text_input(key="login_password").set_value("admin-pass")
                at_admin.button[0].click().run()
                at_admin.sidebar.button(key="nav_btn_overview").click().run()

                # Trigger failing live scan
                at_admin.button(key="live_scan_btn").click().run()
                self.assertEqual(at_admin.exception, [])
                self.assertIn("Quota test error", at_admin.session_state["last_scan_error"])

                # Open Publish dialog and click Cancel -> zero publish calls
                at_admin.button(key="publish_sheets_btn").click().run()
                self.assertEqual(at_admin.exception, [])
                at_admin.button(key="cancel_publish_dialog_btn").click().run()
                self.assertEqual(at_admin.exception, [])
                mock_pub_ui.assert_not_called()

    def test_task_2c_master_detail_helpers_duplicate_names_and_empty_states(self):
        tracker_df = pd.DataFrame([
            {"Team Name": "Alpha", "Spreadsheet ID": "sid_1", "Team Progress Status": "COMPLETED", "Progress (%)": 100.0},
            {"Team Name": "Alpha", "Spreadsheet ID": "sid_2", "Team Progress Status": "IN_PROGRESS", "Progress (%)": 50.0},
            {"Team Name": "Beta", "Spreadsheet ID": "sid_beta", "Team Progress Status": "NOT_STARTED", "Progress (%)": 0.0},
        ])
        sorted_df = sort_project_tracker_exception_first(tracker_df)
        # Worst-first puts Beta first, then Alpha (sid_2, 50%), then Alpha (sid_1, 100%)
        self.assertEqual(list(sorted_df["Spreadsheet ID"]), ["sid_beta", "sid_2", "sid_1"])

        # Duplicate team names are disambiguated by Spreadsheet ID
        sid, tname = resolve_selected_team_state(sorted_df, [1])
        self.assertEqual((sid, tname), ("sid_2", "Alpha"))

        # Filtering out the selected team detects non-visibility cleanly
        only_completed = apply_tracker_preset_filter(sorted_df, "Completed")
        self.assertFalse(is_team_visible_in_tracker(only_completed, "sid_2", "Alpha"))
        self.assertTrue(is_team_visible_in_tracker(only_completed, "sid_1", "Alpha"))

        # Detail framing scopes members, issues, and sync by team / spreadsheet ID
        df_m = pd.DataFrame([{"Team": "Alpha", "Employee ID": "EMP01"}, {"Team": "Gamma", "Employee ID": "EMP02"}])
        df_i = pd.DataFrame([{"Team": "Alpha", "Issue Type": "INSUFFICIENT_PEERS", "Employee ID": "EMP01"}])
        df_s = pd.DataFrame([
            {"Team": "Alpha", "Spreadsheet ID": "sid_1", "Employee ID": "EMP01"},
            {"Team": "Alpha", "Spreadsheet ID": "sid_2", "Employee ID": "EMP09"},
        ])
        sm, si, ss = filter_detail_frames_for_team(df_m, df_i, df_s, team_name="Alpha", spreadsheet_id="sid_2")
        self.assertEqual(list(sm["Employee ID"]), ["EMP01"])
        self.assertEqual(list(si["Employee ID"]), ["EMP01"])
        self.assertEqual(list(ss["Employee ID"]), ["EMP09"])

        # Team with 0 members/issues/sync returns empty detail frames cleanly
        bm, bi, bs = filter_detail_frames_for_team(df_m, df_i, df_s, team_name="Beta", spreadsheet_id="sid_beta")
        self.assertTrue(bm.empty)
        self.assertTrue(bi.empty)
        self.assertTrue(bs.empty)

        # Deselecting restores complete datasets
        am, ai, as_ = filter_detail_frames_for_team(df_m, df_i, df_s, team_name="", spreadsheet_id="")
        self.assertEqual(len(am), 2)
        self.assertEqual(len(ai), 1)
        self.assertEqual(len(as_), 2)

    def test_task_2c_app_master_detail_selection_deselection_and_filter_reset(self):
        st.cache_data.clear()
        with tempfile.TemporaryDirectory() as tmpdir:
            rdir = Path(tmpdir)
            _create_synthetic_snapshot(rdir)
            with (
                patch("src.config.MONITORING_REPORTS_DIR", rdir),
                patch("src.monitoring_dashboard.MONITORING_REPORTS_DIR", rdir),
                patch("src.monitoring_dashboard.read_dashboard_passwords", return_value=("view-pass", "admin-pass")),
            ):
                app_path = str(Path(__file__).resolve().parent.parent / "app.py")
                at = AppTest.from_file(app_path, default_timeout=10).run()
                at.text_input(key="login_password").set_value("view-pass")
                at.button[0].click().run()
                at.sidebar.button(key="nav_btn_overview").click().run()
                self.assertEqual(at.exception, [])
                self.assertIn("All Teams Details", [s.value for s in at.subheader])

                # In sorted view: row 0 is Beta (INSPECTION_FAILED), row 1 is Alpha (IN_PROGRESS, 50%)
                # Select row 1 (Alpha) -> detail header updates to 'Team Details: Alpha'
                at.session_state["tracker_table"] = {"selection": {"rows": [1], "columns": [], "cells": []}}
                at.run()
                self.assertEqual(at.exception, [])
                self.assertEqual(at.session_state["selected_team_name"], "Alpha")
                self.assertIn("Team Details: Alpha", [s.value for s in at.subheader])

                # Clear Selection button restores All Teams Details
                at.button(key="clear_team_selection_btn").click().run()
                self.assertEqual(at.exception, [])
                self.assertEqual(at.session_state["selected_team_name"], "")
                self.assertIn("All Teams Details", [s.value for s in at.subheader])

                # Select row 0 (Beta: 0 members, 0 sync, 1 header issue) -> shows empty-state info messages
                at.session_state["tracker_table"] = {"selection": {"rows": [0], "columns": [], "cells": []}}
                at.run()
                self.assertEqual(at.exception, [])
                self.assertEqual(at.session_state["selected_team_name"], "Beta")
                self.assertTrue(any("No member progress rows for 'Beta'" in i.value for i in at.info))
                self.assertTrue(any("No pending team_member sync items for 'Beta'" in i.value for i in at.info))
                self.assertIn("Issue Details (1)", [t.label for t in at.tabs])

                # Changing Quick Filter to 'In Progress' hides Beta and puts Alpha at row 0 ->
                # stale row index 0 must NOT accidentally select Alpha; selection clears safely!
                at.pills(key="tracker_preset_pill").set_value("In Progress").run()
                self.assertEqual(at.exception, [])
                self.assertEqual(at.session_state["selected_team_name"], "")
                self.assertIn("All Teams Details", [s.value for s in at.subheader])

    def test_team_header_repair_and_empty_team_deletion_quick_action(self):
        import json

        from src.config import EVALUATION_COLUMNS, STANDARDIZED_USER_COLUMNS
        from src.sheets_client import (
            inspect_team_sheet_header_and_records,
            repair_team_sheet_headers,
            trash_empty_team_spreadsheet,
        )
        from src.ui.tab_monitor import (
            execute_delete_empty_team_resolution,
            execute_team_header_repair_resolution,
            load_team_header_or_delete_preview,
        )

        # 1. Sheet with data in Row 1 (missing headers, 1 relation record) -> blocks deletion & inserts header row safely
        ws_tm = MagicMock()
        ws_tm.title = "team_member"
        ws_tm.col_count = 10
        ws_tm.row_count = 60
        ws_tm.get_all_values.return_value = [list(STANDARDIZED_USER_COLUMNS), ["G4A-100", "", "Sok", "", "", "", "IT", "IT", "", "working"]]

        ws_me_data = MagicMock()
        ws_me_data.title = "master_evaluations"
        ws_me_data.col_count = 12
        ws_me_data.row_count = 60
        ws_me_data.get_all_values.return_value = [
            ["G4A-100", "Sok", "IT", "IT", "G4A-200", "Peer A", "IT", "IT", "Peer", "1", "ACTIVE", "2026"]
        ]

        mock_sh = MagicMock()
        mock_sh.title = "KFP_Team_Evaluations2_Peeling"
        mock_sh.worksheets.return_value = [ws_tm, ws_me_data]
        mock_gc = MagicMock()
        mock_gc.open_by_key.return_value = mock_sh

        prev_non_empty = inspect_team_sheet_header_and_records(mock_gc, "sid_peel")
        self.assertTrue(prev_non_empty["accessible"])
        self.assertEqual(prev_non_empty["relation_record_count"], 1)
        self.assertTrue(prev_non_empty["me_row1_is_data"])
        self.assertFalse(prev_non_empty["can_delete_team"])
        self.assertEqual(prev_non_empty["recommended_action"], "add_headers")

        # Refuses to delete when relation_record_count > 0
        with self.assertRaises(ValueError):
            trash_empty_team_spreadsheet(mock_gc, "sid_peel", prev_non_empty["fingerprint"])

        # Repairs by inserting header row at index 1 without overwriting Row 1 data
        rep = repair_team_sheet_headers(mock_gc, "sid_peel", prev_non_empty["fingerprint"])
        ws_me_data.insert_row.assert_called_once_with(list(EVALUATION_COLUMNS), index=1, value_input_option="RAW")
        self.assertTrue(any("Inserted standard header row" in a for a in rep["repaired_actions"]))

        # Stale fingerprint rejected
        with self.assertRaises(RuntimeError):
            repair_team_sheet_headers(mock_gc, "sid_peel", "stale_fp")

        # 2. Accessible sheet with 0 relation records -> allows trashing & removes from registry + snapshot
        ws_me_empty = MagicMock()
        ws_me_empty.title = "master_evaluations"
        ws_me_empty.get_all_values.return_value = [list(EVALUATION_COLUMNS), ["", "", "", "", "", "", "", "", "", "", "", ""]]
        mock_sh.worksheets.return_value = [ws_tm, ws_me_empty]
        trash_resp = MagicMock()
        trash_resp.raise_for_status = MagicMock()
        mock_gc.http_client.request.return_value = trash_resp

        prev_empty = inspect_team_sheet_header_and_records(mock_gc, "sid_empty")
        self.assertEqual(prev_empty["relation_record_count"], 0)
        self.assertTrue(prev_empty["can_delete_team"])
        self.assertEqual(prev_empty["recommended_action"], "delete_team")

        with tempfile.TemporaryDirectory() as tmpdir:
            tpath = Path(tmpdir)
            reg_file = tpath / "team_spreadsheets.json"
            reg_file.write_text(
                json.dumps({
                    "Peeling (Zone2) M": {"spreadsheet_id": "sid_empty", "spreadsheet_title": "Peel"},
                    "Alpha": {"spreadsheet_id": "sid_alpha", "spreadsheet_title": "Alpha"},
                }),
                encoding="utf-8",
            )
            snap = {
                "run_id": "MON_OLD",
                "execution_timestamp": "2026-12-09T00:00:00",
                "evaluation_year": "2026",
                "evaluation_round": "2",
                "reports": {
                    "project_tracker": pd.DataFrame([
                        {"Team Name": "Peeling (Zone2) M", "Spreadsheet ID": "sid_empty", "Team Progress Status": "INSPECTION_FAILED", "Working Members": "0", "Completed Members": "0", "Members In Progress": "0", "Members Not Started": "0", "Not Working Members": "0", "Access Status": "FAILED", "Worksheet Status": "FAILED", "Header Status": "FAILED", "Progress Percentage": "N/A"},
                        {"Team Name": "Alpha", "Spreadsheet ID": "sid_alpha", "Team Progress Status": "COMPLETED", "Working Members": "5", "Completed Members": "5", "Members In Progress": "0", "Members Not Started": "0", "Not Working Members": "0", "Access Status": "OK", "Worksheet Status": "OK", "Header Status": "OK", "Progress Percentage": "100.0%"},
                    ]),
                    "member_progress": pd.DataFrame([{"Team": "Alpha", "Employee ID": "G4A-100"}]),
                    "issue_details": pd.DataFrame([{"Issue ID": "ISS-00087", "Team": "Peeling (Zone2) M", "Issue Type": "INACCESSIBLE_SPREADSHEET"}]),
                    "team_member_sync": pd.DataFrame(),
                },
            }

            # Viewer RBAC blocked
            with self.assertRaises(PermissionError):
                load_team_header_or_delete_preview("viewer", snap, "Peeling (Zone2) M", gc=mock_gc)
            with self.assertRaises(PermissionError):
                execute_team_header_repair_resolution("viewer", snap, "Peeling (Zone2) M", prev_empty["fingerprint"], gc=mock_gc)
            with self.assertRaises(PermissionError):
                execute_delete_empty_team_resolution("viewer", snap, "Peeling (Zone2) M", prev_empty["fingerprint"], gc=mock_gc)

            outcome = execute_delete_empty_team_resolution(
                role="admin",
                snapshot=snap,
                team_name="Peeling (Zone2) M",
                expected_fingerprint=prev_empty["fingerprint"],
                spreadsheet_id="sid_empty",
                trash_in_drive=True,
                registry_path=reg_file,
                reports_dir=tpath / "reports",
                gc=mock_gc,
            )
            self.assertEqual(outcome["status"], "deleted")
            self.assertTrue(outcome["trash"]["trashed_in_drive"])
            saved_reg = json.loads(reg_file.read_text(encoding="utf-8"))
            self.assertNotIn("Peeling (Zone2) M", saved_reg)
            self.assertIn("Alpha", saved_reg)
            new_snap = outcome["snapshot"]
            self.assertEqual(list(new_snap["reports"]["project_tracker"]["Team Name"]), ["Alpha"])
            self.assertTrue(new_snap["reports"]["issue_details"].empty)

    def test_delete_empty_team_continues_when_drive_trash_raises_api_error(self):
        import json

        import gspread

        from src.config import EVALUATION_COLUMNS, STANDARDIZED_USER_COLUMNS
        from src.sheets_client import inspect_team_sheet_header_and_records
        from src.ui.tab_monitor import execute_delete_empty_team_resolution

        ws_tm = MagicMock()
        ws_tm.title = "team_member"
        ws_tm.col_count = 10
        ws_tm.row_count = 60
        ws_tm.get_all_values.return_value = [list(STANDARDIZED_USER_COLUMNS)]

        ws_me_empty = MagicMock()
        ws_me_empty.title = "master_evaluations"
        ws_me_empty.col_count = 12
        ws_me_empty.row_count = 60
        ws_me_empty.get_all_values.return_value = [list(EVALUATION_COLUMNS)]

        mock_sh = MagicMock()
        mock_sh.title = "Empty_Team_Sheet"
        mock_sh.worksheets.return_value = [ws_tm, ws_me_empty]
        mock_gc = MagicMock()
        mock_gc.open_by_key.return_value = mock_sh

        err_resp = MagicMock()
        err_resp.status_code = 403
        err_resp.reason = "Forbidden"
        err_resp.text = '{"error": {"code": 403, "message": "Insufficient Permission"}}'
        err_resp.json.return_value = {"error": {"code": 403, "message": "Insufficient Permission"}}
        mock_gc.http_client.request.side_effect = gspread.exceptions.APIError(err_resp)

        prev_empty = inspect_team_sheet_header_and_records(mock_gc, "sid_empty_403")
        self.assertTrue(prev_empty["can_delete_team"])

        with tempfile.TemporaryDirectory() as tmpdir:
            tpath = Path(tmpdir)
            reg_file = tpath / "team_spreadsheets.json"
            registry = {"Empty Team 67": {"spreadsheet_id": "sid_empty_403", "spreadsheet_title": "Empty"}}
            tracker_rows = [
                {
                    "Team Name": "Empty Team 67",
                    "Spreadsheet ID": "sid_empty_403",
                    "Team Progress Status": "INSPECTION_FAILED",
                    "Working Members": "0",
                    "Completed Members": "0",
                    "Members In Progress": "0",
                    "Members Not Started": "0",
                    "Not Working Members": "0",
                    "Access Status": "OK",
                    "Worksheet Status": "OK",
                    "Header Status": "OK",
                    "Progress Percentage": "N/A",
                }
            ]
            for idx in range(1, 67):
                tname = f"Team {idx:02d}"
                sid = f"sid_{idx:02d}"
                registry[tname] = {"spreadsheet_id": sid, "spreadsheet_title": tname}
                tracker_rows.append(
                    {
                        "Team Name": tname,
                        "Spreadsheet ID": sid,
                        "Team Progress Status": "COMPLETED",
                        "Working Members": "2",
                        "Completed Members": "2",
                        "Members In Progress": "0",
                        "Members Not Started": "0",
                        "Not Working Members": "0",
                        "Access Status": "OK",
                        "Worksheet Status": "OK",
                        "Header Status": "OK",
                        "Progress Percentage": "100.0%",
                    }
                )
            reg_file.write_text(json.dumps(registry), encoding="utf-8")

            snap = {
                "run_id": "MON_OLD_67",
                "execution_timestamp": "2026-12-09T00:00:00",
                "evaluation_year": "2026",
                "evaluation_round": "2",
                "reports": {
                    "project_tracker": pd.DataFrame(tracker_rows),
                    "member_progress": pd.DataFrame([{"Team": "Team 01", "Employee ID": "G4A-100"}]),
                    "issue_details": pd.DataFrame([{"Issue ID": "ISS-00001", "Team": "Empty Team 67", "Issue Type": "EMPTY_TEAM"}]),
                    "team_member_sync": pd.DataFrame(),
                },
            }

            outcome = execute_delete_empty_team_resolution(
                role="admin",
                snapshot=snap,
                team_name="Empty Team 67",
                expected_fingerprint=prev_empty["fingerprint"],
                spreadsheet_id="sid_empty_403",
                trash_in_drive=True,
                registry_path=reg_file,
                reports_dir=tpath / "reports",
                gc=mock_gc,
            )

            self.assertEqual(outcome["status"], "deleted")
            self.assertFalse(outcome["trash"]["trashed_in_drive"])
            self.assertIn("403", outcome["trash"]["drive_trash_error"])

            saved_reg = json.loads(reg_file.read_text(encoding="utf-8"))
            self.assertNotIn("Empty Team 67", saved_reg)
            self.assertEqual(len(saved_reg), 66)

            new_snap = outcome["snapshot"]
            self.assertEqual(new_snap["summary"]["Total Discovered Teams"], "66")
            self.assertEqual(len(new_snap["reports"]["project_tracker"]), 66)
            self.assertNotIn("Empty Team 67", list(new_snap["reports"]["project_tracker"]["Team Name"]))
            self.assertTrue(new_snap["reports"]["issue_details"].empty)

    def test_no_relationships_supervisor_subordinate_optional_peers_quick_action(self):
        from src.config import EVALUATION_COLUMNS, STANDARDIZED_USER_COLUMNS
        from src.sheets_client import (
            add_no_relationships_rows,
        )
        from src.ui.tab_monitor import (
            execute_no_relationships_resolution,
            load_no_relationships_preview,
        )

        # Team "simi" roster:
        # - G4A-240: manager with NO_RELATIONSHIPS (supervisor KFP1-001 via global_users_df; direct reports G4B-2330, G4B-2318)
        # - G4B-2330: staff with NO_RELATIONSHIPS (supervisor G4A-240; teammates G4B-2318, G4B-2319, G4B-2320; G4B-9999 resigned)
        # - G4B-2319 already listed G4B-2330 as Peer in master_evaluations (reciprocal peer priority)
        tm_rows = [
            list(STANDARDIZED_USER_COLUMNS),
            ["G4A-240", "", "MGR SIMI", "", "", "", "Processing", "simi", "", "working"],
            ["G4B-2330", "", "STAFF TARGET", "G4A-240", "", "", "Processing", "simi", "", "working"],
            ["G4B-2318", "", "TEAMMATE SAME SUP 1", "G4A-240", "", "", "Processing", "simi", "", "working"],
            ["G4B-2319", "", "TEAMMATE RECIPROCAL", "G4A-240", "", "", "Processing", "simi", "", "working"],
            ["G4B-2320", "", "TEAMMATE OTHER SUP", "KFP1-050", "", "", "Processing", "simi", "", "working"],
            ["G4B-9999", "", "RESIGNED MEMBER", "G4A-240", "", "", "Processing", "simi", "", "resigned"],
            ["G4B-8888", "", "SNAPSHOT NOT WORKING", "G4A-240", "", "", "Processing", "simi", "", "working"],
        ]
        me_rows = [
            list(EVALUATION_COLUMNS),
            # Reciprocal peer: G4B-2319 already evaluates G4B-2330 as Peer
            ["G4B-2319", "TEAMMATE RECIPROCAL", "Processing", "simi", "G4B-2330", "STAFF TARGET", "Processing", "simi", "Peer", "1", "ACTIVE", "2026"],
        ]

        global_users = pd.DataFrame([
            {"user_id": "G4A-240", "user_eng_name": "MGR SIMI", "club": "Processing", "team": "simi", "user_supervisor_id": "KFP1-001", "status": "working"},
            {"user_id": "KFP1-001", "user_eng_name": "DIRECTOR ONE", "club": "Executive", "team": "CEO", "user_supervisor_id": "", "status": "working"},
        ])

        mock_gc = MagicMock()
        appended_payloads: list[dict] = []

        def _fake_request(method, url, **kwargs):
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            if method == "get" and "'team_member'" in url:
                resp.json.return_value = {"values": tm_rows}
            elif method == "get" and "'master_evaluations'" in url:
                resp.json.return_value = {"values": me_rows}
            elif method == "post" and ":append" in url:
                appended_payloads.append(kwargs.get("json", {}))
                resp.json.return_value = {"updates": {"updatedRows": len(kwargs.get("json", {}).get("values", []))}}
            else:
                resp.json.return_value = {}
            return resp

        mock_gc.http_client.request.side_effect = _fake_request

        snap = {
            "run_id": "MON_SIMI",
            "evaluation_year": "2026",
            "evaluation_round": "2",
            "reports": {
                "project_tracker": pd.DataFrame([
                    {"Team Name": "simi", "Spreadsheet ID": "sid_simi", "Team Progress Status": "IN_PROGRESS"},
                ]),
                "member_progress": pd.DataFrame([
                    {"Team": "simi", "Employee ID": "G4B-8888", "Employment Status": "NOT_WORKING"},
                    {"Team": "simi", "Employee ID": "G4B-2330", "Employment Status": "WORKING"},
                ]),
                "issue_details": pd.DataFrame([
                    {"Issue ID": "ISS-00021", "Team": "simi", "Employee ID": "G4B-2330", "Issue Type": "NO_RELATIONSHIPS"},
                    {"Issue ID": "ISS-00026", "Team": "simi", "Employee ID": "G4A-240", "Issue Type": "NO_RELATIONSHIPS"},
                ]),
                "team_member_sync": pd.DataFrame(),
            },
        }

        # 1. Viewer RBAC blocked
        with self.assertRaises(PermissionError):
            load_no_relationships_preview("viewer", snap, "simi", gc=mock_gc)
        with self.assertRaises(PermissionError):
            execute_no_relationships_resolution("viewer", snap, "simi", [], "fp", gc=mock_gc)

        # 2. Preview WITHOUT optional teammate peers -> only Supervisor + Subordinate rows
        prev_no_peers = load_no_relationships_preview(
            role="admin",
            snapshot=snap,
            team_name="simi",
            employee_ids=["G4A-240", "G4B-2330"],
            include_teammate_peers=False,
            global_users_df=global_users,
            gc=mock_gc,
        )
        self.assertEqual(prev_no_peers["peer_count"], 0)
        self.assertEqual(prev_no_peers["supervisor_count"], 2)  # KFP1-001 for G4A-240, G4A-240 for G4B-2330
        # G4A-240 gets working direct reports G4B-2318, G4B-2319, G4B-2330 (excludes resigned G4B-9999 & NOT_WORKING G4B-8888)
        mgr_subs = [
            r["evaluator_user_id"]
            for r in prev_no_peers["rows"]
            if r["employee_user_id"] == "G4A-240" and r["relationship_type"] == "Subordinate"
        ]
        self.assertEqual(mgr_subs, ["G4B-2318", "G4B-2319", "G4B-2330"])

        # 3. Preview WITH optional teammate peers (max_peers_per_employee=2)
        prev_with_peers = load_no_relationships_preview(
            role="admin",
            snapshot=snap,
            team_name="simi",
            employee_ids=["G4B-2330"],
            include_teammate_peers=True,
            max_peers_per_employee=2,
            global_users_df=global_users,
            gc=mock_gc,
        )
        # Fingerprint is sheet-state invariant across UI options!
        self.assertEqual(prev_with_peers["fingerprint"], prev_no_peers["fingerprint"])
        emp_rows = prev_with_peers["rows"]
        self.assertEqual(
            [(r["relationship_type"], r["evaluator_user_id"]) for r in emp_rows],
            [
                ("Supervisor", "G4A-240"),
                ("Peer", "G4B-2319"),  # Reciprocal peer prioritized first
                ("Peer", "G4B-2318"),  # Same-supervisor teammate second
            ],
        )

        # 4. Self-evaluation & stale fingerprint rejected
        with self.assertRaises(ValueError):
            add_no_relationships_rows(
                mock_gc,
                "sid_simi",
                [{"employee_user_id": "G4B-2330", "evaluator_user_id": "G4B-2330", "relationship_type": "Peer"}],
                prev_with_peers["fingerprint"],
            )
        with self.assertRaises(ValueError):
            add_no_relationships_rows(
                mock_gc,
                "sid_simi",
                emp_rows,
                "stale_fingerprint",
                default_year="2026",
                default_round="2",
                global_users_df=global_users,
            )

        # 5. Execute resolution appends all 3 rows in one batch and rescans single team
        with patch("src.ui.tab_monitor.rescan_single_team_into_snapshot") as mock_rescan:
            mock_rescan.return_value = {"snapshot": snap, "team_name": "simi"}
            outcome = execute_no_relationships_resolution(
                role="admin",
                snapshot=snap,
                team_name="simi",
                rows_to_add=emp_rows,
                expected_fingerprint=prev_with_peers["fingerprint"],
                global_users_df=global_users,
                gc=mock_gc,
            )
        self.assertEqual(outcome["status"], "added")
        self.assertEqual(outcome["add"]["added_count"], 3)
        self.assertEqual(len(appended_payloads), 1)
        self.assertEqual(len(appended_payloads[0]["values"]), 3)
        mock_rescan.assert_called_once()

    def test_insufficient_peers_quick_action_reuses_no_relationships_workflow(self):
        from src.config import EVALUATION_COLUMNS, STANDARDIZED_USER_COLUMNS
        from src.sheets_client import add_no_relationships_rows
        from src.ui.tab_monitor import (
            execute_no_relationships_resolution,
            load_no_relationships_preview,
        )

        # Team "alpha" roster:
        # - MGR-01: manager with INSUFFICIENT_PEERS (already has 1 Peer PEER-01; missing Supervisor DIR-01 via
        #   global_users_df, missing Subordinates SUB-01 & SUB-02, plus teammates TM-RECIP & TM-OTHER)
        # - STAFF-01: staff with INSUFFICIENT_PEERS (already has Supervisor MGR-01 and Peer PEER-01; should NOT
        #   re-suggest MGR-01 or PEER-01 as Peer, and should suggest TM-RECIP, SUB-01, SUB-02, TM-OTHER)
        tm_rows = [
            list(STANDARDIZED_USER_COLUMNS),
            ["MGR-01", "", "MANAGER ONE", "", "", "", "Ops", "alpha", "", "working"],
            ["STAFF-01", "", "STAFF ONE", "MGR-01", "", "", "Ops", "alpha", "", "working"],
            ["PEER-01", "", "EXISTING PEER", "MGR-01", "", "", "Ops", "alpha", "", "working"],
            ["SUB-01", "", "DIRECT REPORT 1", "MGR-01", "", "", "Ops", "alpha", "", "working"],
            ["SUB-02", "", "DIRECT REPORT 2", "MGR-01", "", "", "Ops", "alpha", "", "working"],
            ["TM-RECIP", "", "RECIPROCAL TEAMMATE", "MGR-01", "", "", "Ops", "alpha", "", "working"],
            ["TM-OTHER", "", "OTHER TEAMMATE", "DIR-01", "", "", "Ops", "alpha", "", "working"],
            ["TM-RESIGNED", "", "RESIGNED USER", "MGR-01", "", "", "Ops", "alpha", "", "resigned"],
            ["TM-NOTWORK", "", "SNAPSHOT NOT WORKING", "MGR-01", "", "", "Ops", "alpha", "", "working"],
        ]
        me_rows = [
            list(EVALUATION_COLUMNS),
            # MGR-01 already has 1 active Peer (PEER-01) -> triggers INSUFFICIENT_PEERS
            ["MGR-01", "MANAGER ONE", "Ops", "alpha", "PEER-01", "EXISTING PEER", "Ops", "alpha", "Peer", "1", "ACTIVE", "2026"],
            # STAFF-01 already has active Supervisor (MGR-01) and 1 active Peer (PEER-01) -> INSUFFICIENT_PEERS
            ["STAFF-01", "STAFF ONE", "Ops", "alpha", "MGR-01", "MANAGER ONE", "Ops", "alpha", "Supervisor", "1", "ACTIVE", "2026"],
            ["STAFF-01", "STAFF ONE", "Ops", "alpha", "PEER-01", "EXISTING PEER", "Ops", "alpha", "Peer", "1", "ACTIVE", "2026"],
            # Reciprocal peers: TM-RECIP already lists MGR-01 and STAFF-01 as Peer
            ["TM-RECIP", "RECIPROCAL TEAMMATE", "Ops", "alpha", "MGR-01", "MANAGER ONE", "Ops", "alpha", "Peer", "1", "ACTIVE", "2026"],
            ["TM-RECIP", "RECIPROCAL TEAMMATE", "Ops", "alpha", "STAFF-01", "STAFF ONE", "Ops", "alpha", "Peer", "1", "ACTIVE", "2026"],
        ]
        global_users = pd.DataFrame([
            {"user_id": "MGR-01", "user_eng_name": "MANAGER ONE", "club": "Ops", "team": "alpha", "user_supervisor_id": "DIR-01", "status": "working"},
            {"user_id": "DIR-01", "user_eng_name": "DIRECTOR ONE", "club": "Exec", "team": "CEO", "user_supervisor_id": "", "status": "working"},
        ])

        mock_gc = MagicMock()
        appended_payloads: list[dict] = []

        def _fake_request(method, url, **kwargs):
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            if method == "get" and "'team_member'" in url:
                resp.json.return_value = {"values": tm_rows}
            elif method == "get" and "'master_evaluations'" in url:
                resp.json.return_value = {"values": me_rows}
            elif method == "post" and ":append" in url:
                appended_payloads.append(kwargs.get("json", {}))
                resp.json.return_value = {"updates": {"updatedRows": len(kwargs.get("json", {}).get("values", []))}}
            else:
                resp.json.return_value = {}
            return resp

        mock_gc.http_client.request.side_effect = _fake_request

        snap = {
            "run_id": "MON_ALPHA",
            "evaluation_year": "2026",
            "evaluation_round": "2",
            "reports": {
                "project_tracker": pd.DataFrame([
                    {"Team Name": "alpha", "Spreadsheet ID": "sid_alpha", "Team Progress Status": "IN_PROGRESS"},
                ]),
                "member_progress": pd.DataFrame([
                    {"Team": "alpha", "Employee ID": "TM-NOTWORK", "Employment Status": "NOT_WORKING"},
                    {"Team": "alpha", "Employee ID": "MGR-01", "Employment Status": "WORKING"},
                    {"Team": "alpha", "Employee ID": "STAFF-01", "Employment Status": "WORKING"},
                ]),
                "issue_details": pd.DataFrame([
                    {"Issue ID": "ISS-00101", "Team": "alpha", "Employee ID": "MGR-01", "Issue Type": "INSUFFICIENT_PEERS"},
                    {"Issue ID": "ISS-00102", "Team": "alpha", "Employee ID": "STAFF-01", "Issue Type": "INSUFFICIENT_PEERS"},
                ]),
                "team_member_sync": pd.DataFrame(),
            },
        }

        # 1. Viewer RBAC blocked
        with self.assertRaises(PermissionError):
            load_no_relationships_preview("viewer", snap, "alpha", employee_ids=["MGR-01"], include_teammate_peers=True, gc=mock_gc)

        # 2. Preview for MGR-01 discovers Supervisor (DIR-01), Subordinates (STAFF-01, SUB-01, SUB-02, TM-RECIP),
        #    and remaining working teammate Peer (TM-OTHER) while skipping existing Peer (PEER-01), resigned, and NOT_WORKING
        prev_mgr = load_no_relationships_preview(
            role="admin",
            snapshot=snap,
            team_name="alpha",
            employee_ids=["MGR-01"],
            include_teammate_peers=True,
            max_peers_per_employee=5,
            global_users_df=global_users,
            gc=mock_gc,
        )
        mgr_pairs = [(r["relationship_type"], r["evaluator_user_id"]) for r in prev_mgr["rows"]]
        self.assertIn(("Supervisor", "DIR-01"), mgr_pairs)
        self.assertIn(("Subordinate", "SUB-01"), mgr_pairs)
        self.assertIn(("Subordinate", "SUB-02"), mgr_pairs)
        self.assertIn(("Peer", "TM-OTHER"), mgr_pairs)
        # Existing Peer PEER-01, resigned TM-RESIGNED, and snapshot NOT_WORKING TM-NOTWORK must never be suggested
        mgr_eval_ids = {r["evaluator_user_id"] for r in prev_mgr["rows"]}
        self.assertNotIn("PEER-01", mgr_eval_ids)
        self.assertNotIn("TM-RESIGNED", mgr_eval_ids)
        self.assertNotIn("TM-NOTWORK", mgr_eval_ids)

        # 3. Preview for STAFF-01 must NOT re-suggest existing Supervisor MGR-01 or existing Peer PEER-01 as Peer
        prev_staff = load_no_relationships_preview(
            role="admin",
            snapshot=snap,
            team_name="alpha",
            employee_ids=["STAFF-01"],
            include_teammate_peers=True,
            max_peers_per_employee=4,
            global_users_df=global_users,
            gc=mock_gc,
        )
        staff_pairs = [(r["relationship_type"], r["evaluator_user_id"]) for r in prev_staff["rows"]]
        self.assertEqual(prev_staff["supervisor_count"], 0)
        self.assertEqual(
            staff_pairs,
            [
                ("Peer", "TM-RECIP"),  # Reciprocal peer prioritized first
                ("Peer", "SUB-01"),    # Same-supervisor teammate
                ("Peer", "SUB-02"),    # Same-supervisor teammate
                ("Peer", "TM-OTHER"),  # Other working team_member
            ],
        )

        # 4. Stale fingerprint rejected
        with self.assertRaises(ValueError):
            add_no_relationships_rows(
                mock_gc,
                "sid_alpha",
                prev_mgr["rows"],
                "stale_fp",
                default_year="2026",
                default_round="2",
                global_users_df=global_users,
            )

        # 5. Execute resolution appends discovered rows and rescans single team into snapshot
        with patch("src.ui.tab_monitor.rescan_single_team_into_snapshot") as mock_rescan:
            mock_rescan.return_value = {"snapshot": snap, "team_name": "alpha"}
            outcome = execute_no_relationships_resolution(
                role="admin",
                snapshot=snap,
                team_name="alpha",
                rows_to_add=prev_mgr["rows"],
                expected_fingerprint=prev_mgr["fingerprint"],
                global_users_df=global_users,
                gc=mock_gc,
            )
        self.assertEqual(outcome["status"], "added")
        self.assertEqual(outcome["add"]["added_count"], len(prev_mgr["rows"]))
        self.assertEqual(len(appended_payloads), 1)
        self.assertEqual(len(appended_payloads[0]["values"]), len(prev_mgr["rows"]))
        mock_rescan.assert_called_once()

    def test_insufficient_peers_quick_action_ui_panel_and_dual_panel_isolation(self):
        def _run_panel_app(snapshot_arg, no_rel_df, insuff_df):
            import streamlit as st

            from src.ui.tab_monitor import _render_no_relationships_resolution_panel

            if not no_rel_df.empty:
                _render_no_relationships_resolution_panel(
                    role="admin",
                    snapshot=snapshot_arg,
                    no_rel_issues=no_rel_df,
                    selected_sid="sid_alpha",
                    cache_clear_cb=lambda: st.session_state.__setitem__("_cache_cleared", True),
                    mode="no_relationships",
                )
            if not insuff_df.empty:
                _render_no_relationships_resolution_panel(
                    role="admin",
                    snapshot=snapshot_arg,
                    no_rel_issues=insuff_df,
                    selected_sid="sid_alpha",
                    cache_clear_cb=lambda: st.session_state.__setitem__("_cache_cleared", True),
                    mode="insufficient_peers",
                )

        snap = {
            "run_id": "MON_ALPHA",
            "evaluation_year": "2026",
            "evaluation_round": "2",
            "reports": {
                "project_tracker": pd.DataFrame([
                    {"Team Name": "alpha", "Spreadsheet ID": "sid_alpha", "Team Progress Status": "IN_PROGRESS"},
                ]),
                "member_progress": pd.DataFrame(),
                "issue_details": pd.DataFrame([
                    {"Issue ID": "ISS-00100", "Team": "alpha", "Employee ID": "EMP-00", "Issue Type": "NO_RELATIONSHIPS"},
                    {"Issue ID": "ISS-00101", "Team": "alpha", "Employee ID": "MGR-01", "Issue Type": "INSUFFICIENT_PEERS"},
                ]),
                "team_member_sync": pd.DataFrame(),
            },
        }
        no_rel_df = snap["reports"]["issue_details"].iloc[[0]].copy()
        insuff_df = snap["reports"]["issue_details"].iloc[[1]].copy()

        fake_preview = {
            "spreadsheet_id": "sid_alpha",
            "tab_name": "master_evaluations",
            "headers": ["employee_user_id", "evaluator_user_id", "relationship_type"],
            "rows": [
                {
                    "employee_user_id": "MGR-01",
                    "employee_name": "MANAGER ONE",
                    "evaluator_user_id": "DIR-01",
                    "evaluator_name": "DIRECTOR ONE",
                    "relationship_type": "Supervisor",
                    "source": "baseline_users.user_supervisor_id",
                    "year": "2026",
                    "round": "2",
                },
                {
                    "employee_user_id": "MGR-01",
                    "employee_name": "MANAGER ONE",
                    "evaluator_user_id": "SUB-01",
                    "evaluator_name": "DIRECT REPORT 1",
                    "relationship_type": "Subordinate",
                    "source": "Direct report (user_supervisor_id)",
                    "year": "2026",
                    "round": "2",
                },
                {
                    "employee_user_id": "MGR-01",
                    "employee_name": "MANAGER ONE",
                    "evaluator_user_id": "TM-OTHER",
                    "evaluator_name": "OTHER TEAMMATE",
                    "relationship_type": "Peer",
                    "source": "Teammate (team_member)",
                    "year": "2026",
                    "round": "2",
                },
            ],
            "target_employee_count": 1,
            "matched_employee_count": 1,
            "supervisor_count": 1,
            "subordinate_count": 1,
            "peer_count": 1,
            "user_info_by_uid": {},
            "existing_active_tuples": set(),
            "fingerprint": "abcdef1234567890",
        }

        with (
            patch("src.ui.tab_monitor.load_no_relationships_preview", return_value=fake_preview) as mock_prev,
            patch(
                "src.ui.tab_monitor.execute_no_relationships_resolution",
                return_value={"status": "added", "add": {"added_count": 3}},
            ) as mock_exec,
        ):
            at = AppTest.from_function(_run_panel_app, args=(snap, no_rel_df, insuff_df))
            at.run(timeout=15)
            self.assertFalse(at.exception)

            # Both panels coexist without widget-key collisions; INSUFFICIENT_PEERS defaults include_peers=True
            self.assertFalse(at.checkbox(key="no_rel_include_peers_chk").value)
            self.assertTrue(at.checkbox(key="insuff_peers_include_peers_chk").value)

            # Click preview button in INSUFFICIENT_PEERS panel
            at.button(key="insuff_peers_preview_btn").click().run(timeout=15)
            self.assertFalse(at.exception)
            mock_prev.assert_called_once()
            self.assertTrue(mock_prev.call_args.kwargs["include_teammate_peers"])
            self.assertEqual(mock_prev.call_args.kwargs["employee_ids"], ["MGR-01"])

            # Confirm and apply
            confirm_key = "insuff_peers_confirm_chk_abcdef12_1_5_3"
            at.checkbox(key=confirm_key).check().run(timeout=15)
            at.button(key="insuff_peers_apply_btn").click().run(timeout=15)
            self.assertFalse(at.exception)
            mock_exec.assert_called_once()
            self.assertEqual(len(mock_exec.call_args.kwargs["rows_to_add"]), 3)
            self.assertTrue(at.session_state["_select_latest_snapshot"])
            self.assertTrue(at.session_state["_cache_cleared"])
            self.assertIn("Added 3 relationship row(s)", at.session_state["last_insuff_peers_feedback"])

    def test_insufficient_peers_cross_team_fallback_when_team_member_exhausted(self):
        from src.config import EVALUATION_COLUMNS, STANDARDIZED_USER_COLUMNS
        from src.ui.tab_monitor import (
            execute_no_relationships_resolution,
            load_no_relationships_preview,
        )

        # Small team "General Admin": every working member in team_member is already
        # G4B-2315 (self), their Supervisor (SUP-1), their Subordinate (SUB-1), or their 3 existing Peers.
        tm_rows = [
            list(STANDARDIZED_USER_COLUMNS),
            ["G4B-2315", "", "TARGET EMP", "SUP-1", "", "", "Admin Club", "General Admin", "", "working"],
            ["SUP-1", "", "SUP ONE", "", "", "", "Admin Club", "General Admin", "", "working"],
            ["SUB-1", "", "SUB ONE", "G4B-2315", "", "", "Admin Club", "General Admin", "", "working"],
            ["P-1", "", "PEER ONE", "SUP-1", "", "", "Admin Club", "General Admin", "", "working"],
            ["P-2", "", "PEER TWO", "SUP-1", "", "", "Admin Club", "General Admin", "", "working"],
            ["P-3", "", "PEER THREE", "SUP-1", "", "", "Admin Club", "General Admin", "", "working"],
            ["RES-1", "", "RESIGNED", "SUP-1", "", "", "Admin Club", "General Admin", "", "resigned"],
        ]
        me_rows = [
            list(EVALUATION_COLUMNS),
            # Existing active relationships for G4B-2315 (1 Sup + 1 Sub + 3 Peers -> needs >=4 Peers)
            ["G4B-2315", "TARGET EMP", "Admin Club", "General Admin", "SUP-1", "SUP ONE", "Admin Club", "General Admin", "Supervisor", "1", "ACTIVE", "2026"],
            ["G4B-2315", "TARGET EMP", "Admin Club", "General Admin", "SUB-1", "SUB ONE", "Admin Club", "General Admin", "Subordinate", "1", "ACTIVE", "2026"],
            ["G4B-2315", "TARGET EMP", "Admin Club", "General Admin", "P-1", "PEER ONE", "Admin Club", "General Admin", "Peer", "1", "ACTIVE", "2026"],
            ["G4B-2315", "TARGET EMP", "Admin Club", "General Admin", "P-2", "PEER TWO", "Admin Club", "General Admin", "Peer", "1", "ACTIVE", "2026"],
            ["G4B-2315", "TARGET EMP", "Admin Club", "General Admin", "P-3", "PEER THREE", "Admin Club", "General Admin", "Peer", "1", "ACTIVE", "2026"],
            # Cross-team reciprocal peer (not in team_member) already evaluates G4B-2315 as Peer
            ["X-RECIP", "CROSS RECIP", "Finance Club", "Finance", "G4B-2315", "TARGET EMP", "Admin Club", "General Admin", "Peer", "1", "ACTIVE", "2026"],
            # Cross-team active evaluators participating in General Admin's sheet (same club vs other club)
            ["P-1", "PEER ONE", "Admin Club", "General Admin", "X-CLUB-SHEET", "CROSS SAME CLUB", "Admin Club", "HR", "Peer", "1", "ACTIVE", "2026"],
            ["P-1", "PEER ONE", "Admin Club", "General Admin", "X-OTHER-SHEET", "CROSS OTHER CLUB", "Ops Club", "Ops", "Peer", "1", "ACTIVE", "2026"],
            ["P-1", "PEER ONE", "Admin Club", "General Admin", "X-NOTWORK", "CROSS NOT WORKING", "Admin Club", "HR", "Peer", "1", "ACTIVE", "2026"],
        ]
        global_users = pd.DataFrame([
            {"user_id": "X-SUP-GLOBAL", "user_eng_name": "GLOBAL SAME SUP", "club": "Ops Club", "team": "Ops", "user_supervisor_id": "SUP-1", "status": "working"},
            {"user_id": "X-CLUB-GLOBAL", "user_eng_name": "GLOBAL SAME CLUB", "club": "Admin Club", "team": "Legal", "user_supervisor_id": "DIR-9", "status": "working"},
            {"user_id": "X-DIFF-GLOBAL", "user_eng_name": "GLOBAL OTHER", "club": "Sales Club", "team": "Sales", "user_supervisor_id": "DIR-9", "status": "working"},
        ])

        mock_gc = MagicMock()
        appended_payloads: list[dict] = []

        def _fake_request(method, url, **kwargs):
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            if method == "get" and "'team_member'" in url:
                resp.json.return_value = {"values": tm_rows}
            elif method == "get" and "'master_evaluations'" in url:
                resp.json.return_value = {"values": me_rows}
            elif method == "post" and ":append" in url:
                appended_payloads.append(kwargs.get("json", {}))
                resp.json.return_value = {"updates": {"updatedRows": len(kwargs.get("json", {}).get("values", []))}}
            else:
                resp.json.return_value = {}
            return resp

        mock_gc.http_client.request.side_effect = _fake_request

        snap = {
            "run_id": "MON_GA",
            "evaluation_year": "2026",
            "evaluation_round": "2",
            "reports": {
                "project_tracker": pd.DataFrame([
                    {"Team Name": "General Admin", "Spreadsheet ID": "sid_ga", "Team Progress Status": "IN_PROGRESS"},
                ]),
                "member_progress": pd.DataFrame([
                    {"Team": "HR", "Employee ID": "X-NOTWORK", "Employment Status": "NOT_WORKING"},
                    {"Team": "General Admin", "Employee ID": "G4B-2315", "Employment Status": "WORKING"},
                ]),
                "issue_details": pd.DataFrame([
                    {"Issue ID": "ISS-00001", "Team": "General Admin", "Employee ID": "G4B-2315", "Issue Type": "INSUFFICIENT_PEERS"},
                ]),
                "team_member_sync": pd.DataFrame(),
            },
        }

        # 1. Without global_users_df (e.g., Overview opened directly): finds cross-team reciprocal + sheet evaluators
        prev_sheet_only = load_no_relationships_preview(
            role="admin",
            snapshot=snap,
            team_name="General Admin",
            employee_ids=["G4B-2315"],
            include_teammate_peers=True,
            max_peers_per_employee=5,
            global_users_df=None,
            gc=mock_gc,
        )
        self.assertEqual(
            [(r["evaluator_user_id"], r["source"]) for r in prev_sheet_only["rows"]],
            [
                ("X-RECIP", "Cross-team (reciprocal Peer)"),
                ("X-CLUB-SHEET", "Cross-team (same club in sheet)"),
                ("X-OTHER-SHEET", "Cross-team (sheet evaluator)"),
            ],
        )

        # 2. With global_users_df: also appends same-supervisor & same-club cross-team colleagues (excludes unrelated club)
        prev_with_global = load_no_relationships_preview(
            role="admin",
            snapshot=snap,
            team_name="General Admin",
            employee_ids=["G4B-2315"],
            include_teammate_peers=True,
            max_peers_per_employee=5,
            global_users_df=global_users,
            gc=mock_gc,
        )
        self.assertEqual(
            [(r["evaluator_user_id"], r["source"]) for r in prev_with_global["rows"]],
            [
                ("X-RECIP", "Cross-team (reciprocal Peer)"),
                ("X-CLUB-SHEET", "Cross-team (same club in sheet)"),
                ("X-OTHER-SHEET", "Cross-team (sheet evaluator)"),
                ("X-SUP-GLOBAL", "Cross-team (same supervisor)"),
                ("X-CLUB-GLOBAL", "Cross-team (same club)"),
            ],
        )

        # 3. Execute appends selected cross-team peer row and rescans team
        with patch("src.ui.tab_monitor.rescan_single_team_into_snapshot") as mock_rescan:
            mock_rescan.return_value = {"snapshot": snap, "team_name": "General Admin"}
            outcome = execute_no_relationships_resolution(
                role="admin",
                snapshot=snap,
                team_name="General Admin",
                rows_to_add=[prev_with_global["rows"][0]],
                expected_fingerprint=prev_with_global["fingerprint"],
                global_users_df=global_users,
                gc=mock_gc,
            )
        self.assertEqual(outcome["status"], "added")
        self.assertEqual(outcome["add"]["added_count"], 1)
        self.assertEqual(len(appended_payloads), 1)
        mock_rescan.assert_called_once()

    def test_missing_supervisor_analytical_and_cross_team_lookup(self):
        from src.config import EVALUATION_COLUMNS, STANDARDIZED_USER_COLUMNS
        from src.ui.tab_monitor import (
            execute_missing_supervisor_resolution,
            load_missing_supervisor_preview,
        )

        # Employees in team "Accounting & Finance" all missing Supervisor rows in master_evaluations
        # and with blank user_supervisor_id in local team_member:
        # - G4A-308: resolved via Snapshot global_direct_reports (DIR-FIN -> G4A-308)
        # - G4A-309: resolved via baseline_users.user_supervisor_id (DIR-OPS)
        # - G4A-310: resolved via Collected evaluations cross-team reverse Subordinate (DIR-CFO)
        # - G4B-401: resolved via Peer consensus (2/2 peers report to G4A-308)
        # - G4B-402: non-manager with no peers -> resolved via Team majority supervisor (G4A-308)
        # - G4A-999: manager with direct report (G4B-999) and tied peers -> must NOT infer subordinate or guess tie
        tm_rows = [
            list(STANDARDIZED_USER_COLUMNS),
            ["G4A-308", "", "TANG CHANTHA", "", "", "", "Finance", "Accounting & Finance", "", "working"],
            ["G4A-309", "", "MGR TWO", "", "", "", "Finance", "Accounting & Finance", "", "working"],
            ["G4A-310", "", "MGR THREE", "", "", "", "Finance", "Accounting & Finance", "", "working"],
            ["G4B-401", "", "STAFF PEER CONSENSUS", "", "", "", "Finance", "Accounting & Finance", "", "working"],
            ["G4B-402", "", "STAFF TEAM MAJORITY", "", "", "", "Finance", "Accounting & Finance", "", "working"],
            ["G4A-999", "", "AMBIGUOUS MGR", "", "", "", "Finance", "Accounting & Finance", "", "working"],
            ["G4B-999", "", "SUB OF 999", "G4A-999", "", "", "Finance", "Accounting & Finance", "", "working"],
            ["P-A", "", "PEER A", "G4A-308", "", "", "Finance", "Accounting & Finance", "", "working"],
            ["P-B", "", "PEER B", "G4A-308", "", "", "Finance", "Accounting & Finance", "", "working"],
            ["P-C", "", "PEER C", "G4A-308", "", "", "Finance", "Accounting & Finance", "", "working"],
            ["P-D", "", "PEER D", "G4A-309", "", "", "Finance", "Accounting & Finance", "", "working"],
        ]
        me_rows = [
            list(EVALUATION_COLUMNS),
            # P-A and P-B are Peers of G4B-401 (both report to G4A-308 -> 2/2 peer consensus)
            ["G4B-401", "STAFF PEER CONSENSUS", "Finance", "Accounting & Finance", "P-A", "PEER A", "Finance", "Accounting & Finance", "Peer", "1", "ACTIVE", "2026"],
            ["G4B-401", "STAFF PEER CONSENSUS", "Finance", "Accounting & Finance", "P-B", "PEER B", "Finance", "Accounting & Finance", "Peer", "1", "ACTIVE", "2026"],
            # G4A-999 has 1 peer reporting to G4A-308 and 1 peer reporting to G4A-309 (1-1 tie -> must not guess)
            ["G4A-999", "AMBIGUOUS MGR", "Finance", "Accounting & Finance", "P-C", "PEER C", "Finance", "Accounting & Finance", "Peer", "1", "ACTIVE", "2026"],
            ["G4A-999", "AMBIGUOUS MGR", "Finance", "Accounting & Finance", "P-D", "PEER D", "Finance", "Accounting & Finance", "Peer", "1", "ACTIVE", "2026"],
        ]
        global_users = pd.DataFrame([
            {"user_id": "DIR-FIN", "user_eng_name": "FINANCE DIRECTOR", "club": "Exec", "team": "CEO", "user_supervisor_id": "", "status": "working"},
            {"user_id": "DIR-OPS", "user_eng_name": "OPS DIRECTOR", "club": "Exec", "team": "CEO", "user_supervisor_id": "", "status": "working"},
            {"user_id": "G4A-309", "user_eng_name": "MGR TWO", "club": "Finance", "team": "Accounting & Finance", "user_supervisor_id": "DIR-OPS", "status": "working"},
        ])
        collected_evals = pd.DataFrame([
            {
                "employee_user_id": "DIR-CFO",
                "employee_name": "CHIEF FINANCIAL OFFICER",
                "employee_club": "Exec",
                "employee_team": "CEO",
                "evaluator_user_id": "G4A-310",
                "evaluator_name": "MGR THREE",
                "evaluator_club": "Finance",
                "evaluator_team": "Accounting & Finance",
                "relationship_type": "Subordinate",
                "status": "ACTIVE",
            },
        ])

        mock_gc = MagicMock()
        appended_payloads: list[dict] = []

        def _fake_request(method, url, **kwargs):
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            if method == "get" and "'team_member'" in url:
                resp.json.return_value = {"values": tm_rows}
            elif method == "get" and "'master_evaluations'" in url:
                resp.json.return_value = {"values": me_rows}
            elif method == "post" and ":append" in url:
                appended_payloads.append(kwargs.get("json", {}))
                resp.json.return_value = {"updates": {"updatedRows": len(kwargs.get("json", {}).get("values", []))}}
            else:
                resp.json.return_value = {}
            return resp

        mock_gc.http_client.request.side_effect = _fake_request

        snap = {
            "run_id": "MON_FIN",
            "evaluation_year": "2026",
            "evaluation_round": "2",
            "global_direct_reports": {"DIR-FIN": ["G4A-308"]},
            "reports": {
                "project_tracker": pd.DataFrame([
                    {"Team Name": "Accounting & Finance", "Spreadsheet ID": "sid_fin", "Team Progress Status": "IN_PROGRESS"},
                ]),
                "member_progress": pd.DataFrame(),
                "issue_details": pd.DataFrame([
                    {"Issue ID": "ISS-00007", "Team": "Accounting & Finance", "Employee ID": "G4A-308", "Issue Type": "MISSING_SUPERVISOR"},
                ]),
                "team_member_sync": pd.DataFrame(),
            },
        }

        target_ids = ["G4A-308", "G4A-309", "G4A-310", "G4B-401", "G4B-402", "G4A-999"]
        prev = load_missing_supervisor_preview(
            role="admin",
            snapshot=snap,
            team_name="Accounting & Finance",
            employee_ids=target_ids,
            global_users_df=global_users,
            collected_evals_df=collected_evals,
            gc=mock_gc,
        )
        by_emp = {r["employee_user_id"]: r for r in prev["rows"]}

        # 1. global_direct_reports (High) + employee_name populated from user_eng_name
        self.assertEqual(by_emp["G4A-308"]["employee_name"], "TANG CHANTHA")
        self.assertEqual(by_emp["G4A-308"]["supervisor_user_id"], "DIR-FIN")
        self.assertEqual(by_emp["G4A-308"]["supervisor_name"], "FINANCE DIRECTOR")
        self.assertEqual(by_emp["G4A-308"]["confidence"], "High")
        self.assertIn("global_direct_reports", by_emp["G4A-308"]["source"])

        # 2. baseline_users.user_supervisor_id (High)
        self.assertEqual(by_emp["G4A-309"]["supervisor_user_id"], "DIR-OPS")
        self.assertEqual(by_emp["G4A-309"]["confidence"], "High")
        self.assertEqual(by_emp["G4A-309"]["source"], "baseline_users.user_supervisor_id")

        # 3. Collected evaluations cross-team reverse Subordinate (High)
        self.assertEqual(by_emp["G4A-310"]["supervisor_user_id"], "DIR-CFO")
        self.assertEqual(by_emp["G4A-310"]["supervisor_name"], "CHIEF FINANCIAL OFFICER")
        self.assertEqual(by_emp["G4A-310"]["confidence"], "High")
        self.assertIn("reverse Subordinate", by_emp["G4A-310"]["source"])

        # 4. Analytical Peer consensus (Medium)
        self.assertEqual(by_emp["G4B-401"]["supervisor_user_id"], "G4A-308")
        self.assertEqual(by_emp["G4B-401"]["confidence"], "Medium")
        self.assertIn("Peer consensus: 2/2", by_emp["G4B-401"]["source"])

        # 5. Analytical Team majority supervisor for non-manager staff (Medium)
        self.assertEqual(by_emp["G4B-402"]["supervisor_user_id"], "G4A-308")
        self.assertEqual(by_emp["G4B-402"]["confidence"], "Medium")
        self.assertIn("Team majority supervisor", by_emp["G4B-402"]["source"])

        # 6. Ambiguous manager with tie + direct report fails closed to Not found
        self.assertEqual(by_emp["G4A-999"]["supervisor_user_id"], "")
        self.assertEqual(by_emp["G4A-999"]["confidence"], "None")
        self.assertEqual(by_emp["G4A-999"]["source"], "Not found (enter manually)")

        # 7. Execute resolution appends resolved cross-team supervisor row with populated metadata
        rows_to_add = [
            {
                "employee_user_id": "G4A-308",
                "supervisor_user_id": "DIR-FIN",
                "year": "2026",
                "round": "2",
            }
        ]
        with patch("src.ui.tab_monitor.rescan_single_team_into_snapshot") as mock_rescan:
            mock_rescan.return_value = {"snapshot": snap, "team_name": "Accounting & Finance"}
            outcome = execute_missing_supervisor_resolution(
                role="admin",
                snapshot=snap,
                team_name="Accounting & Finance",
                rows_to_add=rows_to_add,
                expected_fingerprint=prev["fingerprint"],
                employee_ids=target_ids,
                global_users_df=global_users,
                collected_evals_df=collected_evals,
                gc=mock_gc,
            )
        self.assertEqual(outcome["status"], "added")
        self.assertEqual(outcome["add"]["added_count"], 1)
        self.assertEqual(len(appended_payloads), 1)
        appended_row = appended_payloads[0]["values"][0]
        self.assertIn("TANG CHANTHA", appended_row)
        self.assertIn("FINANCE DIRECTOR", appended_row)
        mock_rescan.assert_called_once()

    def test_delete_empty_team_renames_to_archived_when_drive_trash_returns_403(self):
        import gspread

        from src.config import EVALUATION_COLUMNS, STANDARDIZED_USER_COLUMNS
        from src.sheets_client import inspect_team_sheet_header_and_records, trash_empty_team_spreadsheet

        ws_tm = MagicMock()
        ws_tm.title = "team_member"
        ws_tm.col_count = 10
        ws_tm.row_count = 60
        ws_tm.get_all_values.return_value = [list(STANDARDIZED_USER_COLUMNS)]

        ws_me_empty = MagicMock()
        ws_me_empty.title = "master_evaluations"
        ws_me_empty.col_count = 12
        ws_me_empty.row_count = 60
        ws_me_empty.get_all_values.return_value = [list(EVALUATION_COLUMNS)]

        mock_sh = MagicMock()
        mock_sh.title = "KFP_Team_Evaluations2_EmptyTeam"
        mock_sh.worksheets.return_value = [ws_tm, ws_me_empty]
        mock_gc = MagicMock()
        mock_gc.open_by_key.return_value = mock_sh

        err_resp = MagicMock()
        err_resp.status_code = 403
        err_resp.reason = "Forbidden"
        err_resp.text = '{"error": {"code": 403, "message": "Insufficient Permission"}}'
        err_resp.json.return_value = {"error": {"code": 403, "message": "Insufficient Permission"}}

        batch_calls: list[dict] = []

        def _fake_request(method, url, **kwargs):
            if method == "patch" and "drive/v3/files" in url:
                raise gspread.exceptions.APIError(err_resp)
            if method == "post" and ":batchUpdate" in url:
                batch_calls.append(kwargs.get("json", {}))
                resp = MagicMock()
                resp.raise_for_status = MagicMock()
                resp.json.return_value = {}
                return resp
            raise AssertionError(f"Unexpected request: {method} {url}")

        mock_gc.http_client.request.side_effect = _fake_request

        prev = inspect_team_sheet_header_and_records(mock_gc, "sid_empty_archive")
        result = trash_empty_team_spreadsheet(
            mock_gc,
            "sid_empty_archive",
            prev["fingerprint"],
            trash_in_drive=True,
        )
        self.assertFalse(result["trashed_in_drive"])
        self.assertIsNotNone(result["drive_trash_error"])
        self.assertTrue(result["archived_in_drive"])
        self.assertEqual(result["archived_title"], "[ARCHIVED]_KFP_Team_Evaluations2_EmptyTeam")
        self.assertIsNone(result["drive_archive_error"])
        self.assertEqual(len(batch_calls), 1)
        self.assertEqual(
            batch_calls[0]["requests"][0]["updateSpreadsheetProperties"]["properties"]["title"],
            "[ARCHIVED]_KFP_Team_Evaluations2_EmptyTeam",
        )


if __name__ == "__main__":
    unittest.main()
