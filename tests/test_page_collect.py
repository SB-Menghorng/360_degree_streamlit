"""Unit tests for Phase 3 selective team collection plan and merge."""

from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.formalize_dashboard import (
    collect_selected_teams_and_merge,
    plan_team_collection,
)


def _cached_df() -> pd.DataFrame:
    return pd.DataFrame([
        {"employee_user_id": "001", "evaluator_user_id": "002", "_source_team": "TeamA", "_source_spreadsheet_id": "sA", "_source_row_number": "2"},
        {"employee_user_id": "003", "evaluator_user_id": "004", "_source_team": "TeamB", "_source_spreadsheet_id": "sB", "_source_row_number": "2"},
    ])


class TestPageCollect(unittest.TestCase):
    def test_plan_reuse_avoids_fetching_cached_teams(self):
        registry = {"TeamA": {"spreadsheet_id": "sA"}, "TeamB": {"spreadsheet_id": "sB"}, "TeamC": {"spreadsheet_id": "sC"}}
        plan = plan_team_collection(
            registry=registry,
            df_existing_collected=_cached_df(),
            source_mode="reuse",
            scope_mode="all",
        )
        self.assertEqual(plan["teams_to_reuse"], ["TeamA", "TeamB"])
        self.assertEqual(plan["teams_to_fetch"], ["TeamC"])

    def test_plan_incomplete_only_scope_filters_target_teams(self):
        registry = {"TeamA": {"spreadsheet_id": "sA"}, "TeamB": {"spreadsheet_id": "sB"}}
        plan = plan_team_collection(
            registry=registry,
            df_existing_collected=_cached_df(),
            source_mode="recollect",
            scope_mode="incomplete_only",
            incomplete_teams={"TeamB"},
        )
        self.assertEqual(plan["teams_to_fetch"], ["TeamB"])
        self.assertEqual(plan["teams_to_reuse"], ["TeamA"])

    def test_partial_merge_preserves_reused_and_failed_teams(self):
        registry = {"TeamA": {"spreadsheet_id": "sA"}, "TeamB": {"spreadsheet_id": "sB"}}
        df_new_b = pd.DataFrame([
            {"employee_user_id": "003", "evaluator_user_id": "005", "_source_team": "TeamB", "_source_spreadsheet_id": "sB", "_source_row_number": "2"}
        ])
        with patch("src.formalize_dashboard.collect_teams_with_progress", return_value=(df_new_b, [])):
            merged, errs = collect_selected_teams_and_merge(
                gc=MagicMock(),
                registry=registry,
                df_existing_collected=_cached_df(),
                teams_to_fetch=["TeamB"],
                replace_all=False,
            )
        self.assertEqual(errs, [])
        self.assertEqual(len(merged), 2)
        self.assertEqual(set(merged["_source_team"]), {"TeamA", "TeamB"})
        row_b = merged[merged["_source_team"] == "TeamB"].iloc[0]
        self.assertEqual(row_b["evaluator_user_id"], "005")


if __name__ == "__main__":
    unittest.main()
