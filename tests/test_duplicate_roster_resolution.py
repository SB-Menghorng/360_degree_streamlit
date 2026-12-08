"""Offline unit tests for DUPLICATE_ROSTER_ID retrieval, preview, and resolution."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import pandas as pd
from streamlit.testing.v1 import AppTest

from src.collection_monitoring import (
    ISSUE_DETAILS_COLUMNS,
    PROJECT_TRACKER_COLUMNS,
    run_collection_monitoring,
)
from src.config import EVALUATION_COLUMNS
from src.monitoring_dashboard import (
    SnapshotPersistenceError,
    TeamRescanError,
    _assign_collision_free_issue_ids,
    _build_project_tracker_display,
    _concat_preserving_schema,
    _filter_out_target_team_rows,
    rescan_single_team_into_snapshot,
)
from src.sheets_client import (
    compute_roster_preview_fingerprint,
    delete_duplicate_team_member_rows,
    find_duplicate_team_member_rows,
)
from src.ui.tab_monitor import (
    execute_duplicate_roster_resolution,
    load_duplicate_roster_preview,
)


def _mock_gc_with_values(values: list[list]) -> MagicMock:
    gc = MagicMock()
    resp = MagicMock()
    resp.json.return_value = {"values": values}
    resp.raise_for_status.return_value = None
    gc.http_client.request.return_value = resp
    return gc


class TestDuplicateRosterPreview(unittest.TestCase):
    def test_finds_identical_and_conflicting_duplicates_with_normalized_id(self) -> None:
        values = [
            ["user_id", "user_kh_name", "user_eng_name", "user_supervisor_id", "role", "club", "team", "unit", "status"],
            ["G4A-240", "សុខ", "Sok A", "G4A-001", "Member", "Club A", "Team Alpha", "Unit 1", "Working"],
            ["", "", "", "", "", "", "", "", ""],  # blank / formula-padded row
            [" g4a-240 ", "សុខ", "Sok A (Updated)", "G4A-001", "Member", "Club A", "Team Alpha", "Unit 1", "Working"],
            ["G4A-241", "ចាន់", "Chan B", "G4A-001", "Member", "Club A", "Team Alpha", "Unit 1", "Working"],
        ]
        gc = _mock_gc_with_values(values)

        res = find_duplicate_team_member_rows(gc, "sheet-123", "g4a-240")

        self.assertEqual(res["employee_id"], "G4A-240")
        self.assertEqual(res["header_row_number"], 1)
        self.assertEqual(res["match_count"], 2)
        self.assertTrue(res["is_duplicate"])
        self.assertEqual([r["sheet_row_number"] for r in res["rows"]], [2, 4])
        self.assertEqual(res["rows"][0]["user_eng_name"], "Sok A")
        self.assertEqual(res["rows"][1]["user_eng_name"], "Sok A (Updated)")
        self.assertTrue(res["fingerprint"])

    def test_detects_shifted_header_row_and_computes_exact_sheet_row_numbers(self) -> None:
        values = [
            ["Team Alpha Roster"],
            [],
            ["user_id", "user_eng_name", "status"],
            ["G4A-240", "Sok A", "Working"],
            ["G4A-240", "Sok A", "Working"],
            ["G4A-240", "Sok A", "Resigned"],
        ]
        gc = _mock_gc_with_values(values)

        res = find_duplicate_team_member_rows(gc, "sheet-123", "G4A-240")

        self.assertEqual(res["header_row_number"], 3)
        self.assertEqual(res["match_count"], 3)
        self.assertEqual([r["sheet_row_number"] for r in res["rows"]], [4, 5, 6])

    def test_fingerprint_changes_when_preview_records_change(self) -> None:
        values_a = [
            ["user_id", "user_eng_name", "status"],
            ["G4A-240", "Sok A", "Working"],
            ["G4A-240", "Sok A", "Working"],
        ]
        values_b = [
            ["user_id", "user_eng_name", "status"],
            ["G4A-240", "Sok A", "Working"],
            ["G4A-240", "Sok A Edited", "Working"],
        ]
        res_a = find_duplicate_team_member_rows(_mock_gc_with_values(values_a), "sheet-123", "G4A-240")
        res_b = find_duplicate_team_member_rows(_mock_gc_with_values(values_b), "sheet-123", "G4A-240")

        self.assertNotEqual(res_a["fingerprint"], res_b["fingerprint"])
        self.assertEqual(
            res_a["fingerprint"],
            compute_roster_preview_fingerprint(res_a["rows"]),
        )

    def test_single_or_missing_record_returns_non_duplicate(self) -> None:
        values = [
            ["user_id", "user_eng_name"],
            ["G4A-240", "Sok A"],
        ]
        gc = _mock_gc_with_values(values)

        single = find_duplicate_team_member_rows(gc, "sheet-123", "G4A-240")
        missing = find_duplicate_team_member_rows(gc, "sheet-123", "G4A-999")

        self.assertEqual(single["match_count"], 1)
        self.assertFalse(single["is_duplicate"])
        self.assertEqual(missing["match_count"], 0)
        self.assertFalse(missing["is_duplicate"])

    def test_raises_when_header_missing_or_sheet_empty(self) -> None:
        with self.assertRaises(ValueError):
            find_duplicate_team_member_rows(_mock_gc_with_values([]), "sheet-123", "G4A-240")

        with self.assertRaises(ValueError):
            find_duplicate_team_member_rows(
                _mock_gc_with_values([["employee_id", "name"], ["G4A-240", "Sok A"]]),
                "sheet-123",
                "G4A-240",
            )


class _FakeSheetsBackend:
    """In-memory Google Sheets mock supporting GET values, GET metadata, and POST batchUpdate."""

    def __init__(self, values: list[list], sheet_id: int = 42, tab_name: str = "team_member") -> None:
        self.values = [list(r) for r in values]
        self.sheet_id = sheet_id
        self.tab_name = tab_name
        self.batch_calls: list[dict] = []
        self.batch_clear_calls: list[dict] = []
        self.fail_on_batch: Exception | None = None
        self.fail_on_batch_clear: Exception | None = None
        self.skip_delete_mutation: bool = False

    def request(self, method: str, url: str, **kwargs) -> MagicMock:
        resp = MagicMock()
        resp.raise_for_status.return_value = None

        if method == "get" and "/values/" in url:
            resp.json.return_value = {"values": [list(r) for r in self.values]}
            return resp

        if method == "get" and "fields=sheets.properties" in url:
            resp.json.return_value = {
                "sheets": [{"properties": {"sheetId": self.sheet_id, "title": self.tab_name}}]
            }
            return resp

        if method == "post" and ":batchUpdate" in url:
            if self.fail_on_batch is not None:
                raise self.fail_on_batch
            payload = kwargs.get("json", {})
            self.batch_calls.append(payload)
            if not self.skip_delete_mutation:
                for req in payload.get("requests", []):
                    rng = req["deleteDimension"]["range"]
                    del self.values[rng["startIndex"] : rng["endIndex"]]
            resp.json.return_value = {"replies": [{}]}
            return resp

        if method == "post" and "/values:batchClear" in url:
            if self.fail_on_batch_clear is not None:
                raise self.fail_on_batch_clear
            payload = kwargs.get("json", {})
            self.batch_clear_calls.append(payload)
            for rng_str in payload.get("ranges", []):
                cell_ref = rng_str.split("!")[-1]
                col_letters = "".join(ch for ch in cell_ref if ch.isalpha())
                row_num = int("".join(ch for ch in cell_ref if ch.isdigit()))
                col_idx = sum((ord(c.upper()) - ord("A") + 1) * (26 ** i) for i, c in enumerate(reversed(col_letters))) - 1
                self.values[row_num - 1][col_idx] = ""
            resp.json.return_value = {"clearedRanges": payload.get("ranges", [])}
            return resp

        raise AssertionError(f"Unexpected HTTP call: {method} {url}")


def _gc_from_backend(backend: _FakeSheetsBackend) -> MagicMock:
    gc = MagicMock()
    gc.http_client.request.side_effect = backend.request
    return gc


class TestDeleteDuplicateTeamMemberRows(unittest.TestCase):
    def test_deletes_conflicting_duplicate_and_preserves_canonical_and_blank_rows(self) -> None:
        backend = _FakeSheetsBackend([
            ["user_id", "user_eng_name", "status"],
            ["G4A-240", "Sok A Old", "Working"],
            ["G4A-240", "Sok A Canonical", "Working"],
            ["", "", ""],  # formula-padded blank row
        ])
        gc = _gc_from_backend(backend)
        preview = find_duplicate_team_member_rows(gc, "sheet-123", "G4A-240")

        res = delete_duplicate_team_member_rows(
            gc=gc,
            spreadsheet_id="sheet-123",
            employee_id="G4A-240",
            keep_row_number=3,
            delete_row_numbers=[2],
            expected_fingerprint=preview["fingerprint"],
        )

        self.assertEqual(res["status"], "deleted")
        self.assertEqual(res["kept_row_number"], 3)
        self.assertEqual(res["deleted_row_numbers"], [2])
        self.assertEqual(res["remaining_count"], 1)
        self.assertEqual(res["remaining_row"]["user_eng_name"], "Sok A Canonical")
        # Blank row at the bottom remained untouched
        self.assertEqual(backend.values[-1], ["", "", ""])

    def test_deletes_multiple_duplicates_in_descending_order(self) -> None:
        backend = _FakeSheetsBackend([
            ["user_id", "user_eng_name"],
            ["G4A-240", "Keep Row 2"],
            ["G4A-240", "Dup Row 3"],
            ["G4A-241", "Other Member"],
            ["G4A-240", "Dup Row 5"],
        ])
        gc = _gc_from_backend(backend)
        preview = find_duplicate_team_member_rows(gc, "sheet-123", "G4A-240")

        res = delete_duplicate_team_member_rows(
            gc=gc,
            spreadsheet_id="sheet-123",
            employee_id="G4A-240",
            keep_row_number=2,
            delete_row_numbers=[3, 5],
            expected_fingerprint=preview["fingerprint"],
        )

        self.assertEqual(res["deleted_row_numbers"], [5, 3])
        batch_reqs = backend.batch_calls[0]["requests"]
        start_indices = [r["deleteDimension"]["range"]["startIndex"] for r in batch_reqs]
        self.assertEqual(start_indices, [4, 2])
        # Other member must remain intact
        self.assertIn(["G4A-241", "Other Member"], backend.values)

    def test_aborts_on_stale_preview_without_deleting(self) -> None:
        backend = _FakeSheetsBackend([
            ["user_id", "user_eng_name"],
            ["G4A-240", "Row A"],
            ["G4A-240", "Row B"],
        ])
        gc = _gc_from_backend(backend)
        preview = find_duplicate_team_member_rows(gc, "sheet-123", "G4A-240")

        # Mutate sheet after preview
        backend.values[2][1] = "Row B Modified"

        with self.assertRaisesRegex(ValueError, "Stale preview"):
            delete_duplicate_team_member_rows(
                gc=gc,
                spreadsheet_id="sheet-123",
                employee_id="G4A-240",
                keep_row_number=2,
                delete_row_numbers=[3],
                expected_fingerprint=preview["fingerprint"],
            )
        self.assertEqual(backend.batch_calls, [])

    def test_aborts_when_keep_row_in_delete_list_or_unaccounted_duplicates(self) -> None:
        backend = _FakeSheetsBackend([
            ["user_id", "user_eng_name"],
            ["G4A-240", "Row 2"],
            ["G4A-240", "Row 3"],
            ["G4A-240", "Row 4"],
        ])
        gc = _gc_from_backend(backend)
        preview = find_duplicate_team_member_rows(gc, "sheet-123", "G4A-240")

        with self.assertRaisesRegex(ValueError, "keep_row_number"):
            delete_duplicate_team_member_rows(
                gc=gc,
                spreadsheet_id="sheet-123",
                employee_id="G4A-240",
                keep_row_number=2,
                delete_row_numbers=[2, 3],
                expected_fingerprint=preview["fingerprint"],
            )

        with self.assertRaisesRegex(ValueError, "account for all other duplicate rows"):
            delete_duplicate_team_member_rows(
                gc=gc,
                spreadsheet_id="sheet-123",
                employee_id="G4A-240",
                keep_row_number=2,
                delete_row_numbers=[3],  # missing row 4
                expected_fingerprint=preview["fingerprint"],
            )
        self.assertEqual(backend.batch_calls, [])

    def test_aborts_when_record_is_not_duplicated(self) -> None:
        backend = _FakeSheetsBackend([
            ["user_id", "user_eng_name"],
            ["G4A-240", "Only Row"],
        ])
        gc = _gc_from_backend(backend)
        preview = find_duplicate_team_member_rows(gc, "sheet-123", "G4A-240")

        with self.assertRaisesRegex(ValueError, "Expected at least 2"):
            delete_duplicate_team_member_rows(
                gc=gc,
                spreadsheet_id="sheet-123",
                employee_id="G4A-240",
                keep_row_number=2,
                delete_row_numbers=[3],
                expected_fingerprint=preview["fingerprint"],
            )
        self.assertEqual(backend.batch_calls, [])

    def test_propagates_deletion_api_failure(self) -> None:
        backend = _FakeSheetsBackend([
            ["user_id", "user_eng_name"],
            ["G4A-240", "Row 2"],
            ["G4A-240", "Row 3"],
        ])
        backend.fail_on_batch = RuntimeError("Sheets batchUpdate failed")
        gc = _gc_from_backend(backend)
        preview = find_duplicate_team_member_rows(gc, "sheet-123", "G4A-240")

        with self.assertRaisesRegex(RuntimeError, "Sheets batchUpdate failed"):
            delete_duplicate_team_member_rows(
                gc=gc,
                spreadsheet_id="sheet-123",
                employee_id="G4A-240",
                keep_row_number=2,
                delete_row_numbers=[3],
                expected_fingerprint=preview["fingerprint"],
            )

    def test_raises_when_post_delete_verification_fails(self) -> None:
        backend = _FakeSheetsBackend([
            ["user_id", "user_eng_name"],
            ["G4A-240", "Row 2"],
            ["G4A-240", "Row 3"],
        ])
        backend.skip_delete_mutation = True  # simulate sheet still having 2 rows after batchUpdate
        gc = _gc_from_backend(backend)
        preview = find_duplicate_team_member_rows(gc, "sheet-123", "G4A-240")

        with self.assertRaisesRegex(RuntimeError, "Post-deletion verification failed"):
            delete_duplicate_team_member_rows(
                gc=gc,
                spreadsheet_id="sheet-123",
                employee_id="G4A-240",
                keep_row_number=2,
                delete_row_numbers=[3],
                expected_fingerprint=preview["fingerprint"],
            )

    def test_falls_back_to_clearing_user_id_when_delete_dimension_hits_protected_formula_columns(self) -> None:
        backend = _FakeSheetsBackend([
            ["user_id", "user_eng_name", "status"],
            ["G4A-240", "Sok A Old", "Working"],
            ["G4A-240", "Sok A Canonical", "Working"],
        ])
        backend.fail_on_batch = RuntimeError(
            "APIError: [400]: Invalid requests[0].deleteDimension: You are trying to edit a protected cell or object."
        )
        gc = _gc_from_backend(backend)
        preview = find_duplicate_team_member_rows(gc, "sheet-123", "G4A-240")

        res = delete_duplicate_team_member_rows(
            gc=gc,
            spreadsheet_id="sheet-123",
            employee_id="G4A-240",
            keep_row_number=3,
            delete_row_numbers=[2],
            expected_fingerprint=preview["fingerprint"],
        )

        self.assertEqual(res["status"], "deleted")
        self.assertEqual(res["method"], "clear_user_id")
        self.assertEqual(res["remaining_count"], 1)
        self.assertEqual(backend.batch_clear_calls[0]["ranges"], ["'team_member'!A2"])
        self.assertEqual(backend.values[1][0], "")
        self.assertEqual(backend.values[2][0], "G4A-240")

    def test_raises_clear_error_when_both_delete_dimension_and_user_id_cell_are_protected(self) -> None:
        backend = _FakeSheetsBackend([
            ["user_id", "user_eng_name"],
            ["G4A-240", "Row 2"],
            ["G4A-240", "Row 3"],
        ])
        prot_err = RuntimeError(
            "APIError: [400]: You are trying to edit a protected cell or object."
        )
        backend.fail_on_batch = prot_err
        backend.fail_on_batch_clear = prot_err
        gc = _gc_from_backend(backend)
        preview = find_duplicate_team_member_rows(gc, "sheet-123", "G4A-240")

        with self.assertRaisesRegex(RuntimeError, "unprotect column A"):
            delete_duplicate_team_member_rows(
                gc=gc,
                spreadsheet_id="sheet-123",
                employee_id="G4A-240",
                keep_row_number=2,
                delete_row_numbers=[3],
                expected_fingerprint=preview["fingerprint"],
            )


def _me_df(rows: list[dict]) -> pd.DataFrame:
    base_rows = [{col: "" for col in EVALUATION_COLUMNS} | r for r in rows]
    return pd.DataFrame(base_rows, columns=EVALUATION_COLUMNS)


def _make_initial_snapshot() -> dict:
    df_tm_alpha_dup = pd.DataFrame([
        {"user_id": "G4A-240", "user_kh_name": "សុខ", "user_eng_name": "Sok A", "user_supervisor_id": "G4A-001", "role": "Member", "club": "Club A", "team": "Team Alpha", "unit": "Unit 1", "status": "Working"},
        {"user_id": "G4A-240", "user_kh_name": "សុខ", "user_eng_name": "Sok A", "user_supervisor_id": "G4A-001", "role": "Member", "club": "Club A", "team": "Team Alpha", "unit": "Unit 1", "status": "Working"},
    ])
    df_me_alpha = _me_df([
        {"employee_user_id": "G4A-240", "employee_name": "Sok A", "employee_club": "Club A", "employee_team": "Team Alpha", "evaluator_user_id": "G4A-001", "relationship_type": "Supervisor", "evaluation_year": "2026", "evaluation_round": "2", "completed": "TRUE"},
        {"employee_user_id": "G4A-240", "employee_name": "Sok A", "employee_club": "Club A", "employee_team": "Team Alpha", "evaluator_user_id": "G4A-101", "relationship_type": "Peer", "evaluation_year": "2026", "evaluation_round": "2", "completed": "TRUE"},
        {"employee_user_id": "G4A-240", "employee_name": "Sok A", "employee_club": "Club A", "employee_team": "Team Alpha", "evaluator_user_id": "G4A-102", "relationship_type": "Peer", "evaluation_year": "2026", "evaluation_round": "2", "completed": "TRUE"},
        {"employee_user_id": "G4A-240", "employee_name": "Sok A", "employee_club": "Club A", "employee_team": "Team Alpha", "evaluator_user_id": "G4A-103", "relationship_type": "Peer", "evaluation_year": "2026", "evaluation_round": "2", "completed": "TRUE"},
        {"employee_user_id": "G4A-240", "employee_name": "Sok A", "employee_club": "Club A", "employee_team": "Team Alpha", "evaluator_user_id": "G4A-104", "relationship_type": "Peer", "evaluation_year": "2026", "evaluation_round": "2", "completed": "TRUE"},
        {"employee_user_id": "G4A-240", "employee_name": "Sok A", "employee_club": "Club A", "employee_team": "Team Alpha", "evaluator_user_id": "G4A-105", "relationship_type": "Peer", "evaluation_year": "2026", "evaluation_round": "2", "completed": "TRUE"},
    ])
    df_tm_beta = pd.DataFrame([
        {"user_id": "G4B-010", "user_kh_name": "ចាន់", "user_eng_name": "Chan B", "user_supervisor_id": "G4B-001", "role": "Member", "club": "Club B", "team": "Team Beta", "unit": "Unit 2", "status": "Working"},
    ])
    df_me_beta = _me_df([
        {"employee_user_id": "G4B-010", "employee_name": "Chan B", "employee_club": "Club B", "employee_team": "Team Beta", "evaluator_user_id": "G4B-001", "relationship_type": "Supervisor", "evaluation_year": "2026", "evaluation_round": "2", "completed": "TRUE"},
    ])
    mon = run_collection_monitoring(
        teams_data=[
            {
                "team_name": "Team Alpha",
                "spreadsheet_id": "sid-alpha",
                "spreadsheet_url": "https://docs.google.com/spreadsheets/d/sid-alpha",
                "discovery_status": "REGISTERED",
                "access_status": "OK",
                "worksheet_status": "OK",
                "team_member_status": "OK",
                "master_evaluations_status": "OK",
                "df_team_member": df_tm_alpha_dup,
                "df_master_evaluations": df_me_alpha,
                "error_message": "",
            },
            {
                "team_name": "Team Beta",
                "spreadsheet_id": "sid-beta",
                "spreadsheet_url": "https://docs.google.com/spreadsheets/d/sid-beta",
                "discovery_status": "REGISTERED",
                "access_status": "OK",
                "worksheet_status": "OK",
                "team_member_status": "OK",
                "master_evaluations_status": "OK",
                "df_team_member": df_tm_beta,
                "df_master_evaluations": df_me_beta,
                "error_message": "",
            },
        ],
        working_ids={"G4A-240", "G4B-010"},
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


class TestRescanSingleTeamIntoSnapshot(unittest.TestCase):
    def test_refreshes_only_target_team_preserves_other_teams_and_recomputes_kpis(self) -> None:
        snapshot = _make_initial_snapshot()
        orig_issue_count = len(snapshot["reports"]["issue_details"])
        orig_beta_issues = snapshot["reports"]["issue_details"][
            snapshot["reports"]["issue_details"]["Team"] == "Team Beta"
        ].copy()

        df_tm_alpha_clean = pd.DataFrame([
            {"user_id": "G4A-240", "user_kh_name": "សុខ", "user_eng_name": "Sok A", "user_supervisor_id": "G4A-001", "role": "Member", "club": "Club A", "team": "Team Alpha", "unit": "Unit 1", "status": "Working"},
        ])
        df_me_alpha = _me_df([
            {"employee_user_id": "G4A-240", "employee_name": "Sok A", "employee_club": "Club A", "employee_team": "Team Alpha", "evaluator_user_id": "G4A-001", "relationship_type": "Supervisor", "evaluation_year": "2026", "evaluation_round": "2", "completed": "TRUE"},
            {"employee_user_id": "G4A-240", "employee_name": "Sok A", "employee_club": "Club A", "employee_team": "Team Alpha", "evaluator_user_id": "G4A-101", "relationship_type": "Peer", "evaluation_year": "2026", "evaluation_round": "2", "completed": "TRUE"},
            {"employee_user_id": "G4A-240", "employee_name": "Sok A", "employee_club": "Club A", "employee_team": "Team Alpha", "evaluator_user_id": "G4A-102", "relationship_type": "Peer", "evaluation_year": "2026", "evaluation_round": "2", "completed": "TRUE"},
            {"employee_user_id": "G4A-240", "employee_name": "Sok A", "employee_club": "Club A", "employee_team": "Team Alpha", "evaluator_user_id": "G4A-103", "relationship_type": "Peer", "evaluation_year": "2026", "evaluation_round": "2", "completed": "TRUE"},
            {"employee_user_id": "G4A-240", "employee_name": "Sok A", "employee_club": "Club A", "employee_team": "Team Alpha", "evaluator_user_id": "G4A-104", "relationship_type": "Peer", "evaluation_year": "2026", "evaluation_round": "2", "completed": "TRUE"},
            {"employee_user_id": "G4A-240", "employee_name": "Sok A", "employee_club": "Club A", "employee_team": "Team Alpha", "evaluator_user_id": "G4A-105", "relationship_type": "Peer", "evaluation_year": "2026", "evaluation_round": "2", "completed": "TRUE"},
        ])

        with tempfile.TemporaryDirectory() as tmp_dir:
            reports_dir = Path(tmp_dir)
            with (
                patch("src.monitoring_dashboard.get_dashboard_setting", return_value=""),
                patch("src.monitoring_dashboard.load_account_employees", return_value={"working_ids": {"G4A-240", "G4B-010"}, "source_file": "mock.xlsx"}),
                patch("src.monitoring_dashboard.load_spreadsheet_registry", return_value={"teams": {"Team Alpha": {"spreadsheet_id": "sid-alpha"}}}),
                patch("src.monitoring_dashboard.load_spreadsheet_cycles", return_value={}),
                patch("src.monitoring_dashboard.read_spreadsheet_tabs_with_retry", return_value=({"team_member", "master_evaluations"}, {"team_member": df_tm_alpha_clean, "master_evaluations": df_me_alpha})) as mock_read,
            ):
                res = rescan_single_team_into_snapshot(
                    snapshot=snapshot,
                    team_name="Team Alpha",
                    spreadsheet_id="sid-alpha",
                    gc=MagicMock(),
                    reports_dir=reports_dir,
                )

            mock_read.assert_called_once()
            updated = res["snapshot"]
            new_issues = updated["reports"]["issue_details"]

            # Alpha's DUPLICATE_ROSTER_ID issue is gone; Beta's issues remain untouched
            self.assertFalse(
                ((new_issues["Team"] == "Team Alpha") & (new_issues["Issue Type"] == "DUPLICATE_ROSTER_ID")).any()
            )
            new_beta_issues = new_issues[new_issues["Team"] == "Team Beta"]
            self.assertEqual(len(new_beta_issues), len(orig_beta_issues))
            self.assertEqual(
                list(new_beta_issues["Issue Type"]),
                list(orig_beta_issues["Issue Type"]),
            )
            # Original snapshot was not mutated
            self.assertEqual(len(snapshot["reports"]["issue_details"]), orig_issue_count)
            # Summary KPIs & project_tracker_display rebuilt consistently
            self.assertEqual(updated["summary"]["Total Issues"], str(len(new_issues)))
            self.assertEqual(len(new_issues), orig_issue_count - 1)
            self.assertEqual(updated["summary"]["Total Discovered Teams"], "2")
            self.assertEqual(
                updated["summary"]["Teams Completed"],
                str((updated["reports"]["project_tracker"]["Team Progress Status"] == "COMPLETED").sum()),
            )
            self.assertIn("Progress (%)", updated["project_tracker_display"].columns)
            self.assertNotIn("Progress Bar", updated["project_tracker_display"].columns)
            self.assertTrue(Path(res["local_paths"]["summary"]).exists())

    def test_scan_failure_preserves_original_snapshot_and_writes_nothing(self) -> None:
        snapshot = _make_initial_snapshot()
        with tempfile.TemporaryDirectory() as tmp_dir:
            reports_dir = Path(tmp_dir)
            with (
                patch("src.monitoring_dashboard.get_dashboard_setting", return_value=""),
                patch("src.monitoring_dashboard.load_account_employees", return_value={"working_ids": {"G4A-240"}, "source_file": "mock.xlsx"}),
                patch("src.monitoring_dashboard.load_spreadsheet_registry", return_value={"teams": {}}),
                patch("src.monitoring_dashboard.load_spreadsheet_cycles", return_value={}),
                patch("src.monitoring_dashboard.read_spreadsheet_tabs_with_retry", side_effect=RuntimeError("Drive timeout")),
            ):
                with self.assertRaisesRegex(TeamRescanError, "Drive timeout"):
                    rescan_single_team_into_snapshot(
                        snapshot=snapshot,
                        team_name="Team Alpha",
                        spreadsheet_id="sid-alpha",
                        gc=MagicMock(),
                        reports_dir=reports_dir,
                    )

            self.assertEqual(list(reports_dir.iterdir()), [])
            self.assertTrue(
                (snapshot["reports"]["issue_details"]["Issue Type"] == "DUPLICATE_ROSTER_ID").any()
            )

    def test_persistence_failure_raises_distinct_error_with_updated_snapshot(self) -> None:
        snapshot = _make_initial_snapshot()
        df_tm_alpha_clean = pd.DataFrame([
            {"user_id": "G4A-240", "user_kh_name": "សុខ", "user_eng_name": "Sok A", "user_supervisor_id": "G4A-001", "role": "Member", "club": "Club A", "team": "Team Alpha", "unit": "Unit 1", "status": "Working"},
        ])
        df_me_alpha = _me_df([
            {"employee_user_id": "G4A-240", "employee_name": "Sok A", "employee_club": "Club A", "employee_team": "Team Alpha", "evaluator_user_id": "G4A-001", "relationship_type": "Supervisor", "evaluation_year": "2026", "evaluation_round": "2", "completed": "TRUE"},
        ])

        with tempfile.TemporaryDirectory() as tmp_dir:
            with (
                patch("src.monitoring_dashboard.get_dashboard_setting", return_value=""),
                patch("src.monitoring_dashboard.load_account_employees", return_value={"working_ids": {"G4A-240"}, "source_file": "mock.xlsx"}),
                patch("src.monitoring_dashboard.load_spreadsheet_registry", return_value={"teams": {}}),
                patch("src.monitoring_dashboard.load_spreadsheet_cycles", return_value={}),
                patch("src.monitoring_dashboard.read_spreadsheet_tabs_with_retry", return_value=({"team_member", "master_evaluations"}, {"team_member": df_tm_alpha_clean, "master_evaluations": df_me_alpha})),
                patch("src.monitoring_dashboard.save_monitoring_reports_locally", side_effect=OSError("Disk full")),
            ):
                with self.assertRaises(SnapshotPersistenceError) as ctx:
                    rescan_single_team_into_snapshot(
                        snapshot=snapshot,
                        team_name="Team Alpha",
                        spreadsheet_id="sid-alpha",
                        gc=MagicMock(),
                        reports_dir=Path(tmp_dir),
                    )
                self.assertIn("Disk full", str(ctx.exception))
                self.assertIsInstance(ctx.exception.updated_snapshot, dict)
                self.assertFalse(
                    ((ctx.exception.updated_snapshot["reports"]["issue_details"]["Team"] == "Team Alpha")
                     & (ctx.exception.updated_snapshot["reports"]["issue_details"]["Issue Type"] == "DUPLICATE_ROSTER_ID")).any()
                )

    def test_empty_concat_preserves_exact_schema(self) -> None:
        empty_a = pd.DataFrame(columns=ISSUE_DETAILS_COLUMNS)
        empty_b = pd.DataFrame(columns=ISSUE_DETAILS_COLUMNS)
        out_all_empty = _concat_preserving_schema([empty_a, empty_b], ISSUE_DETAILS_COLUMNS)
        self.assertTrue(out_all_empty.empty)
        self.assertEqual(list(out_all_empty.columns), ISSUE_DETAILS_COLUMNS)

        non_empty = pd.DataFrame([{"Team": "Team Alpha", "Issue Type": "OTHER"}])
        out_mixed = _concat_preserving_schema([empty_a, non_empty], ISSUE_DETAILS_COLUMNS)
        self.assertEqual(len(out_mixed), 1)
        self.assertEqual(list(out_mixed.columns), ISSUE_DETAILS_COLUMNS)
        self.assertEqual(out_mixed.iloc[0]["Team"], "Team Alpha")

    def test_preserves_unrelated_issue_ids_and_generates_five_digit_collision_free_ids(self) -> None:
        kept = pd.DataFrame([
            {"Issue ID": "ISS-00004", "Team": "Team Beta"},
            {"Issue ID": "ISS-00010", "Team": "Team Beta"},
        ])
        new = pd.DataFrame([
            {"Issue ID": "ISS-00001", "Team": "Team Alpha"},
            {"Issue ID": "ISS-00002", "Team": "Team Alpha"},
        ])
        updated_new = _assign_collision_free_issue_ids(kept, new)
        self.assertEqual(list(updated_new["Issue ID"]), ["ISS-00011", "ISS-00012"])
        self.assertEqual(list(kept["Issue ID"]), ["ISS-00004", "ISS-00010"])

    def test_two_spreadsheets_sharing_team_name_cannot_drop_unrelated_records(self) -> None:
        # 1. Direct Spreadsheet ID isolation on tracker/sync tables
        tracker_dup_names = pd.DataFrame([
            {"Team Name": "Shared Team", "Spreadsheet ID": "sid-1"},
            {"Team Name": "Shared Team", "Spreadsheet ID": "sid-2"},
        ])
        kept = _filter_out_target_team_rows(
            tracker_dup_names,
            target_sid="sid-1",
            target_team="Shared Team",
            team_col="Team Name",
        )
        self.assertEqual(list(kept["Spreadsheet ID"]), ["sid-2"])

        # 2. Ambiguous fallback without Spreadsheet ID aborts safely
        with self.assertRaisesRegex(TeamRescanError, "Ambiguous team"):
            _filter_out_target_team_rows(
                tracker_dup_names,
                target_sid="",
                target_team="Shared Team",
                team_col="Team Name",
            )

        # 3. Full rescan aborts when Project_Tracker has duplicate Team Name so Team-only tables stay intact
        snapshot = _make_initial_snapshot()
        extra_row = snapshot["reports"]["project_tracker"].iloc[[0]].copy()
        extra_row["Spreadsheet ID"] = "sid-alpha-duplicate"
        snapshot["reports"]["project_tracker"] = pd.concat(
            [snapshot["reports"]["project_tracker"], extra_row], ignore_index=True
        )
        orig_member_len = len(snapshot["reports"]["member_progress"])
        orig_issue_len = len(snapshot["reports"]["issue_details"])

        with self.assertRaisesRegex(TeamRescanError, "Ambiguous team name"):
            rescan_single_team_into_snapshot(
                snapshot=snapshot,
                team_name="Team Alpha",
                spreadsheet_id="sid-alpha",
                gc=MagicMock(),
                reports_dir=None,
            )

        self.assertEqual(len(snapshot["reports"]["member_progress"]), orig_member_len)
        self.assertEqual(len(snapshot["reports"]["issue_details"]), orig_issue_len)
        self.assertEqual(
            set(snapshot["reports"]["project_tracker"]["Spreadsheet ID"]),
            {"sid-alpha", "sid-beta", "sid-alpha-duplicate"},
        )


class TestDuplicateRosterResolutionUI(unittest.TestCase):
    def test_authorization_blocks_non_admin_preview_and_execution(self) -> None:
        snapshot = _make_initial_snapshot()
        for bad_role in ("viewer", "", None):
            with self.assertRaises(PermissionError):
                load_duplicate_roster_preview(
                    role=bad_role,
                    snapshot=snapshot,
                    team_name="Team Alpha",
                    employee_id="G4A-240",
                    gc=MagicMock(),
                )
            with self.assertRaises(PermissionError):
                execute_duplicate_roster_resolution(
                    role=bad_role,
                    snapshot=snapshot,
                    team_name="Team Alpha",
                    employee_id="G4A-240",
                    keep_row_number=2,
                    delete_row_numbers=[3],
                    expected_fingerprint="fp",
                    gc=MagicMock(),
                )

    def test_admin_preview_and_successful_resolution(self) -> None:
        snapshot = _make_initial_snapshot()
        backend = _FakeSheetsBackend([
            ["user_id", "user_eng_name", "status"],
            ["G4A-240", "Sok A Old", "Working"],
            ["G4A-240", "Sok A Canonical", "Working"],
        ])
        gc = _gc_from_backend(backend)

        loaded = load_duplicate_roster_preview(
            role="admin",
            snapshot=snapshot,
            team_name="Team Alpha",
            employee_id="G4A-240",
            gc=gc,
        )
        self.assertEqual(loaded["spreadsheet_id"], "sid-alpha")
        self.assertEqual(loaded["preview"]["match_count"], 2)

        df_tm_clean = pd.DataFrame([
            {"user_id": "G4A-240", "user_kh_name": "សុខ", "user_eng_name": "Sok A Canonical", "user_supervisor_id": "G4A-001", "role": "Member", "club": "Club A", "team": "Team Alpha", "unit": "Unit 1", "status": "Working"},
        ])
        df_me_alpha = _me_df([
            {"employee_user_id": "G4A-240", "employee_name": "Sok A Canonical", "employee_club": "Club A", "employee_team": "Team Alpha", "evaluator_user_id": "G4A-001", "relationship_type": "Supervisor", "evaluation_year": "2026", "evaluation_round": "2", "completed": "TRUE"},
        ])
        with (
            patch("src.monitoring_dashboard.get_dashboard_setting", return_value=""),
            patch("src.monitoring_dashboard.load_account_employees", return_value={"working_ids": {"G4A-240", "G4B-010"}, "source_file": "mock.xlsx"}),
            patch("src.monitoring_dashboard.load_spreadsheet_registry", return_value={"teams": {}}),
            patch("src.monitoring_dashboard.load_spreadsheet_cycles", return_value={}),
            patch("src.monitoring_dashboard.read_spreadsheet_tabs_with_retry", return_value=({"team_member", "master_evaluations"}, {"team_member": df_tm_clean, "master_evaluations": df_me_alpha})),
            patch("src.monitoring_dashboard.save_monitoring_reports_locally", return_value={}),
        ):
            outcome = execute_duplicate_roster_resolution(
                role="admin",
                snapshot=snapshot,
                team_name="Team Alpha",
                employee_id="G4A-240",
                keep_row_number=3,
                delete_row_numbers=[2],
                expected_fingerprint=loaded["preview"]["fingerprint"],
                gc=gc,
            )

        self.assertEqual(outcome["status"], "resolved")
        self.assertEqual(outcome["deletion"]["deleted_row_numbers"], [2])
        new_issues = outcome["snapshot"]["reports"]["issue_details"]
        self.assertFalse(
            ((new_issues["Team"] == "Team Alpha") & (new_issues["Issue Type"] == "DUPLICATE_ROSTER_ID")).any()
        )

    def test_distinguishes_stale_preview_deletion_failure_and_refresh_failures(self) -> None:
        snapshot = _make_initial_snapshot()
        backend = _FakeSheetsBackend([
            ["user_id", "user_eng_name"],
            ["G4A-240", "Row 2"],
            ["G4A-240", "Row 3"],
        ])
        gc = _gc_from_backend(backend)
        loaded = load_duplicate_roster_preview("admin", snapshot, "Team Alpha", "G4A-240", gc=gc)

        # 1. Stale preview aborts before refresh
        backend.values[2][1] = "Changed"
        with patch("src.ui.tab_monitor.rescan_single_team_into_snapshot") as mock_rescan:
            with self.assertRaisesRegex(ValueError, "Stale preview"):
                execute_duplicate_roster_resolution(
                    role="admin",
                    snapshot=snapshot,
                    team_name="Team Alpha",
                    employee_id="G4A-240",
                    keep_row_number=2,
                    delete_row_numbers=[3],
                    expected_fingerprint=loaded["preview"]["fingerprint"],
                    gc=gc,
                )
            mock_rescan.assert_not_called()

        # 2. Refresh failure after successful deletion returns deleted_but_refresh_failed
        loaded_fresh = load_duplicate_roster_preview("admin", snapshot, "Team Alpha", "G4A-240", gc=gc)
        with patch("src.ui.tab_monitor.rescan_single_team_into_snapshot", side_effect=TeamRescanError("Scan down")):
            out_refresh_fail = execute_duplicate_roster_resolution(
                role="admin",
                snapshot=snapshot,
                team_name="Team Alpha",
                employee_id="G4A-240",
                keep_row_number=2,
                delete_row_numbers=[3],
                expected_fingerprint=loaded_fresh["preview"]["fingerprint"],
                gc=gc,
            )
        self.assertEqual(out_refresh_fail["status"], "deleted_but_refresh_failed")
        self.assertEqual(out_refresh_fail["deletion"]["deleted_row_numbers"], [3])
        self.assertIn("Scan down", out_refresh_fail["refresh_error"])

        # 3. Persistence failure after successful deletion + scan returns deleted_but_persistence_failed
        backend2 = _FakeSheetsBackend([
            ["user_id", "user_eng_name"],
            ["G4A-240", "Row 2"],
            ["G4A-240", "Row 3"],
        ])
        gc2 = _gc_from_backend(backend2)
        loaded2 = load_duplicate_roster_preview("admin", snapshot, "Team Alpha", "G4A-240", gc=gc2)
        with patch(
            "src.ui.tab_monitor.rescan_single_team_into_snapshot",
            side_effect=SnapshotPersistenceError("Disk full", updated_snapshot=snapshot, original_error=OSError("Disk full")),
        ):
            out_persist_fail = execute_duplicate_roster_resolution(
                role="admin",
                snapshot=snapshot,
                team_name="Team Alpha",
                employee_id="G4A-240",
                keep_row_number=2,
                delete_row_numbers=[3],
                expected_fingerprint=loaded2["preview"]["fingerprint"],
                gc=gc2,
            )
        self.assertEqual(out_persist_fail["status"], "deleted_but_persistence_failed")
        self.assertIsNotNone(out_persist_fail["snapshot"])

    def test_streamlit_ui_visibility_and_stale_preview_invalidation(self) -> None:
        snapshot = _make_initial_snapshot()

        def _render_app(snap, role_val):
            from src.ui.tab_monitor import render_monitor_tab

            render_monitor_tab(snap, role=role_val)

        # Viewer must NOT see the quick action expander
        at_viewer = AppTest.from_function(_render_app, args=(snapshot, "viewer"))
        at_viewer.run(timeout=15)
        self.assertFalse(any("Resolve Duplicate Roster ID" in e.label for e in at_viewer.expander))

        # Admin sees the quick action expander and can load preview; changing target invalidates stale preview
        preview_payload = {
            "spreadsheet_id": "sid-alpha",
            "tab_name": "team_member",
            "employee_id": "G4A-240",
            "header_row_number": 1,
            "headers": ["user_id", "user_eng_name", "status"],
            "rows": [
                {"sheet_row_number": 2, "user_id": "G4A-240", "user_kh_name": "", "user_eng_name": "Sok A", "user_supervisor_id": "", "role": "", "club": "", "team": "Team Alpha", "unit": "", "status": "Working"},
                {"sheet_row_number": 3, "user_id": "G4A-240", "user_kh_name": "", "user_eng_name": "Sok A Dup", "user_supervisor_id": "", "role": "", "club": "", "team": "Team Alpha", "unit": "", "status": "Working"},
            ],
            "match_count": 2,
            "is_duplicate": True,
            "fingerprint": "fp-123",
        }
        with (
            patch("src.ui.tab_monitor.get_authenticated_gspread_client", return_value=MagicMock()),
            patch("src.ui.tab_monitor.find_duplicate_team_member_rows", return_value=preview_payload),
        ):
            at_admin = AppTest.from_function(_render_app, args=(snapshot, "admin"))
            at_admin.run(timeout=15)
            self.assertTrue(any("Resolve Duplicate Roster ID" in e.label for e in at_admin.expander))

            load_btn = next(b for b in at_admin.button if b.key == "dup_roster_load_btn")
            load_btn.click()
            at_admin.run(timeout=15)
            self.assertIsNotNone(at_admin.session_state["dup_roster_preview_state"])
            self.assertTrue(any(r.key == "dup_roster_keep_row_radio" for r in at_admin.radio))

            # Simulate stale preview state from another team/run -> must be cleared automatically on rerun
            at_admin.session_state["dup_roster_preview_state"] = {
                "target_key": ("Other Team", "G4A-999", "", snapshot["run_id"]),
                "spreadsheet_id": "sid-other",
                "preview": preview_payload,
            }
            at_admin.run(timeout=15)
            self.assertNotIn("dup_roster_preview_state", at_admin.session_state)


if __name__ == "__main__":
    unittest.main()
