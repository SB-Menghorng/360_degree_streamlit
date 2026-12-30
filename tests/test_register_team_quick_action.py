"""Offline unit tests for Register Team Spreadsheet & Verify Cycle Quick Action."""

import json
from pathlib import Path
import sys
import tempfile
import unittest

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.config import FINAL_MASTER_SPREADSHEET_ID
from src.quick_actions_service import execute_register_unregistered_team


class TestRegisterTeamQuickAction(unittest.TestCase):
    def test_viewer_denied_and_admin_registers_team_and_cycle(self):
        snapshot = {
            "summary": {"Evaluation Year": "2026", "Evaluation Round": "2"},
            "reports": {
                "project_tracker": pd.DataFrame([
                    {"Team Name": "Laboratory", "Spreadsheet ID": "SID_LAB_12345"},
                ])
            },
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            reg_path = Path(tmpdir) / "team_spreadsheets.json"
            cyc_path = Path(tmpdir) / "spreadsheet_cycles.json"
            reg_path.write_text("{}", encoding="utf-8")
            cyc_path.write_text("{}", encoding="utf-8")

            # Viewer denied
            with self.assertRaises(PermissionError):
                execute_register_unregistered_team(
                    role="viewer",
                    snapshot=snapshot,
                    team_name="Laboratory",
                    spreadsheet_id="SID_LAB_12345",
                    registry_path=reg_path,
                    cycles_path=cyc_path,
                    gc=object(),
                )

            # Protected Master Spreadsheet denied
            if FINAL_MASTER_SPREADSHEET_ID:
                with self.assertRaises(PermissionError):
                    execute_register_unregistered_team(
                        role="admin",
                        snapshot=snapshot,
                        team_name="BadMaster",
                        spreadsheet_id=FINAL_MASTER_SPREADSHEET_ID,
                        registry_path=reg_path,
                        cycles_path=cyc_path,
                        gc=object(),
                    )

            rescanned: list[tuple[str, str]] = []

            def _fake_rescan(**kwargs):
                rescanned.append((kwargs["team_name"], kwargs["spreadsheet_id"]))
                return {"snapshot": kwargs["snapshot"]}

            outcome = execute_register_unregistered_team(
                role="admin",
                snapshot=snapshot,
                team_name="Laboratory",
                spreadsheet_id="SID_LAB_12345",
                verify_cycle=True,
                registry_path=reg_path,
                cycles_path=cyc_path,
                gc=object(),
                rescan_fn=_fake_rescan,
            )

            self.assertEqual(outcome["status"], "registered")
            self.assertTrue(outcome["register"]["registry_updated"])
            self.assertTrue(outcome["register"]["cycle_verified"])
            self.assertEqual(rescanned, [("Laboratory", "SID_LAB_12345")])

            reg_data = json.loads(reg_path.read_text(encoding="utf-8"))
            cyc_data = json.loads(cyc_path.read_text(encoding="utf-8"))
            self.assertIn("Laboratory", reg_data)
            self.assertEqual(reg_data["Laboratory"]["spreadsheet_id"], "SID_LAB_12345")
            self.assertIn("SID_LAB_12345", cyc_data)
            self.assertTrue(cyc_data["SID_LAB_12345"]["verified"])
            self.assertEqual(cyc_data["SID_LAB_12345"]["evaluation_round"], 2)


if __name__ == "__main__":
    unittest.main()
