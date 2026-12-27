"""Offline unit tests for 2-decision Name Issues cross-team propagation Quick Action."""

from pathlib import Path
import sys
import unittest

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.config import FINAL_MASTER_SPREADSHEET_ID
from src.quick_actions_service import (
    execute_cross_team_name_propagation,
    load_cross_team_name_propagation_preview,
)
from src.sheets_client import (
    find_cross_team_name_cells_for_targets,
    propagate_name_updates_across_teams,
)


class _FakeResponse:
    def __init__(self, payload: dict | None = None, status_error: Exception | None = None):
        self._payload = payload or {}
        self._status_error = status_error

    def raise_for_status(self) -> None:
        if self._status_error is not None:
            raise self._status_error

    def json(self) -> dict:
        return self._payload


class _FakeHttpClient:
    def __init__(
        self,
        sheets_data: dict[str, tuple[list[list[str]], list[list[str]]]],
        protected_cells: set[tuple[str, str]] | None = None,
    ):
        self.sheets_data = sheets_data
        self.protected_cells = set(protected_cells or ())
        self.batch_updates: list[tuple[str, list[dict]]] = []

    def request(self, method: str, url: str, json: dict | None = None, **_kwargs) -> _FakeResponse:
        if method.lower() == "get" and "values:batchGet" in url:
            sid = url.split("/spreadsheets/")[1].split("/values:batchGet")[0]
            tm_vals, me_vals = self.sheets_data[sid]
            return _FakeResponse({
                "valueRanges": [
                    {"values": tm_vals},
                    {"values": me_vals},
                ]
            })
        if method.lower() == "post" and "values:batchUpdate" in url:
            sid = url.split("/spreadsheets/")[1].split("/values:batchUpdate")[0]
            data = (json or {}).get("data", [])
            for entry in data:
                if (sid, entry["range"]) in self.protected_cells:
                    return _FakeResponse(
                        status_error=Exception(
                            "APIError: [400]: You are trying to edit a protected cell or object."
                        )
                    )
            self.batch_updates.append((sid, data))
            return _FakeResponse({"totalUpdatedCells": len(data)})
        raise AssertionError(f"Unexpected HTTP call: {method} {url}")


class _FakeClient:
    def __init__(self, http_client: _FakeHttpClient):
        self.http_client = http_client


def _build_fake_sheets() -> dict[str, tuple[list[list[str]], list[list[str]]]]:
    tm_alpha = [
        ["user_id", "user_eng_name"],
        ["KFP1-072", "HENG LY"],
        ["G4B-819", "TOUCH MOM"],
    ]
    me_alpha = [
        ["employee_user_id", "employee_name", "evaluator_user_id", "evaluator_name"],
        ["KFP1-072", "CHIN SINA", "G4B-819", "YAN CHANYIM"],
    ]
    tm_beta = [
        ["user_id", "user_eng_name"],
        ["KFP1-072", "CHIN SINA"],  # already matches target
        ["G4B-819", "OLD NAME"],
    ]
    me_beta = [
        ["employee_user_id", "employee_name", "evaluator_user_id", "evaluator_name"],
        ["EMP-100", "OTHER", "G4B-819", "WRONG EVAL"],
    ]
    return {
        "SID_ALPHA": (tm_alpha, me_alpha),
        "SID_BETA": (tm_beta, me_beta),
    }


class TestNamePropagationQuickAction(unittest.TestCase):
    def test_find_cross_team_cells_skips_matching_and_protected_system_sheet(self):
        sheets = _build_fake_sheets()
        master_id = FINAL_MASTER_SPREADSHEET_ID or "MASTER_SYSTEM_ID"
        gc = _FakeClient(_FakeHttpClient(sheets))
        team_map = {
            "Alpha": "SID_ALPHA",
            "Beta": "SID_BETA",
            "MasterSystem": master_id,
        }
        res = find_cross_team_name_cells_for_targets(
            gc=gc,  # type: ignore[arg-type]
            team_spreadsheets=team_map,
            target_name_by_id={"kfp1-072": "CHIN SINA", "G4B-819": "YAN CHANYIM"},
        )

        self.assertEqual(res["affected_teams"], ["Alpha", "Beta"])
        self.assertEqual(res["scanned_teams"], ["Alpha", "Beta"])
        self.assertTrue(len(res["scan_errors"]) == 1)  # MasterSystem blocked
        cells = {(r["team_name"], r["cell_a1"], r["new_value"]) for r in res["rows"]}
        self.assertEqual(
            cells,
            {
                ("Alpha", "'team_member'!B2", "CHIN SINA"),
                ("Alpha", "'team_member'!B3", "YAN CHANYIM"),
                ("Beta", "'team_member'!B3", "YAN CHANYIM"),
                ("Beta", "'master_evaluations'!D2", "YAN CHANYIM"),
            },
        )
        self.assertTrue(len(res["fingerprint"]) == 64)

    def test_propagate_updates_stale_check_and_protected_cell_fallback(self):
        sheets = _build_fake_sheets()
        http = _FakeHttpClient(
            sheets,
            protected_cells={("SID_BETA", "'master_evaluations'!D2")},
        )
        gc = _FakeClient(http)
        team_map = {"Alpha": "SID_ALPHA", "Beta": "SID_BETA"}
        targets = {"KFP1-072": "CHIN SINA", "G4B-819": "YAN CHANYIM"}

        preview = find_cross_team_name_cells_for_targets(
            gc=gc,  # type: ignore[arg-type]
            team_spreadsheets=team_map,
            target_name_by_id=targets,
        )
        selected_by_sid: dict[str, list[str]] = {}
        for r in preview["rows"]:
            selected_by_sid.setdefault(r["spreadsheet_id"], []).append(r["cell_a1"])

        # Stale fingerprint rejected
        with self.assertRaises(ValueError):
            propagate_name_updates_across_teams(
                gc=gc,  # type: ignore[arg-type]
                team_spreadsheets=team_map,
                target_name_by_id=targets,
                selected_cells_by_sid=selected_by_sid,
                expected_fingerprint="bad-fingerprint",
            )

        # Valid execution with 1 protected cell fallback
        result = propagate_name_updates_across_teams(
            gc=gc,  # type: ignore[arg-type]
            team_spreadsheets=team_map,
            target_name_by_id=targets,
            selected_cells_by_sid=selected_by_sid,
            expected_fingerprint=preview["fingerprint"],
        )
        self.assertEqual(result["updated_count"], 3)
        self.assertEqual(result["protected_blocked_count"], 1)
        self.assertEqual(result["protected_blocked_cells"], ["Beta:'master_evaluations'!D2"])
        self.assertEqual(set(result["updated_teams"]), {"Alpha", "Beta"})

    def test_service_rbac_and_rescan(self):
        sheets = _build_fake_sheets()
        gc = _FakeClient(_FakeHttpClient(sheets))
        snapshot = {
            "reports": {
                "project_tracker": pd.DataFrame([
                    {"Team Name": "Alpha", "Spreadsheet ID": "SID_ALPHA"},
                    {"Team Name": "Beta", "Spreadsheet ID": "SID_BETA"},
                ])
            }
        }
        targets = {"KFP1-072": "CHIN SINA"}

        # Viewer denied
        with self.assertRaises(PermissionError):
            load_cross_team_name_propagation_preview(
                role="viewer",
                snapshot=snapshot,
                target_name_by_id=targets,
                gc=gc,
                registry_fn=lambda: {},
            )
        with self.assertRaises(PermissionError):
            execute_cross_team_name_propagation(
                role="viewer",
                snapshot=snapshot,
                target_name_by_id=targets,
                selected_cells_by_sid={"SID_ALPHA": ["'team_member'!B2"]},
                expected_fingerprint="fp",
                gc=gc,
                registry_fn=lambda: {},
            )

        # Admin succeeds + triggers rescan
        loaded = load_cross_team_name_propagation_preview(
            role="admin",
            snapshot=snapshot,
            target_name_by_id=targets,
            gc=gc,
            registry_fn=lambda: {},
        )
        prev = loaded["preview"]
        rescanned_teams: list[str] = []

        def _fake_rescan(**kwargs):
            rescanned_teams.append(kwargs["team_name"])
            return {"snapshot": kwargs["snapshot"]}

        outcome = execute_cross_team_name_propagation(
            role="admin",
            snapshot=snapshot,
            target_name_by_id=targets,
            selected_cells_by_sid={"SID_ALPHA": [prev["rows"][0]["cell_a1"]]},
            expected_fingerprint=prev["fingerprint"],
            gc=gc,
            registry_fn=lambda: {},
            rescan_fn=_fake_rescan,
        )
        self.assertEqual(outcome["status"], "updated")
        self.assertEqual(outcome["update"]["updated_count"], 1)
        self.assertEqual(rescanned_teams, ["Alpha"])


if __name__ == "__main__":
    unittest.main()
