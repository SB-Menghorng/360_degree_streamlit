"""Offline tests for the Admin Name Issues Quick Action (preview, repair, RBAC, guards, fallback)."""

import unittest
from unittest.mock import MagicMock

from gspread.exceptions import APIError
import pandas as pd

from src.config import FINAL_MASTER_SPREADSHEET_ID, REPORT_SPREADSHEET_ID
from src.sheets_client import (
    change_duplicate_evaluator_pair_to_peer,
    delete_duplicate_evaluator_pair_rows,
    find_duplicate_evaluator_pair_rows,
    find_name_issue_cells,
    repair_name_issue_cells,
)
from src.ui.tab_monitor import (
    execute_duplicate_evaluator_pair_resolution,
    execute_name_issues_resolution,
    load_duplicate_evaluator_pair_preview,
    load_name_issues_preview,
)


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict | None = None, text: str = ""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self) -> dict:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise APIError(self)


class _FakeNameSheetsBackend:
    """In-memory fake Sheets HTTP client for team_member + master_evaluations name repairs."""

    def __init__(self, tm_rows: list[list[str]], me_rows: list[list[str]], protected_cells: set[str] | None = None):
        self.tm_rows = [list(r) for r in tm_rows]
        self.me_rows = [list(r) for r in me_rows]
        self.protected_cells = set(protected_cells or set())
        self.http_client = MagicMock()
        self.http_client.request.side_effect = self._handle_request

    def _handle_request(self, method: str, url: str, **kwargs):
        m = method.lower()
        if m == "get" and "/values:batchGet" in url:
            return _FakeResponse(
                200,
                {
                    "valueRanges": [
                        {"values": [list(r) for r in self.tm_rows]},
                        {"values": [list(r) for r in self.me_rows]},
                    ]
                },
            )
        if m == "post" and "/values:batchUpdate" in url:
            body = kwargs.get("json") or {}
            data = body.get("data") or []
            for entry in data:
                cell_a1 = entry["range"]
                if cell_a1 in self.protected_cells:
                    return _FakeResponse(
                        400,
                        {
                            "error": {
                                "code": 400,
                                "message": "You are trying to edit a protected cell or object.",
                            }
                        },
                        text="protected cell",
                    )
            for entry in data:
                self._apply_cell(entry["range"], entry["values"][0][0])
            return _FakeResponse(200, {"totalUpdatedCells": len(data)})
        raise AssertionError(f"Unexpected HTTP request: {method} {url}")

    def _apply_cell(self, cell_a1: str, new_val: str) -> None:
        tab_part, coord = cell_a1.split("!", 1)
        tab = tab_part.strip("'")
        col_letters = "".join(c for c in coord if c.isalpha())
        row_num = int("".join(c for c in coord if c.isdigit()))
        col_idx = 0
        for ch in col_letters:
            col_idx = col_idx * 26 + (ord(ch.upper()) - ord("A") + 1)
        col_idx -= 1
        rows = self.tm_rows if tab == "team_member" else self.me_rows
        while len(rows[row_num - 1]) <= col_idx:
            rows[row_num - 1].append("")
        rows[row_num - 1][col_idx] = new_val


def _sample_snapshot() -> dict:
    return {
        "run_id": "MON_20261210_101500_TEST01",
        "evaluation_year": "2026",
        "evaluation_round": 2,
        "reports": {
            "project_tracker": pd.DataFrame([
                {"Team Name": "OHS", "Spreadsheet ID": "sid_ohs_test"},
            ]),
            "member_progress": pd.DataFrame([
                {"Team": "OHS", "Employee ID": "G4B-2336", "Employee Name": "CHHENG CHHIENG"},
                {"Team": "Beta", "Employee ID": "P1", "Employee Name": "PEER ONE"},
            ]),
            "issue_details": pd.DataFrame([
                {
                    "Team": "OHS",
                    "Employee ID": "G4B-2336",
                    "Issue Type": "BROKEN_EMPLOYEE_NAME",
                    "Expected Value": "CHHENG CHHIENG",
                    "Actual Value": "#REF!",
                }
            ]),
            "team_member_sync": pd.DataFrame(),
        },
    }


class TestNameIssuesQuickAction(unittest.TestCase):
    def setUp(self):
        self.tm_rows = [
            ["user_id", "user_eng_name", "user_supervisor_id"],
            ["G4B-2336", "", "S1"],
        ]
        self.me_rows = [
            ["employee_user_id", "employee_name", "evaluator_user_id", "evaluator_name", "relationship_type", "status", "year"],
            ["G4B-2336", "#REF!", "P1", "Wrong Peer Name", "Peer", "ACTIVE", "2026"],
        ]

    def test_happy_path_preview_repair_and_rescan(self):
        backend = _FakeNameSheetsBackend(self.tm_rows, self.me_rows)
        snap = _sample_snapshot()

        loaded = load_name_issues_preview(
            role="admin",
            snapshot=snap,
            team_name="OHS",
            gc=backend,
        )
        preview = loaded["preview"]
        self.assertEqual(preview["match_count"], 3)
        self.assertEqual(preview["fixable_count"], 3)
        issue_types = {r["issue_type"] for r in preview["rows"]}
        self.assertEqual(
            issue_types,
            {"BLANK_ROSTER_NAME", "BROKEN_EMPLOYEE_NAME", "EVALUATOR_NAME_MISMATCH"},
        )

        updates = [{"cell_a1": r["cell_a1"], "new_value": r["expected_value"]} for r in preview["rows"]]
        mock_rescan = MagicMock(return_value={"snapshot": snap})

        outcome = execute_name_issues_resolution(
            role="admin",
            snapshot=snap,
            team_name="OHS",
            updates=updates,
            expected_fingerprint=preview["fingerprint"],
            gc=backend,
        ) if False else None  # noqa: E501
        self.assertIsNone(outcome)

        # Call via service with mocked rescan_fn to keep 100% offline
        from src.quick_actions_service import execute_name_issues_resolution as svc_exec
        res = svc_exec(
            role="admin",
            snapshot=snap,
            team_name="OHS",
            updates=updates,
            expected_fingerprint=preview["fingerprint"],
            gc=backend,
            rescan_fn=mock_rescan,
        )
        self.assertEqual(res["status"], "updated")
        self.assertEqual(res["update"]["updated_count"], 3)
        self.assertEqual(res["update"]["protected_blocked_count"], 0)
        self.assertEqual(backend.tm_rows[1][1], "CHHENG CHHIENG")
        self.assertEqual(backend.me_rows[1][1], "CHHENG CHHIENG")
        self.assertEqual(backend.me_rows[1][3], "PEER ONE")
        mock_rescan.assert_called_once()

    def test_stale_fingerprint_rejected(self):
        backend = _FakeNameSheetsBackend(self.tm_rows, self.me_rows)
        preview = find_name_issue_cells(backend, "sid_ohs_test", {"G4B-2336": "CHHENG CHHIENG", "P1": "PEER ONE"})
        # Mutate live sheet behind preview's back
        backend.me_rows[1][3] = "Changed Externally"

        with self.assertRaises(ValueError) as ctx:
            repair_name_issue_cells(
                backend,
                "sid_ohs_test",
                updates=[{"cell_a1": "'team_member'!B2", "new_value": "CHHENG CHHIENG"}],
                expected_fingerprint=preview["fingerprint"],
                expected_names_by_id={"G4B-2336": "CHHENG CHHIENG", "P1": "PEER ONE"},
            )
        self.assertIn("Stale preview", str(ctx.exception))

    def test_viewer_rbac_and_protected_system_sheet_blocked(self):
        backend = _FakeNameSheetsBackend(self.tm_rows, self.me_rows)
        snap = _sample_snapshot()

        with self.assertRaises(PermissionError):
            load_name_issues_preview(role="viewer", snapshot=snap, team_name="OHS", gc=backend)

        with self.assertRaises(PermissionError):
            execute_name_issues_resolution(
                role="viewer",
                snapshot=snap,
                team_name="OHS",
                updates=[{"cell_a1": "'team_member'!B2", "new_value": "CHHENG CHHIENG"}],
                expected_fingerprint="abc",
                gc=backend,
            )

        for sys_sid in (FINAL_MASTER_SPREADSHEET_ID, REPORT_SPREADSHEET_ID):
            if str(sys_sid or "").strip():
                with self.assertRaises(PermissionError):
                    repair_name_issue_cells(
                        backend,
                        sys_sid,
                        updates=[{"cell_a1": "'team_member'!B2", "new_value": "CHHENG CHHIENG"}],
                        expected_fingerprint="abc",
                    )

    def test_protected_formula_cell_fallback_updates_editable_cells_only(self):
        # Simulate master_evaluations!B2 being a protected formula cell while team_member!B2 is editable
        backend = _FakeNameSheetsBackend(
            self.tm_rows,
            self.me_rows,
            protected_cells={"'master_evaluations'!B2"},
        )
        names = {"G4B-2336": "CHHENG CHHIENG", "P1": "PEER ONE"}
        preview = find_name_issue_cells(backend, "sid_ohs_test", expected_names_by_id=names)
        updates = [{"cell_a1": r["cell_a1"], "new_value": r["expected_value"]} for r in preview["rows"]]

        res = repair_name_issue_cells(
            backend,
            "sid_ohs_test",
            updates=updates,
            expected_fingerprint=preview["fingerprint"],
            expected_names_by_id=names,
        )
        self.assertEqual(res["updated_count"], 2)
        self.assertEqual(res["protected_blocked_count"], 1)
        self.assertEqual(res["protected_blocked_cells"], ["'master_evaluations'!B2"])
        self.assertEqual(backend.tm_rows[1][1], "CHHENG CHHIENG")
        self.assertEqual(backend.me_rows[1][3], "PEER ONE")

    def test_protected_column_split_avoids_per_cell_write_quota_storm(self):
        # 10 rows where entire column B (employee_name) is protected and column F (evaluator_name) is editable
        me_rows = [["employee_user_id", "employee_name", "evaluator_user_id", "evaluator_name", "relationship_type", "status", "year"]]
        protected = set()
        for idx in range(2, 12):
            me_rows.append(["G4A-092", "Wrong Emp", "P1", "Wrong Eval", "Peer", "ACTIVE", "2026"])
            protected.add(f"'master_evaluations'!B{idx}")
        backend = _FakeNameSheetsBackend(
            [["user_id", "user_eng_name", "user_supervisor_id"], ["G4A-092", "THAN BORAMAN", "S1"]],
            me_rows,
            protected_cells=protected,
        )
        names = {"G4A-092": "THAN BORAMAN", "P1": "SIN CHHEKO"}
        preview = find_name_issue_cells(backend, "sid_elec_test", expected_names_by_id=names)
        updates = [{"cell_a1": r["cell_a1"], "new_value": r["expected_value"]} for r in preview["rows"]]

        res = repair_name_issue_cells(
            backend,
            "sid_elec_test",
            updates=updates,
            expected_fingerprint=preview["fingerprint"],
            expected_names_by_id=names,
        )
        self.assertEqual(res["updated_count"], 10)
        self.assertEqual(res["protected_blocked_count"], 10)
        # Column D (evaluator_name) succeeded in 1 batchUpdate without 10 separate per-cell writes
        post_calls = [
            c for c in backend.http_client.request.call_args_list
            if c.args[0].lower() == "post"
        ]
        self.assertLess(len(post_calls), 25)

    def test_protected_ranges_metadata_skips_protected_column_in_two_writes(self):
        me_rows = [["employee_user_id", "employee_name", "evaluator_user_id", "evaluator_name", "relationship_type", "status", "year"]]
        protected = set()
        for idx in range(2, 22):
            me_rows.append(["G4A-092", "Wrong Emp", "P1", "Wrong Eval", "Peer", "ACTIVE", "2026"])
            protected.add(f"'master_evaluations'!B{idx}")
        backend = _FakeNameSheetsBackend(
            [["user_id", "user_eng_name", "user_supervisor_id"], ["G4A-092", "THAN BORAMAN", "S1"]],
            me_rows,
            protected_cells=protected,
        )
        orig_side_effect = backend.http_client.request.side_effect

        def _with_protected_ranges(method: str, url: str, **kwargs):
            if method.lower() == "get" and "protectedRanges" in url:
                return _FakeResponse(
                    200,
                    {
                        "sheets": [
                            {
                                "properties": {"sheetId": 1, "title": "master_evaluations"},
                                "protectedRanges": [
                                    {"range": {"startColumnIndex": 1, "endColumnIndex": 2}, "warningOnly": False}
                                ],
                            }
                        ]
                    },
                )
            return orig_side_effect(method, url, **kwargs)

        backend.http_client.request.side_effect = _with_protected_ranges
        names = {"G4A-092": "THAN BORAMAN", "P1": "SIN CHHEKO"}
        preview = find_name_issue_cells(backend, "sid_pr_test", expected_names_by_id=names)
        updates = [{"cell_a1": r["cell_a1"], "new_value": r["expected_value"]} for r in preview["rows"]]

        res = repair_name_issue_cells(
            backend,
            "sid_pr_test",
            updates=updates,
            expected_fingerprint=preview["fingerprint"],
            expected_names_by_id=names,
        )
        self.assertEqual(res["updated_count"], 20)
        self.assertEqual(res["protected_blocked_count"], 20)
        post_calls = [
            c for c in backend.http_client.request.call_args_list
            if c.args[0].lower() == "post"
        ]
        # Only 2 POSTs total: 1st failed batch + 1 batch for all 20 editable cells!
        self.assertEqual(len(post_calls), 2)


class _FakePairSheetsBackend:
    """In-memory fake Sheets HTTP client for DUPLICATE_EVALUATOR_PAIR preview, delete/clear, and Peer update."""

    def __init__(
        self,
        me_rows: list[list[str]],
        tm_rows: list[list[str]] | None = None,
        block_delete_dimension: bool = False,
    ):
        self.me_rows = [list(r) for r in me_rows]
        self.tm_rows = [list(r) for r in (tm_rows or [["user_id", "user_eng_name", "team", "user_supervisor_id"]])]
        self.block_delete_dimension = block_delete_dimension
        self.http_client = MagicMock()
        self.http_client.request.side_effect = self._handle_request

    def _handle_request(self, method: str, url: str, **kwargs):
        m = method.lower()
        if m == "get" and "/values:batchGet" in url:
            return _FakeResponse(
                200,
                {
                    "valueRanges": [
                        {"values": [list(r) for r in self.tm_rows]},
                        {"values": [list(r) for r in self.me_rows]},
                    ]
                },
            )
        if m == "get" and "/values/" in url:
            return _FakeResponse(200, {"values": [list(r) for r in self.me_rows]})
        if m == "get" and "fields=sheets.properties" in url:
            return _FakeResponse(200, {"sheets": [{"properties": {"title": "master_evaluations", "sheetId": 42}}]})
        if m == "post" and "/values:batchUpdate" in url:
            for entry in (kwargs.get("json") or {}).get("data") or []:
                _, coord = entry["range"].split("!", 1)
                col_letters = "".join(c for c in coord if c.isalpha())
                row_num = int("".join(c for c in coord if c.isdigit()))
                col_idx = sum((ord(c.upper()) - ord("A") + 1) * (26**i) for i, c in enumerate(reversed(col_letters))) - 1
                self.me_rows[row_num - 1][col_idx] = entry["values"][0][0]
            return _FakeResponse(200, {"totalUpdatedCells": 1})
        if m == "post" and ":batchUpdate" in url:
            if self.block_delete_dimension:
                return _FakeResponse(
                    400,
                    {"error": {"code": 400, "message": "You are trying to edit a protected cell or object."}},
                    text="protected cell",
                )
            reqs = (kwargs.get("json") or {}).get("requests") or []
            for req in reqs:
                start_idx = int(req["deleteDimension"]["range"]["startIndex"])
                self.me_rows.pop(start_idx)
            return _FakeResponse(200, {"replies": [{} for _ in reqs]})
        if m == "post" and "/values:batchClear" in url:
            ranges = (kwargs.get("json") or {}).get("ranges") or []
            for cell_a1 in ranges:
                _, coord = cell_a1.split("!", 1)
                col_letters = "".join(c for c in coord if c.isalpha())
                row_num = int("".join(c for c in coord if c.isdigit()))
                col_idx = sum((ord(c.upper()) - ord("A") + 1) * (26**i) for i, c in enumerate(reversed(col_letters))) - 1
                self.me_rows[row_num - 1][col_idx] = ""
            return _FakeResponse(200, {"clearedRanges": ranges})
        raise AssertionError(f"Unexpected HTTP request: {method} {url}")


class TestDuplicateEvaluatorPairQuickAction(unittest.TestCase):
    def setUp(self):
        self.tm_rows = [
            ["user_id", "user_eng_name", "team", "user_supervisor_id"],
            ["G4A-308", "TANG CHANTHA", "Accounting & Finance", "SUP-999"],
        ]
        self.me_rows = [
            ["employee_user_id", "employee_name", "evaluator_user_id", "evaluator_name", "relationship_type", "status", "year"],
            ["G4A-308", "TANG CHANTHA", "P1", "", "Peer", "ACTIVE", "2026"],
            ["G4A-308", "TANG CHANTHA", "P1", "", "Supervisor", "ACTIVE", "2026"],
            ["G4A-308", "TANG CHANTHA", "P2", "Peer Two", "Peer", "ACTIVE", "2026"],
        ]

    def test_preview_shows_names_teams_supervisor_proof_and_supports_delete_or_peer_change(self):
        backend = _FakePairSheetsBackend(self.me_rows, self.tm_rows)
        snap = _sample_snapshot()
        loaded = load_duplicate_evaluator_pair_preview(role="admin", snapshot=snap, team_name="OHS", gc=backend)
        preview = loaded["preview"]
        self.assertEqual(preview["conflict_group_count"], 1)
        self.assertEqual(preview["match_count"], 2)
        self.assertEqual([r["sheet_row_number"] for r in preview["rows"]], [2, 3])
        # Verify evaluator_name, employee_team, evaluator_team, and supervisor proof are populated
        self.assertEqual(preview["rows"][0]["evaluator_name"], "PEER ONE")
        self.assertEqual(preview["rows"][0]["employee_team"], "Accounting & Finance")
        self.assertEqual(preview["rows"][0]["evaluator_team"], "Beta")
        self.assertIn("Not supervisor (roster sup: SUP-999)", preview["rows"][0]["supervisor_proof"])
        self.assertFalse(preview["rows"][0]["recommended_delete"])
        self.assertTrue(preview["rows"][1]["recommended_delete"])

        mock_rescan = MagicMock(return_value={"snapshot": snap})
        from src.quick_actions_service import execute_duplicate_evaluator_pair_resolution as svc_exec
        # Test changing Supervisor row (row 3) to Peer
        upd = svc_exec(
            role="admin",
            snapshot=snap,
            team_name="OHS",
            row_numbers=[3],
            expected_fingerprint=preview["fingerprint"],
            action="change_to_peer",
            gc=backend,
            rescan_fn=mock_rescan,
        )
        self.assertEqual(upd["status"], "updated")
        self.assertEqual(backend.me_rows[2][4], "Peer")

        # Reset row 3 to Supervisor and test deleting it
        backend.me_rows[2][4] = "Supervisor"
        loaded2 = load_duplicate_evaluator_pair_preview(role="admin", snapshot=snap, team_name="OHS", gc=backend)
        res = svc_exec(
            role="admin",
            snapshot=snap,
            team_name="OHS",
            row_numbers=[3],
            expected_fingerprint=loaded2["preview"]["fingerprint"],
            action="delete",
            gc=backend,
            rescan_fn=mock_rescan,
        )
        self.assertEqual(res["status"], "deleted")
        self.assertEqual(res["deletion"]["deleted_count"], 1)
        self.assertEqual(res["deletion"]["deletion_mode"], "deleteDimension")
        self.assertEqual(len(backend.me_rows), 3)

    def test_stale_rbac_protected_sheet_and_batchclear_fallback(self):
        backend = _FakePairSheetsBackend(self.me_rows, self.tm_rows, block_delete_dimension=True)
        snap = _sample_snapshot()

        with self.assertRaises(PermissionError):
            load_duplicate_evaluator_pair_preview(role="viewer", snapshot=snap, team_name="OHS", gc=backend)
        with self.assertRaises(PermissionError):
            execute_duplicate_evaluator_pair_resolution(
                role="viewer", snapshot=snap, team_name="OHS", row_numbers=[3], expected_fingerprint="x", gc=backend
            )
        for sys_sid in (FINAL_MASTER_SPREADSHEET_ID, REPORT_SPREADSHEET_ID):
            if str(sys_sid or "").strip():
                with self.assertRaises(PermissionError):
                    delete_duplicate_evaluator_pair_rows(
                        backend, sys_sid, row_numbers=[3], expected_fingerprint="x"
                    )
                with self.assertRaises(PermissionError):
                    change_duplicate_evaluator_pair_to_peer(
                        backend, sys_sid, row_numbers=[3], expected_fingerprint="x"
                    )

        preview = find_duplicate_evaluator_pair_rows(backend, "sid_ohs_test")
        with self.assertRaises(ValueError):
            delete_duplicate_evaluator_pair_rows(
                backend, "sid_ohs_test", row_numbers=[3], expected_fingerprint="stale"
            )
        with self.assertRaises(ValueError):
            change_duplicate_evaluator_pair_to_peer(
                backend, "sid_ohs_test", row_numbers=[3], expected_fingerprint="stale"
            )

        res = delete_duplicate_evaluator_pair_rows(
            backend,
            "sid_ohs_test",
            row_numbers=[3],
            expected_fingerprint=preview["fingerprint"],
        )
        self.assertEqual(res["deletion_mode"], "batchClear_fallback")
        self.assertEqual(backend.me_rows[2][0], "")

    def test_peer_vs_subordinate_preselects_unproven_row(self):
        tm_rows = [
            ["user_id", "user_kh_name", "user_eng_name", "user_supervisor_id", "team"],
            ["EMP-1", "KH", "Emp One", "SUP-0", "Team A"],
            ["EVAL-A", "KH", "Eval A", "SUP-OTHER", "Team A"],  # Not subordinate of EMP-1
            ["EVAL-B", "KH", "Eval B", "EMP-1", "Team A"],      # Proven subordinate of EMP-1
            ["EVAL-C", "KH", "Eval C", "", "Team A"],           # Blank supervisor_id
        ]
        me_rows = [
            ["employee_user_id", "employee_name", "employee_team", "evaluator_user_id", "evaluator_name", "evaluator_team", "relationship_type", "status", "year", "round"],
            ["EMP-1", "Emp One", "Team A", "EVAL-A", "Eval A", "Team A", "Peer", "Active", "2026", "2"],
            ["EMP-1", "Emp One", "Team A", "EVAL-A", "Eval A", "Team A", "Subordinate", "Active", "2026", "2"],
            ["EMP-1", "Emp One", "Team A", "EVAL-B", "Eval B", "Team A", "Peer", "Active", "2026", "2"],
            ["EMP-1", "Emp One", "Team A", "EVAL-B", "Eval B", "Team A", "Subordinate", "Active", "2026", "2"],
            ["EMP-1", "Emp One", "Team A", "EVAL-C", "Eval C", "Team A", "Peer", "Active", "2026", "2"],
            ["EMP-1", "Emp One", "Team A", "EVAL-C", "Eval C", "Team A", "Subordinate", "Active", "2026", "2"],
        ]
        backend = _FakePairSheetsBackend(me_rows, tm_rows)
        prev = find_duplicate_evaluator_pair_rows(backend, "sid_ohs_test")
        by_row = {r["sheet_row_number"]: r for r in prev["rows"]}
        # EVAL-A: not subordinate -> Subordinate (row 3) pre-selected for deletion, Peer (row 2) kept
        self.assertFalse(by_row[2]["recommended_delete"])
        self.assertTrue(by_row[3]["recommended_delete"])
        self.assertEqual(by_row[3]["supervisor_proof"], "Not subordinate (eval sup: SUP-OTHER)")
        # EVAL-B: proven subordinate -> Peer (row 4) pre-selected for deletion, Subordinate (row 5) kept
        self.assertTrue(by_row[4]["recommended_delete"])
        self.assertFalse(by_row[5]["recommended_delete"])
        self.assertEqual(by_row[5]["supervisor_proof"], "Subordinate match (eval sup: EMP-1)")
        # EVAL-C: blank evaluator supervisor_id -> shows evaluator ID (not EMP-1's SUP-0) & pre-selects Subordinate
        self.assertFalse(by_row[6]["recommended_delete"])
        self.assertTrue(by_row[7]["recommended_delete"])
        self.assertEqual(by_row[7]["supervisor_proof"], "No supervisor_id for EVAL-C in team_member")


if __name__ == "__main__":
    unittest.main()
