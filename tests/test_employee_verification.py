"""Unit tests for Phase 4 Accounting employee verification (Check -> Preview -> Update)."""

from pathlib import Path
import sys
import unittest

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.employee_verification import (
    STATUS_INCONSISTENT,
    STATUS_MATCHED,
    STATUS_OFFICIALLY_RESIGNED,
    STATUS_POTENTIALLY_RESIGNED,
    STATUS_UNMATCHED,
    apply_approved_employee_updates,
    build_employee_update_preview,
    check_employees_against_accounting,
)


def _users_df() -> pd.DataFrame:
    return pd.DataFrame([
        {"user_id": "001", "user_eng_name": "Alice", "team": "TeamA", "status": "working"},
        {"user_id": "002", "user_eng_name": "Bob", "team": "TeamA", "status": "working"},
        {"user_id": "003", "user_eng_name": "Cara", "team": "TeamB", "status": "working"},
        {"user_id": "004", "user_eng_name": "Dan", "team": "TeamB", "status": "working"},
    ])


class TestEmployeeVerification(unittest.TestCase):
    def test_distinguishes_matched_inconsistent_officially_resigned_potentially_resigned_unmatched(self):
        accounting = {
            "working_ids": {"001", "002", "003"},
            "records_by_id": {
                "001": {"name": "Alice", "team": "TeamA", "resign_date": ""},
                "002": {"name": "Bob", "team": "TeamC", "resign_date": ""},
                "003": {"name": "Cara", "team": "TeamB", "resign_date": "2026-11-30"},
            },
            "detected_columns": ["name", "team", "resign_date"],
            "source_file": "EmployeeList-2026.xlsx",
        }
        collected = pd.DataFrame([{"employee_user_id": "001", "evaluator_user_id": "999"}])

        res = check_employees_against_accounting(_users_df(), accounting, df_collected=collected)
        df_c = res["df_check"].set_index("user_id")

        self.assertEqual(df_c.loc["001", "verification_status"], STATUS_MATCHED)
        self.assertEqual(df_c.loc["002", "verification_status"], STATUS_INCONSISTENT)
        self.assertEqual(df_c.loc["003", "verification_status"], STATUS_OFFICIALLY_RESIGNED)
        self.assertEqual(df_c.loc["004", "verification_status"], STATUS_POTENTIALLY_RESIGNED)
        self.assertEqual(df_c.loc["999", "verification_status"], STATUS_UNMATCHED)

    def test_preview_and_apply_preserve_original_record_audit_and_enforce_admin(self):
        accounting = {
            "working_ids": {"001", "002"},
            "records_by_id": {
                "001": {"name": "Alice", "team": "TeamA", "resign_date": ""},
                "002": {"name": "Bob", "team": "TeamC", "resign_date": ""},
            },
        }
        df_u = _users_df()
        check_res = check_employees_against_accounting(df_u, accounting)

        # Without manual verification, POTENTIALLY_RESIGNED (004) is not auto-marked resigned
        preview_no_pot = build_employee_update_preview(
            df_u, check_res["df_check"], approved_user_ids=["002", "004"], mark_potentially_resigned=False
        )
        self.assertEqual(len(preview_no_pot["updates"]), 1)
        self.assertEqual(preview_no_pot["updates"][0]["user_id"], "002")

        with self.assertRaises(PermissionError):
            apply_approved_employee_updates("viewer", df_u, preview_no_pot)

        applied = apply_approved_employee_updates("admin", df_u, preview_no_pot)
        self.assertEqual(applied["applied_count"], 1)
        # Original backup untouched
        self.assertEqual(applied["original_users_backup"].loc[applied["original_users_backup"]["user_id"] == "002", "team"].iloc[0], "TeamA")
        # Updated users updated
        self.assertEqual(applied["df_updated_users"].loc[applied["df_updated_users"]["user_id"] == "002", "team"].iloc[0], "TeamC")
        self.assertEqual(len(applied["audit_log"]), 1)


if __name__ == "__main__":
    unittest.main()
