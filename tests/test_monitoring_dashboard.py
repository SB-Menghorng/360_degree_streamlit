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

                # 3. Viewer password unlocks metrics & read-only tabs without admin scan/publish buttons
                at.text_input(key="login_password").set_value("view-pass")
                at.button[0].click().run()
                self.assertEqual(len(at.metric), 6)
                sidebar_btn_labels = [b.label for b in at.sidebar.button]
                self.assertNotIn("Run Live Google Drive Scan", sidebar_btn_labels)
                self.assertNotIn("Publish to Google Sheets", sidebar_btn_labels)

                # 4. Admin password unlocks live scan & publish buttons
                at_admin = AppTest.from_file(app_path, default_timeout=10)
                at_admin.run()
                at_admin.text_input(key="login_password").set_value("admin-pass")
                at_admin.button[0].click().run()
                self.assertEqual(len(at_admin.metric), 6)
                admin_btn_labels = [b.label for b in at_admin.sidebar.button]
                self.assertIn("Run Live Google Drive Scan", admin_btn_labels)
                self.assertIn("Publish to Google Sheets", admin_btn_labels)


if __name__ == "__main__":
    unittest.main()
