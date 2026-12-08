"""Unit tests for Phase 2 Overview page sync readiness and guarded synchronization."""

from pathlib import Path
import sys
import unittest

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.formalize_dashboard import (
    compute_reconcile_input_hash,
    run_formalize_validation_and_reconciliation,
)
from src.ui.page_overview import build_team_sync_readiness_table


def _users_df() -> pd.DataFrame:
    return pd.DataFrame([
        {
            "user_id": "001",
            "user_eng_name": "Alice",
            "user_kh_name": "Alice",
            "team": "TeamA",
            "club": "ClubA",
            "unit": "UnitA",
            "role": "Staff",
            "user_supervisor_id": "002",
        },
        {
            "user_id": "002",
            "user_eng_name": "Bob",
            "user_kh_name": "Bob",
            "team": "TeamA",
            "club": "ClubA",
            "unit": "UnitA",
            "role": "Lead",
            "user_supervisor_id": "",
        },
        {
            "user_id": "003",
            "user_eng_name": "Cara",
            "user_kh_name": "Cara",
            "team": "TeamB",
            "club": "ClubB",
            "unit": "UnitB",
            "role": "Staff",
            "user_supervisor_id": "",
        },
    ])


def _collected_df() -> pd.DataFrame:
    return pd.DataFrame([
        {
            "employee_user_id": "001",
            "employee_name": "Alice",
            "employee_club": "ClubA",
            "employee_team": "TeamA",
            "evaluator_user_id": "002",
            "evaluator_name": "Bob",
            "evaluator_club": "ClubA",
            "evaluator_team": "TeamA",
            "relationship_type": "Supervisor",
            "strength": "1",
            "status": "ACTIVE",
            "year": "2026",
            "Comment": "",
            "_source_team": "TeamA",
            "_source_spreadsheet_id": "sid_a",
            "_source_row_number": "2",
        }
    ])


class TestPageOverview(unittest.TestCase):
    def test_sync_readiness_table_joins_snapshot_and_validated_ssot_without_recollection(self):
        snapshot = {
            "reports": {
                "project_tracker": pd.DataFrame([
                    {"Team Name": "TeamA"},
                    {"Team Name": "TeamB"},
                ])
            }
        }
        df_users = _users_df()
        df_master = pd.DataFrame()
        df_collected = _collected_df()
        val_rec = run_formalize_validation_and_reconciliation(df_collected, df_master, df_users)
        r_hash = compute_reconcile_input_hash(df_users, df_master, df_collected, False, False)

        state = {
            "tab2_df_users": df_users,
            "tab2_df_master": df_master,
            "tab2_df_collected": df_collected,
            "tab2_collection_errors": [],
            "tab2_validation_reconcile": val_rec,
            "tab2_reconcile_input_hash": r_hash,
        }
        df_status = build_team_sync_readiness_table(snapshot, state=state)
        self.assertEqual(len(df_status), 2)

        row_a = df_status[df_status["Team Name"] == "TeamA"].iloc[0]
        row_b = df_status[df_status["Team Name"] == "TeamB"].iloc[0]
        self.assertEqual(row_a["Collection Status"], "Collected")
        self.assertEqual(row_a["Processing Status"], "Validated")
        self.assertEqual(row_a["Updated / Added Rows"], 1)
        self.assertEqual(row_a["Ready for Sync"], "Yes")

        self.assertEqual(row_b["Collection Status"], "Not Collected")
        self.assertEqual(row_b["Ready for Sync"], "No")


if __name__ == "__main__":
    unittest.main()
