"""Offline unit and AppTest coverage for Account Employees page (dual-source sync + CRUD)."""

from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import pandas as pd
from streamlit.testing.v1 import AppTest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.account_data import (
    build_source_preview_dataframe,
    compute_account_diff_summary,
    delete_account_employee_rows,
    detect_header_row_index,
    list_source_spreadsheet_worksheets,
    map_and_merge_account_dataframe,
    parse_pasted_employee_codes,
    sync_account_dataframe_to_google_sheet,
    sync_account_from_source_google_sheet,
    upsert_account_employee_row,
)
from src.config import FINAL_MASTER_SPREADSHEET_ID, REPORT_SPREADSHEET_ID


class _FakeSheetObj:
    def __init__(self, title: str, first_tab: str = "Employees"):
        self.title = title
        self._first_tab = first_tab

    def worksheets(self):
        return [type("_Ws", (), {"title": self._first_tab})()]


class _FakeGc:
    def __init__(self, sheets: dict[str, _FakeSheetObj]):
        self._sheets = sheets

    def open_by_key(self, sid: str) -> _FakeSheetObj:
        return self._sheets[sid]


def _sample_account_df() -> pd.DataFrame:
    return pd.DataFrame([
        {"Code": "KFP1-001", "Name (Eng)": "Alice", "Team": "Alpha"},
        {"Code": "KFP1-002", "Name (Eng)": "Bob", "Team": "Beta"},
    ])


def _app_render_account_viewer() -> None:
    from src.ui.page_account import render_account_page

    render_account_page(role="viewer")


def _app_render_account_admin_with_data(loaded_data: dict) -> None:
    import streamlit as st
    from src.ui.page_account import render_account_page

    st.session_state["account_page_data"] = loaded_data
    render_account_page(role="admin")


class TestAccountEmployeesPage(unittest.TestCase):
    def test_crud_helpers_and_diff_summary(self):
        df = _sample_account_df()

        # Create
        df_created, action = upsert_account_employee_row(
            df,
            {"Code": "kfp1-003", "Name (Eng)": "Charlie", "Team": "Gamma"},
        )
        self.assertEqual(action, "created")
        self.assertEqual(len(df_created), 3)
        self.assertEqual(df_created.iloc[2]["Code"], "KFP1-003")

        # Update existing
        df_updated, action2 = upsert_account_employee_row(
            df_created,
            {"Code": "KFP1-002", "Name (Eng)": "Robert", "Team": "Delta"},
        )
        self.assertEqual(action2, "updated")
        self.assertEqual(len(df_updated), 3)
        self.assertEqual(df_updated.loc[df_updated["Code"] == "KFP1-002", "Name (Eng)"].iloc[0], "Robert")

        # Invalid Code rejected
        with self.assertRaises(ValueError):
            upsert_account_employee_row(df, {"Code": "#REF!", "Name (Eng)": "Bad"})

        # Delete
        df_deleted, deleted_cnt = delete_account_employee_rows(df_updated, ["kfp1-002", "NONEXISTENT"])
        self.assertEqual(deleted_cnt, 1)
        self.assertEqual(df_deleted["Code"].tolist(), ["KFP1-001", "KFP1-003"])

        # Paste parser handles spaces, stray hyphen spaces, commas, newlines, and duplicates
        parsed = parse_pasted_employee_codes("G4B-1932 G4B- 1920, g4b-1932\nG4B-1829;\tG4B-1759")
        self.assertEqual(parsed, ["G4B-1932", "G4B-1920", "G4B-1829", "G4B-1759"])

        # Diff summary
        diff = compute_account_diff_summary({"KFP1-001", "KFP1-002"}, {"KFP1-002", "KFP1-003"})
        self.assertEqual(diff["added_ids"], ["KFP1-003"])
        self.assertEqual(diff["removed_ids"], ["KFP1-001"])
        self.assertEqual(diff["unchanged_count"], 1)

    def test_sync_dataframe_and_source_sheet_rbac_and_guards(self):
        df = _sample_account_df()
        master_id = FINAL_MASTER_SPREADSHEET_ID or "MASTER_SHEET_ID_999"
        report_id = REPORT_SPREADSHEET_ID or "REPORT_SHEET_ID_999"
        target_id = "ACCOUNT_TARGET_ID_12345"
        source_id = "ACCOUNT_SOURCE_ID_67890"
        gc = _FakeGc({target_id: _FakeSheetObj("Accounting Book", "WorkingList")})

        # Viewer denied
        with self.assertRaises(PermissionError):
            sync_account_dataframe_to_google_sheet(
                gc,
                df,
                spreadsheet_id=target_id,
                role="viewer",
                master_spreadsheet_id=master_id,
                report_spreadsheet_id=report_id,
            )

        # Master & Report sheets blocked
        with self.assertRaises(PermissionError):
            sync_account_dataframe_to_google_sheet(
                gc,
                df,
                spreadsheet_id=master_id,
                role="admin",
                master_spreadsheet_id=master_id,
                report_spreadsheet_id=report_id,
            )
        with self.assertRaises(PermissionError):
            sync_account_dataframe_to_google_sheet(
                gc,
                df,
                spreadsheet_id=report_id,
                role="admin",
                master_spreadsheet_id=master_id,
                report_spreadsheet_id=report_id,
            )

        # Successful DataFrame sync
        captured: list[tuple[str, int]] = []

        def _fake_replace(_sh, ws_title, df_in):
            captured.append((ws_title, len(df_in)))
            return {"rows_written": len(df_in)}

        with patch("src.formalize_dashboard.replace_worksheet_snapshot", side_effect=_fake_replace):
            res = sync_account_dataframe_to_google_sheet(
                gc,
                df,
                spreadsheet_id=target_id,
                role="admin",
                master_spreadsheet_id=master_id,
                report_spreadsheet_id=report_id,
            )
        self.assertEqual(res["status"], "synced")
        self.assertEqual(res["worksheet_name"], "WorkingList")
        self.assertEqual(res["rows_written"], 2)
        self.assertEqual(res["valid_employee_count"], 2)
        self.assertEqual(captured, [("WorkingList", 2)])

        # Sync from another Google Sheet
        fake_loaded = {
            "working_ids": {"KFP1-001", "KFP1-002"},
            "records_by_id": {},
            "detected_columns": ["name_eng", "team"],
            "df_table": df,
            "worksheet_name": "HR_Source",
            "source_file": f"Google Sheet: HR ({source_id})",
            "counts": {},
            "issues": [],
        }
        with (
            patch("src.account_data.load_account_employees_from_sheet", return_value=fake_loaded),
            patch("src.formalize_dashboard.replace_worksheet_snapshot", side_effect=_fake_replace),
        ):
            src_res = sync_account_from_source_google_sheet(
                gc,
                f"https://docs.google.com/spreadsheets/d/{source_id}/edit",
                source_worksheet="HR_Source",
                target_spreadsheet_id=target_id,
                role="admin",
                master_spreadsheet_id=master_id,
                report_spreadsheet_id=report_id,
            )
        self.assertEqual(src_res["source_spreadsheet_id"], source_id)
        self.assertEqual(src_res["source_worksheet"], "HR_Source")
        self.assertEqual(src_res["rows_written"], 2)

        # Read-only source tab listing allows reading tabs from FINAL_MASTER_SPREADSHEET_ID
        class _FakeResp:
            def raise_for_status(self):
                pass

            def json(self):
                return {"sheets": [{"properties": {"title": "List For System"}}, {"properties": {"title": "Employees"}}]}

        fake_read_gc = type(
            "_ReadGc",
            (),
            {"http_client": type("_Http", (), {"request": staticmethod(lambda *a, **k: _FakeResp())})()},
        )()
        self.assertEqual(
            list_source_spreadsheet_worksheets(fake_read_gc, master_id),
            ["List For System", "Employees"],
        )

    def test_multi_row_header_detection_column_mapping_and_upsert_merge(self):
        # Matches Master List layout: Row 1 = Khmer, Row 2 = English with merged Name (E & blank F)
        raw_values = [
            ["លេខ", "អត្តលេខកាត", "អត្តលេខ", "Grade", "ឈ្មោះ", ""],
            ["No", "FingerID", "Code", "Grade", "Name", ""],
            ["1", "216", "KFP1-001", "G1", "កោះ សិលាបូព៌ា", "Koh Silabopear"],
            ["2", "14", "KFP1-099", "G1", "យស វណ្ណិតា", "YOUS VANNITA"],
        ]
        self.assertEqual(detect_header_row_index(raw_values), 2)
        df_src = build_source_preview_dataframe(raw_values, header_row_1based=2)
        self.assertEqual(
            list(df_src.columns),
            ["A: No", "B: FingerID", "C: Code", "D: Grade", "E: Name", "F: (Col F)"],
        )

        df_existing = pd.DataFrame([
            {"Code": "KFP1-001", "Name (Kh)": "OLD KH", "Name (Eng)": "OLD ENG"},
            {"Code": "KFP1-002", "Name (Kh)": "KEEP KH", "Name (Eng)": "KEEP ENG"},
        ])
        mapping = {
            "Code": "C: Code",
            "Name (Kh)": "E: Name",
            "Name (Eng)": "F: (Col F)",
        }

        # Upsert mode: updates KFP1-001 name, adds KFP1-099, keeps KFP1-002 intact
        df_upserted, up_sum = map_and_merge_account_dataframe(
            df_src,
            mapping,
            df_existing=df_existing,
            merge_mode="upsert",
        )
        self.assertEqual(up_sum["updated_existing"], 1)
        self.assertEqual(up_sum["added_new"], 1)
        self.assertEqual(up_sum["removed"], 0)
        self.assertEqual(len(df_upserted), 3)
        self.assertEqual(
            df_upserted.loc[df_upserted["Code"] == "KFP1-001", "Name (Eng)"].iloc[0],
            "Koh Silabopear",
        )
        self.assertEqual(
            df_upserted.loc[df_upserted["Code"] == "KFP1-002", "Name (Eng)"].iloc[0],
            "KEEP ENG",
        )
        self.assertEqual(
            df_upserted.loc[df_upserted["Code"] == "KFP1-099", "Name (Eng)"].iloc[0],
            "YOUS VANNITA",
        )

        # Replace mode: removes KFP1-002
        df_replaced, rep_sum = map_and_merge_account_dataframe(
            df_src,
            mapping,
            df_existing=df_existing,
            merge_mode="replace",
        )
        self.assertEqual(rep_sum["removed"], 1)
        self.assertEqual(len(df_replaced), 2)

    def test_account_page_ui_viewer_readonly_and_admin_controls(self):
        with patch("src.ui.page_account.get_dashboard_setting", return_value="ACCOUNT_TARGET_ID_12345"):
            at_v = AppTest.from_function(_app_render_account_viewer, default_timeout=10).run()
            self.assertEqual(at_v.exception, [])
            self.assertTrue(any("Read-Only Mode" in info.value for info in at_v.info))
            self.assertEqual([b for b in at_v.button if b.key == "account_delete_btn"], [])

            loaded_data = {
                "working_ids": {"KFP1-001", "KFP1-002"},
                "records_by_id": {},
                "detected_columns": ["name_eng", "team"],
                "df_table": _sample_account_df(),
                "worksheet_name": "WorkingList",
                "source_file": "Google Sheet: Accounting",
                "counts": {"duplicate_count": 0, "malformed_count": 0},
                "issues": [],
            }
            at_a = AppTest.from_function(
                _app_render_account_admin_with_data,
                args=(loaded_data,),
                default_timeout=10,
            ).run()
            self.assertEqual(at_a.exception, [])
            self.assertTrue(any(b.key == "account_delete_btn" for b in at_a.button))
            self.assertTrue(any(b.key == "account_preview_src_sheet_btn" for b in at_a.button))

            # Pasting space-separated IDs matches existing KFP1-001 and warns on missing G4B-9999
            at_a.text_area(key="account_delete_paste_text").set_value("kfp1-001  KFP1- 002 G4B-9999").run()
            self.assertEqual(at_a.exception, [])
            self.assertTrue(any("Matched **2** pasted ID(s)" in s.value for s in at_a.success))
            self.assertTrue(any("G4B-9999" in w.value for w in at_a.warning))


if __name__ == "__main__":
    unittest.main()
