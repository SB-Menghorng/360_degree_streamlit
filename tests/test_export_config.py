"""Unit tests for Phase 5 Export destination config, Master-write block, and column validation."""

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.config import EXPORT_TARGET_SPREADSHEET_ID, FINAL_MASTER_EXPORT_COLUMNS, TARGET_SPREADSHEET_ID
from src.export_builder import assert_not_master_spreadsheet, validate_export_column_config
from src.formalize_dashboard import (
    execute_safe_target_export,
    prepare_configurable_export_preview,
)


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
        }
    ])


def _reconcile_res() -> dict:
    return {
        "df_updated_master": pd.DataFrame([
            {
                "employee_user_id": "001",
                "employee_name": "Alice",
                "employee_club": "ClubA",
                "employee_team": "TeamA",
                "evaluator_user_id": "002",
                "evaluator_name": "Bob",
                "evaluator_club": "ClubA",
                "evaluator_team": "TeamA",
                "relationship_type": "Peer",
                "strength": "1",
                "status": "ACTIVE",
                "year": "2026",
            }
        ])
    }


class TestExportConfigAndSafety(unittest.TestCase):
    def test_default_export_target_is_target_spreadsheet_not_master(self):
        self.assertEqual(EXPORT_TARGET_SPREADSHEET_ID, TARGET_SPREADSHEET_ID)

    def test_blocks_writes_to_master_spreadsheet(self):
        with self.assertRaises(PermissionError):
            assert_not_master_spreadsheet("master_sid_123", master_spreadsheet_id="master_sid_123")

        with self.assertRaises(PermissionError):
            prepare_configurable_export_preview(
                reconciliation_result=_reconcile_res(),
                df_standardized_users=_users_df(),
                target_spreadsheet_id="master_sid_123",
                worksheet_name="ExportTab",
                grid_rows=100,
                grid_cols=26,
                column_headers=list(FINAL_MASTER_EXPORT_COLUMNS),
                master_spreadsheet_id="master_sid_123",
            )

        with tempfile.TemporaryDirectory() as tmpdir:
            df_dummy = pd.DataFrame([["x"] * 14], columns=list(FINAL_MASTER_EXPORT_COLUMNS))
            with self.assertRaises(PermissionError):
                execute_safe_target_export(
                    role="admin",
                    confirmed=True,
                    gc=MagicMock(),
                    df_export=df_dummy,
                    target_spreadsheet_id="master_sid_123",
                    worksheet_name="ExportTab",
                    grid_rows=100,
                    grid_cols=26,
                    master_spreadsheet_id="master_sid_123",
                    export_dir=Path(tmpdir),
                )

    def test_column_validation_and_custom_header_mapping(self):
        with self.assertRaises(ValueError):
            validate_export_column_config(["Only", "Two"])
        with self.assertRaises(ValueError):
            validate_export_column_config(["Col"] * 13 + [""])

        custom_headers = [f"Custom_{i}" for i in range(1, 15)]
        prev = prepare_configurable_export_preview(
            reconciliation_result=_reconcile_res(),
            df_standardized_users=_users_df(),
            target_spreadsheet_id="safe_target_sid",
            worksheet_name="Export_2026",
            grid_rows=500,
            grid_cols=20,
            column_headers=custom_headers,
            master_spreadsheet_id="master_sid_123",
        )
        self.assertEqual(list(prev["df_export"].columns), custom_headers)
        self.assertEqual(len(prev["df_export"]), 1)

    def test_viewer_and_unconfirmed_export_blocked(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            df_dummy = pd.DataFrame([["x"] * 14], columns=list(FINAL_MASTER_EXPORT_COLUMNS))
            with self.assertRaises(PermissionError):
                execute_safe_target_export(
                    role="viewer",
                    confirmed=True,
                    gc=MagicMock(),
                    df_export=df_dummy,
                    target_spreadsheet_id="safe_target_sid",
                    worksheet_name="ExportTab",
                    grid_rows=100,
                    grid_cols=26,
                    master_spreadsheet_id="master_sid_123",
                    export_dir=Path(tmpdir),
                )
            with self.assertRaises(PermissionError):
                execute_safe_target_export(
                    role="admin",
                    confirmed=False,
                    gc=MagicMock(),
                    df_export=df_dummy,
                    target_spreadsheet_id="safe_target_sid",
                    worksheet_name="ExportTab",
                    grid_rows=100,
                    grid_cols=26,
                    master_spreadsheet_id="master_sid_123",
                    export_dir=Path(tmpdir),
                )


if __name__ == "__main__":
    unittest.main()
