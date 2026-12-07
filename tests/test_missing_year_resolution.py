"""Offline unit tests for MISSING_EVALUATION_YEAR preview, batch update, and UI resolution."""

import unittest
from unittest.mock import MagicMock, patch

import pandas as pd
from streamlit.testing.v1 import AppTest

from src.collection_monitoring import run_collection_monitoring
from src.config import EVALUATION_COLUMNS
from src.monitoring_dashboard import TeamRescanError, _build_project_tracker_display
from src.sheets_client import (
    fill_missing_evaluation_year_cells,
    find_missing_evaluation_year_rows,
)
from src.ui.tab_monitor import (
    execute_missing_year_resolution,
    load_missing_year_preview,
)


class _FakeEvalSheetsBackend:
    """In-memory Google Sheets mock supporting GET values and POST values:batchUpdate."""

    def __init__(self, values: list[list]) -> None:
        self.values = [list(r) for r in values]
        self.batch_update_calls: list[dict] = []
        self.skip_write_mutation: bool = False
        self.fail_on_batch_update: Exception | None = None

    def request(self, method: str, url: str, **kwargs) -> MagicMock:
        resp = MagicMock()
        resp.raise_for_status.return_value = None

        if method == "get" and "/values/" in url:
            resp.json.return_value = {"values": [list(r) for r in self.values]}
            return resp

        if method == "post" and "/values:batchUpdate" in url:
            if self.fail_on_batch_update is not None:
                raise self.fail_on_batch_update
            payload = kwargs.get("json", {})
            self.batch_update_calls.append(payload)
            if not self.skip_write_mutation:
                for item in payload.get("data", []):
                    cell_ref = item["range"].split("!")[-1]
                    col_letters = "".join(ch for ch in cell_ref if ch.isalpha())
                    row_num = int("".join(ch for ch in cell_ref if ch.isdigit()))
                    col_idx = sum(
                        (ord(c.upper()) - ord("A") + 1) * (26 ** i)
                        for i, c in enumerate(reversed(col_letters))
                    ) - 1
                    while len(self.values[row_num - 1]) <= col_idx:
                        self.values[row_num - 1].append("")
                    self.values[row_num - 1][col_idx] = item["values"][0][0]
            resp.json.return_value = {"totalUpdatedCells": len(payload.get("data", []))}
            return resp

        raise AssertionError(f"Unexpected HTTP call: {method} {url}")


def _gc_from_backend(backend: _FakeEvalSheetsBackend) -> MagicMock:
    gc = MagicMock()
    gc.http_client.request.side_effect = backend.request
    return gc


class TestMissingEvaluationYearService(unittest.TestCase):
    def test_header_detection_shifted_rows_and_missing_header_error(self) -> None:
        backend_shifted = _FakeEvalSheetsBackend([
            ["Fresh Market Evaluations"],
            [],
            ["employee_user_id", "employee_name", "evaluator_user_id", "relationship_type", "status", "year"],
            ["KFP1-013", "Sok", "KFP1-001", "Supervisor", "Done", ""],
        ])
        res = find_missing_evaluation_year_rows(_gc_from_backend(backend_shifted), "sid-1")
        self.assertEqual(res["header_row_number"], 3)
        self.assertEqual(res["year_col_letter"], "F")
        self.assertEqual(res["match_count"], 1)
        self.assertEqual(res["rows"][0]["sheet_row_number"], 4)

        with self.assertRaises(ValueError):
            find_missing_evaluation_year_rows(
                _gc_from_backend(_FakeEvalSheetsBackend([["employee_user_id", "status"]])),
                "sid-1",
            )

    def test_excludes_templates_empty_rows_and_preserves_existing_years(self) -> None:
        backend = _FakeEvalSheetsBackend([
            ["employee_user_id", "employee_name", "evaluator_user_id", "relationship_type", "status", "year"],
            ["", "", "", "", "", ""],  # empty row
            ["employee_user_id", "employee_name", "evaluator_user_id", "relationship_type", "status", "year"],  # repeated header
            ["template", "Template User", "KFP1-001", "Peer", "", ""],  # template row
            ["KFP1-013", "Sok", "KFP1-001", "Supervisor", "Done", "2025"],  # existing non-empty year
            [" kfp1-013 ", "Sok", "KFP1-002", "Peer", "Done", ""],  # missing year
            ["G4A-165", "Chan", "G4A-001", "Supervisor", "Done", "   "],  # missing year (whitespace)
        ])
        gc = _gc_from_backend(backend)

        all_res = find_missing_evaluation_year_rows(gc, "sid-1")
        self.assertEqual(all_res["match_count"], 2)
        self.assertEqual([r["sheet_row_number"] for r in all_res["rows"]], [6, 7])
        self.assertEqual([r["employee_user_id"] for r in all_res["rows"]], ["KFP1-013", "G4A-165"])

        emp_res = find_missing_evaluation_year_rows(gc, "sid-1", employee_id="kfp1-013")
        self.assertEqual(emp_res["employee_id"], "KFP1-013")
        self.assertEqual(emp_res["match_count"], 1)
        self.assertEqual(emp_res["rows"][0]["sheet_row_number"], 6)

    def test_batch_update_payload_preserves_existing_years_and_is_idempotent(self) -> None:
        backend = _FakeEvalSheetsBackend([
            ["employee_user_id", "employee_name", "evaluator_user_id", "relationship_type", "status", "year"],
            ["KFP1-013", "Sok", "KFP1-001", "Supervisor", "Done", "2025"],
            ["KFP1-013", "Sok", "KFP1-002", "Peer", "Done", ""],
            ["G4A-165", "Chan", "G4A-001", "Supervisor", "Done", ""],
        ])
        gc = _gc_from_backend(backend)
        preview = find_missing_evaluation_year_rows(gc, "sid-1")

        upd = fill_missing_evaluation_year_cells(
            gc=gc,
            spreadsheet_id="sid-1",
            target_year="2026",
            row_numbers=[r["sheet_row_number"] for r in preview["rows"]],
            expected_fingerprint=preview["fingerprint"],
        )

        self.assertEqual(upd["status"], "updated")
        self.assertEqual(upd["updated_row_numbers"], [3, 4])
        self.assertEqual(upd["updated_count"], 2)
        # Only year column F rows 3 and 4 were sent
        payload = backend.batch_update_calls[0]
        self.assertEqual(payload["valueInputOption"], "USER_ENTERED")
        self.assertEqual(
            payload["data"],
            [
                {"range": "'master_evaluations'!F3", "values": [["2026"]]},
                {"range": "'master_evaluations'!F4", "values": [["2026"]]},
            ],
        )
        # Existing 2025 row untouched
        self.assertEqual(backend.values[1][5], "2025")

        # Idempotency: re-reading finds 0 missing rows; re-running fails safely without writing
        after = find_missing_evaluation_year_rows(gc, "sid-1")
        self.assertEqual(after["match_count"], 0)
        with self.assertRaises(ValueError):
            fill_missing_evaluation_year_cells(
                gc=gc,
                spreadsheet_id="sid-1",
                target_year="2026",
                row_numbers=[3, 4],
                expected_fingerprint=preview["fingerprint"],
            )
        self.assertEqual(len(backend.batch_update_calls), 1)

    def test_stale_preview_rejection_and_verification_failure(self) -> None:
        backend = _FakeEvalSheetsBackend([
            ["employee_user_id", "employee_name", "evaluator_user_id", "relationship_type", "status", "year"],
            ["KFP1-013", "Sok", "KFP1-002", "Peer", "Done", ""],
        ])
        gc = _gc_from_backend(backend)
        preview = find_missing_evaluation_year_rows(gc, "sid-1")

        # Mutate sheet after preview
        backend.values[1][1] = "Sok Edited"
        with self.assertRaisesRegex(ValueError, "Stale preview"):
            fill_missing_evaluation_year_cells(
                gc=gc,
                spreadsheet_id="sid-1",
                target_year="2026",
                row_numbers=[2],
                expected_fingerprint=preview["fingerprint"],
            )
        self.assertEqual(backend.batch_update_calls, [])

        # Fresh preview, but simulate write not persisting -> verification failure
        preview2 = find_missing_evaluation_year_rows(gc, "sid-1")
        backend.skip_write_mutation = True
        with self.assertRaisesRegex(RuntimeError, "Post-update verification failed"):
            fill_missing_evaluation_year_cells(
                gc=gc,
                spreadsheet_id="sid-1",
                target_year="2026",
                row_numbers=[2],
                expected_fingerprint=preview2["fingerprint"],
            )


def _me_df(rows: list[dict]) -> pd.DataFrame:
    base_rows = [{col: "" for col in EVALUATION_COLUMNS} | r for r in rows]
    return pd.DataFrame(base_rows, columns=EVALUATION_COLUMNS)


def _make_missing_year_snapshot() -> dict:
    df_tm_fresh = pd.DataFrame([
        {"user_id": "KFP1-013", "user_kh_name": "សុខ", "user_eng_name": "Sok", "user_supervisor_id": "KFP1-001", "role": "Member", "club": "Club F", "team": "Fresh Market", "unit": "Unit 1", "status": "Working"},
        {"user_id": "G4A-165", "user_kh_name": "ចាន់", "user_eng_name": "Chan", "user_supervisor_id": "G4A-001", "role": "Member", "club": "Club F", "team": "Fresh Market", "unit": "Unit 1", "status": "Working"},
    ])
    df_me_fresh = _me_df([
        {"employee_user_id": "KFP1-013", "employee_name": "Sok", "employee_club": "Club F", "employee_team": "Fresh Market", "evaluator_user_id": "KFP1-001", "relationship_type": "Supervisor", "year": ""},
        {"employee_user_id": "G4A-165", "employee_name": "Chan", "employee_club": "Club F", "employee_team": "Fresh Market", "evaluator_user_id": "G4A-001", "relationship_type": "Supervisor", "year": ""},
    ])
    df_tm_other = pd.DataFrame([
        {"user_id": "OTR-001", "user_kh_name": "លី", "user_eng_name": "Ly", "user_supervisor_id": "OTR-000", "role": "Member", "club": "Club O", "team": "Other Team", "unit": "Unit 2", "status": "Working"},
    ])
    df_me_other = _me_df([
        {"employee_user_id": "OTR-001", "employee_name": "Ly", "employee_club": "Club O", "employee_team": "Other Team", "evaluator_user_id": "OTR-000", "relationship_type": "Supervisor", "year": ""},
    ])
    mon = run_collection_monitoring(
        teams_data=[
            {
                "team_name": "Fresh Market",
                "spreadsheet_id": "sid-fresh",
                "spreadsheet_url": "https://docs.google.com/spreadsheets/d/sid-fresh",
                "discovery_status": "REGISTERED",
                "access_status": "OK",
                "worksheet_status": "OK",
                "team_member_status": "OK",
                "master_evaluations_status": "OK",
                "df_team_member": df_tm_fresh,
                "df_master_evaluations": df_me_fresh,
                "error_message": "",
            },
            {
                "team_name": "Other Team",
                "spreadsheet_id": "sid-other",
                "spreadsheet_url": "https://docs.google.com/spreadsheets/d/sid-other",
                "discovery_status": "REGISTERED",
                "access_status": "OK",
                "worksheet_status": "OK",
                "team_member_status": "OK",
                "master_evaluations_status": "OK",
                "df_team_member": df_tm_other,
                "df_master_evaluations": df_me_other,
                "error_message": "",
            },
        ],
        working_ids={"KFP1-013", "G4A-165", "OTR-001"},
        spreadsheet_cycles={},
        evaluation_year="2026",
        evaluation_round=2,
        min_peer_count=5,
    )
    return {
        "run_id": mon["run_id"],
        "execution_timestamp": mon["execution_timestamp"],
        "evaluation_year": "2026",
        "evaluation_round": "2",
        "summary": mon["summary"],
        "source": "local",
        "reports": mon["reports"],
        "project_tracker_display": _build_project_tracker_display(mon["reports"]["project_tracker"]),
        "run_history_all": mon["reports"]["run_history"],
    }


class TestMissingEvaluationYearUI(unittest.TestCase):
    def test_authorization_blocks_non_admin(self) -> None:
        snapshot = _make_missing_year_snapshot()
        for bad_role in ("viewer", "", None):
            with self.assertRaises(PermissionError):
                load_missing_year_preview(bad_role, snapshot, "Fresh Market", gc=MagicMock())
            with self.assertRaises(PermissionError):
                execute_missing_year_resolution(
                    bad_role,
                    snapshot,
                    "Fresh Market",
                    "2026",
                    [2],
                    "fp",
                    gc=MagicMock(),
                )

    def test_team_batch_and_employee_filter_and_year_override_with_refresh(self) -> None:
        snapshot = _make_missing_year_snapshot()
        backend = _FakeEvalSheetsBackend([
            list(EVALUATION_COLUMNS),
            ["KFP1-013", "Sok", "Club F", "Fresh Market", "KFP1-001", "", "", "", "Supervisor", "", "", ""],
            ["G4A-165", "Chan", "Club F", "Fresh Market", "G4A-001", "", "", "", "Supervisor", "", "", ""],
        ])
        gc = _gc_from_backend(backend)

        # 1. Employee-level filter preview & update with year override "2027"
        emp_loaded = load_missing_year_preview(
            "admin", snapshot, "Fresh Market", employee_id="KFP1-013", gc=gc
        )
        self.assertEqual(emp_loaded["preview"]["match_count"], 1)

        # 2. Team-level batch preview & update for remaining/all blank-year rows
        team_loaded = load_missing_year_preview("admin", snapshot, "Fresh Market", gc=gc)
        self.assertEqual(team_loaded["preview"]["match_count"], 2)

        df_tm_fresh = pd.DataFrame([
            {"user_id": "KFP1-013", "user_kh_name": "សុខ", "user_eng_name": "Sok", "user_supervisor_id": "KFP1-001", "role": "Member", "club": "Club F", "team": "Fresh Market", "unit": "Unit 1", "status": "Working"},
            {"user_id": "G4A-165", "user_kh_name": "ចាន់", "user_eng_name": "Chan", "user_supervisor_id": "G4A-001", "role": "Member", "club": "Club F", "team": "Fresh Market", "unit": "Unit 1", "status": "Working"},
        ])
        df_me_fresh_updated = _me_df([
            {"employee_user_id": "KFP1-013", "employee_name": "Sok", "employee_club": "Club F", "employee_team": "Fresh Market", "evaluator_user_id": "KFP1-001", "relationship_type": "Supervisor", "year": "2026"},
            {"employee_user_id": "G4A-165", "employee_name": "Chan", "employee_club": "Club F", "employee_team": "Fresh Market", "evaluator_user_id": "G4A-001", "relationship_type": "Supervisor", "year": "2026"},
        ])
        with (
            patch("src.monitoring_dashboard.get_dashboard_setting", return_value=""),
            patch("src.monitoring_dashboard.load_account_employees", return_value={"working_ids": {"KFP1-013", "G4A-165", "OTR-001"}, "source_file": "mock.xlsx"}),
            patch("src.monitoring_dashboard.load_spreadsheet_registry", return_value={"teams": {}}),
            patch("src.monitoring_dashboard.load_spreadsheet_cycles", return_value={}),
            patch("src.monitoring_dashboard.read_spreadsheet_tabs_with_retry", return_value=({"team_member", "master_evaluations"}, {"team_member": df_tm_fresh, "master_evaluations": df_me_fresh_updated})),
            patch("src.monitoring_dashboard.save_monitoring_reports_locally", return_value={}),
        ):
            outcome = execute_missing_year_resolution(
                role="admin",
                snapshot=snapshot,
                team_name="Fresh Market",
                target_year="2026",
                row_numbers=[r["sheet_row_number"] for r in team_loaded["preview"]["rows"]],
                expected_fingerprint=team_loaded["preview"]["fingerprint"],
                gc=gc,
            )

        self.assertEqual(outcome["status"], "updated")
        self.assertEqual(outcome["update"]["updated_count"], 2)
        new_issues = outcome["snapshot"]["reports"]["issue_details"]
        # Fresh Market's MISSING_EVALUATION_YEAR issues are cleared; Other Team's remain untouched
        self.assertFalse(
            ((new_issues["Team"] == "Fresh Market") & (new_issues["Issue Type"] == "MISSING_EVALUATION_YEAR")).any()
        )
        self.assertTrue(
            ((new_issues["Team"] == "Other Team") & (new_issues["Issue Type"] == "MISSING_EVALUATION_YEAR")).any()
        )

    def test_stale_preview_and_refresh_failure_handling(self) -> None:
        snapshot = _make_missing_year_snapshot()
        backend = _FakeEvalSheetsBackend([
            list(EVALUATION_COLUMNS),
            ["KFP1-013", "Sok", "Club F", "Fresh Market", "KFP1-001", "", "", "", "Supervisor", "", "", ""],
        ])
        gc = _gc_from_backend(backend)
        loaded = load_missing_year_preview("admin", snapshot, "Fresh Market", gc=gc)

        backend.values[1][1] = "Sok Modified"
        with patch("src.ui.tab_monitor.rescan_single_team_into_snapshot") as mock_rescan:
            with self.assertRaisesRegex(ValueError, "Stale preview"):
                execute_missing_year_resolution(
                    "admin", snapshot, "Fresh Market", "2027", [2], loaded["preview"]["fingerprint"], gc=gc
                )
            mock_rescan.assert_not_called()

        loaded_fresh = load_missing_year_preview("admin", snapshot, "Fresh Market", gc=gc)
        with patch("src.ui.tab_monitor.rescan_single_team_into_snapshot", side_effect=TeamRescanError("Rescan down")):
            out = execute_missing_year_resolution(
                "admin", snapshot, "Fresh Market", "2027", [2], loaded_fresh["preview"]["fingerprint"], gc=gc
            )
        self.assertEqual(out["status"], "updated_but_refresh_failed")
        self.assertEqual(out["update"]["target_year"], "2027")
        self.assertIn("Rescan down", out["refresh_error"])

    def test_streamlit_ui_visibility_default_year_override_and_confirmation(self) -> None:
        snapshot = _make_missing_year_snapshot()

        def _render_app(snap, role_val):
            from src.ui.tab_monitor import render_monitor_tab

            render_monitor_tab(snap, role=role_val)

        # Viewer must not see the quick action
        at_viewer = AppTest.from_function(_render_app, args=(snapshot, "viewer"))
        at_viewer.run()
        self.assertFalse(any("Fill Missing Evaluation Year" in e.label for e in at_viewer.expander))

        preview_payload = {
            "spreadsheet_id": "sid-fresh",
            "tab_name": "master_evaluations",
            "employee_id": "",
            "header_row_number": 1,
            "headers": list(EVALUATION_COLUMNS),
            "year_col_index": 11,
            "year_col_letter": "L",
            "rows": [
                {"sheet_row_number": 2, "employee_user_id": "KFP1-013", "employee_name": "Sok", "evaluator_user_id": "KFP1-001", "relationship_type": "Supervisor", "status": "", "year": ""},
                {"sheet_row_number": 3, "employee_user_id": "G4A-165", "employee_name": "Chan", "evaluator_user_id": "G4A-001", "relationship_type": "Supervisor", "status": "", "year": ""},
            ],
            "match_count": 2,
            "fingerprint": "fp-year-123",
        }
        with (
            patch("src.ui.tab_monitor.get_authenticated_gspread_client", return_value=MagicMock()),
            patch("src.ui.tab_monitor.find_missing_evaluation_year_rows", return_value=preview_payload),
        ):
            at_admin = AppTest.from_function(_render_app, args=(snapshot, "admin"))
            at_admin.run()
            self.assertTrue(any("Fill Missing Evaluation Year" in e.label for e in at_admin.expander))

            year_input = next(t for t in at_admin.text_input if t.key == "missing_year_target_input")
            self.assertEqual(year_input.value, "2026")
            year_input.set_value("2027")

            load_btn = next(b for b in at_admin.button if b.key == "missing_year_load_btn")
            load_btn.click()
            at_admin.run()

            apply_btn = next(b for b in at_admin.button if b.key == "missing_year_apply_btn")
            self.assertTrue(apply_btn.disabled)
            confirm_cb = next(c for c in at_admin.checkbox if c.key == "missing_year_confirm_update")
            confirm_cb.check()
            at_admin.run()
            apply_btn_enabled = next(b for b in at_admin.button if b.key == "missing_year_apply_btn")
            self.assertFalse(apply_btn_enabled.disabled)


if __name__ == "__main__":
    unittest.main()
