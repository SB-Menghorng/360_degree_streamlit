"""Offline unit tests for DUPLICATE_ROSTER_NAME Quick Action (fake Sheets HTTP only)."""

from __future__ import annotations

import copy
import re
import unittest
from urllib.parse import unquote

from src.config import FINAL_MASTER_SPREADSHEET_ID, REPORT_SPREADSHEET_ID
from src.sheets_client import (
    delete_duplicate_roster_name_rows,
    find_duplicate_roster_name_rows,
)
from src.ui.tab_monitor import (
    execute_duplicate_roster_name_resolution,
    load_duplicate_roster_name_preview,
)


class _FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200, text: str = ""):
        self._payload = payload
        self.status_code = status_code
        self.text = text

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}: {self.text}")

    def json(self) -> dict:
        return self._payload


class _FakeDupNameBackend:
    def __init__(self, protect_delete_dimension: bool = False):
        self.protect_delete_dimension = protect_delete_dimension
        self.sheets = {
            "team_member": [
                ["user_id", "user_kh_name", "user_eng_name", "user_supervisor_id", "supervisor_name", "role", "club", "team", "unit", "status"],
                ["KFP1-010", "KH-A", "DUPLICATE NAME", "SUP-01", "Sup", "QI", "Club", "Team A", "Prod", "working"],
                ["KFP1-099", "KH-A", "DUPLICATE NAME", "", "", "QI", "Club", "Team A", "Prod", "working"],
                ["KFP1-020", "KH-B", "OTHER PERSON", "SUP-01", "Sup", "QI", "Club", "Team A", "Prod", "working"],
            ],
            "master_evaluations": [
                ["employee_user_id", "employee_name", "employee_club", "employee_team", "evaluator_user_id", "evaluator_name", "evaluator_club", "evaluator_team", "relationship_type", "strength", "status", "year", "round"],
                ["KFP1-010", "DUPLICATE NAME", "Club", "Team A", "SUP-01", "Sup", "Club", "Team A", "Supervisor", "", "Active", "2026", "2"],
                ["KFP1-099", "DUPLICATE NAME", "Club", "Team A", "KFP1-020", "OTHER PERSON", "Club", "Team A", "Peer", "", "Active", "2026", "2"],
            ],
        }
        self.sheet_ids = {"team_member": 101, "master_evaluations": 202}

        backend = self

        class _Http:
            def request(self, method: str, url: str, **kwargs):
                m_method = method.lower()
                if m_method == "get" and "fields=sheets.properties" in url:
                    return _FakeResponse({
                        "sheets": [
                            {"properties": {"title": title, "sheetId": gid}}
                            for title, gid in backend.sheet_ids.items()
                        ]
                    })
                if m_method == "get" and "/values/" in url:
                    tab = unquote(url.split("/values/")[-1].split("?")[0]).split("!")[0].strip("'")
                    return _FakeResponse({"values": copy.deepcopy(backend.sheets.get(tab, []))})
                if m_method == "post" and ":batchUpdate" in url:
                    if backend.protect_delete_dimension:
                        return _FakeResponse(
                            {},
                            status_code=400,
                            text="Invalid data[0]: You are trying to edit a protected cell or object.",
                        )
                    for req in (kwargs.get("json") or {}).get("requests", []):
                        rng = req["deleteDimension"]["range"]
                        gid = rng["sheetId"]
                        tab = next(t for t, g in backend.sheet_ids.items() if g == gid)
                        del backend.sheets[tab][rng["startIndex"] : rng["endIndex"]]
                    return _FakeResponse({})
                if m_method == "post" and "/values:batchClear" in url:
                    for rng in (kwargs.get("json") or {}).get("ranges", []):
                        tab, cell = rng.split("!", 1)
                        tab = tab.strip("'")
                        m = re.match(r"^([A-Z]+)(\d+)$", cell)
                        col_idx = ord(m.group(1)) - ord("A")
                        row_idx = int(m.group(2)) - 1
                        backend.sheets[tab][row_idx][col_idx] = ""
                    return _FakeResponse({})
                raise AssertionError(f"Unexpected HTTP call: {method} {url}")

        self.http_client = _Http()


class TestDuplicateRosterNameResolution(unittest.TestCase):
    def test_happy_path_preview_delete_and_me_cleanup(self):
        gc = _FakeDupNameBackend()
        sid = "TEAM_A_SID"
        snapshot = {"reports": {"project_tracker": __import__("pandas").DataFrame([{"Team Name": "Team A", "Spreadsheet ID": sid}])}}

        loaded = load_duplicate_roster_name_preview(
            "admin",
            snapshot,
            "Team A",
            target_name="DUPLICATE NAME",
            employee_ids=["KFP1-010", "KFP1-099"],
            spreadsheet_id=sid,
            gc=gc,
        )
        preview = loaded["preview"]
        self.assertEqual(preview["match_count"], 2)
        self.assertEqual([r["user_id"] for r in preview["rows"]], ["KFP1-010", "KFP1-099"])
        self.assertEqual([r["me_row_count"] for r in preview["rows"]], [1, 1])

        outcome = execute_duplicate_roster_name_resolution(
            "admin",
            snapshot,
            "Team A",
            delete_row_numbers=[3],  # Delete KFP1-099 at sheet row 3
            expected_fingerprint=preview["fingerprint"],
            also_delete_me_rows=True,
            target_name="DUPLICATE NAME",
            employee_ids=["KFP1-010", "KFP1-099"],
            spreadsheet_id=sid,
            gc=gc,
            rescan_fn=lambda **kw: {"snapshot": {"rescanned": True}},
        )
        self.assertEqual(outcome["status"], "resolved")
        self.assertEqual(outcome["deletion"]["deleted_user_ids"], ["KFP1-099"])
        self.assertEqual(outcome["deletion"]["me_deleted_row_numbers"], [3])
        self.assertEqual(len(gc.sheets["team_member"]), 3)  # Header + KFP1-010 + KFP1-020
        self.assertEqual(len(gc.sheets["master_evaluations"]), 2)  # Header + KFP1-010

    def test_stale_fingerprint_rejected(self):
        gc = _FakeDupNameBackend()
        with self.assertRaises(ValueError):
            delete_duplicate_roster_name_rows(
                gc,
                "TEAM_A_SID",
                delete_row_numbers=[3],
                expected_fingerprint="wrong_fingerprint",
                target_name="DUPLICATE NAME",
            )

    def test_viewer_rejected(self):
        gc = _FakeDupNameBackend()
        snapshot = {"reports": {}}
        with self.assertRaises(PermissionError):
            load_duplicate_roster_name_preview("viewer", snapshot, "Team A", target_name="DUPLICATE NAME", spreadsheet_id="TEAM_A_SID", gc=gc)
        with self.assertRaises(PermissionError):
            execute_duplicate_roster_name_resolution(
                "viewer", snapshot, "Team A", delete_row_numbers=[3], expected_fingerprint="fp", spreadsheet_id="TEAM_A_SID", gc=gc
            )

    def test_protected_system_spreadsheets_rejected(self):
        gc = _FakeDupNameBackend()
        for protected_sid in (FINAL_MASTER_SPREADSHEET_ID, REPORT_SPREADSHEET_ID):
            with self.assertRaises(PermissionError):
                delete_duplicate_roster_name_rows(
                    gc,
                    protected_sid,
                    delete_row_numbers=[3],
                    expected_fingerprint="fp",
                    target_name="DUPLICATE NAME",
                )

    def test_protected_cell_fallback_clears_key_cells(self):
        gc = _FakeDupNameBackend(protect_delete_dimension=True)
        prev = find_duplicate_roster_name_rows(gc, "TEAM_A_SID", target_name="DUPLICATE NAME")
        res = delete_duplicate_roster_name_rows(
            gc,
            "TEAM_A_SID",
            delete_row_numbers=[3],
            expected_fingerprint=prev["fingerprint"],
            also_delete_me_rows=True,
            target_name="DUPLICATE NAME",
        )
        self.assertEqual(res["resolution_method"], "clear_user_id")
        self.assertEqual(gc.sheets["team_member"][2][0], "")
        self.assertEqual(gc.sheets["master_evaluations"][2][0], "")
        self.assertEqual(gc.sheets["master_evaluations"][2][4], "")


if __name__ == "__main__":
    unittest.main()
