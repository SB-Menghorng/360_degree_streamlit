"""Offline unit and AppTest coverage for Overview Collect & Export Team Relationships."""

from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import gspread
import pandas as pd
from streamlit.testing.v1 import AppTest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.config import EVALUATION_COLUMNS, FINAL_MASTER_EXPORT_COLUMNS, FINAL_MASTER_SPREADSHEET_ID
from src.overview_collect_export import (
    _col_index_to_letter,
    collect_and_filter_team_relationships,
    find_missing_account_employees_in_export,
    parse_spreadsheet_id,
    write_relationships_to_google_sheet,
    write_relationships_to_master_a_to_n,
)


class _FakeWorksheet:
    def __init__(self, title: str, rows: int = 10, cols: int = 10):
        self.title = title
        self.row_count = rows
        self.col_count = cols
        self.cleared_ranges: list[list[str]] = []
        self.updates: list[tuple[str, list[list[str]], str]] = []
        self.resized_to: tuple[int, int] | None = None

    def resize(self, rows: int, cols: int) -> None:
        self.row_count = rows
        self.col_count = cols
        self.resized_to = (rows, cols)

    def batch_clear(self, ranges: list[str]) -> None:
        self.cleared_ranges.append(list(ranges))

    def update(self, values: list[list[str]], range_name: str, value_input_option: str = "USER_ENTERED") -> None:
        self.updates.append((range_name, values, value_input_option))


class _FakeSpreadsheet:
    def __init__(self, title: str, worksheets: dict[str, _FakeWorksheet] | None = None):
        self.title = title
        self._worksheets: dict[str, _FakeWorksheet] = dict(worksheets or {})

    def worksheet(self, name: str) -> _FakeWorksheet:
        if name not in self._worksheets:
            raise gspread.WorksheetNotFound(name)
        return self._worksheets[name]

    def add_worksheet(self, title: str, rows: int, cols: int) -> _FakeWorksheet:
        ws = _FakeWorksheet(title=title, rows=rows, cols=cols)
        self._worksheets[title] = ws
        return ws


class _FakeGspreadClient:
    def __init__(self, spreadsheets: dict[str, _FakeSpreadsheet]):
        self._spreadsheets = spreadsheets

    def open_by_key(self, key: str) -> _FakeSpreadsheet:
        return self._spreadsheets[key]


def _make_collected_df() -> pd.DataFrame:
    def _row(
        emp_id: str,
        eval_id: str,
        rel: str,
        year: str = "2026",
        rnd: str = "2",
        status: str = "ACTIVE",
        team: str = "Alpha",
        src_row: str = "2",
    ) -> dict[str, str]:
        row = {col: "" for col in EVALUATION_COLUMNS}
        row.update({
            "employee_user_id": emp_id,
            "employee_name": f"Emp {emp_id}",
            "evaluator_user_id": eval_id,
            "evaluator_name": f"Eval {eval_id}",
            "relationship_type": rel,
            "year": year,
            "status": status,
            "evaluation_round": rnd,
            "_source_team": team,
            "_source_spreadsheet_id": f"sid_{team}",
            "_source_row_number": src_row,
        })
        return row

    return pd.DataFrame([
        _row("KFP1-001", "KFP1-002", "Peer", src_row="2"),
        _row("KFP1-001", "KFP1-002", "peer", team="Beta", src_row="3"),  # duplicate 5-tuple across teams
        _row("KFP1-001", "KFP1-003", "Supervisor", src_row="4"),
        _row("KFP1-001", "KFP1-004", "Subordinate", src_row="5"),
        _row("KFP1-001", "KFP1-001", "Peer", src_row="6"),  # self-evaluation
        _row("KFP1-001", "KFP1-005", "Peer", status="INACTIVE", src_row="7"),  # inactive
        _row("KFP1-001", "KFP1-006", "Peer", year="2025", src_row="8"),  # other year
        _row("KFP1-001", "KFP1-007", "Peer", rnd="1", src_row="9"),  # other round
        _row("", "KFP1-008", "Peer", src_row="10"),  # invalid blank employee ID
    ])


def _app_render_collect_export_viewer() -> None:
    from src.ui.page_overview import render_overview_collect_export_panel

    render_overview_collect_export_panel(snapshot=None, role="viewer")


def _app_render_collect_export_admin_with_result(ce_result: dict, account_data: dict | None = None) -> None:
    import streamlit as st
    from src.ui.page_overview import render_overview_collect_export_panel

    st.session_state["overview_ce_result"] = ce_result
    if account_data is not None:
        st.session_state["overview_ce_account_data"] = account_data
    render_overview_collect_export_panel(snapshot=None, role="admin")


class TestOverviewCollectExport(unittest.TestCase):
    def test_parse_spreadsheet_id_and_col_letter(self):
        sid = "1AbCdEfGhIjKlMnOpQrStUvWxYz_12345"
        self.assertEqual(parse_spreadsheet_id(sid), sid)
        self.assertEqual(
            parse_spreadsheet_id(f"https://docs.google.com/spreadsheets/d/{sid}/edit#gid=0"),
            sid,
        )
        for bad in ("", "   ", "short", "https://example.com/not-a-sheet"):
            with self.assertRaises(ValueError):
                parse_spreadsheet_id(bad)

        self.assertEqual(_col_index_to_letter(1), "A")
        self.assertEqual(_col_index_to_letter(14), "N")
        self.assertEqual(_col_index_to_letter(26), "Z")
        self.assertEqual(_col_index_to_letter(27), "AA")

    def test_collect_and_filter_team_relationships(self):
        df_fake = _make_collected_df()
        fake_errors = [{"team_name": "Broken", "spreadsheet_id": "sid_bad", "error": "403"}]
        registry = {
            "Alpha": {"spreadsheet_id": "sid_Alpha"},
            "Beta": {"spreadsheet_id": "sid_Beta"},
            "Broken": {"spreadsheet_id": "sid_bad"},
        }

        profiles = {
            "KFP1-001": {
                "role": "Analyst",
                "unit": "Quality",
                "club": "Club A",
                "team": "Alpha",
                "user_eng_name": "Emp One",
            },
            "KFP1-002": {
                "role": "Officer",
                "unit": "Ops",
                "club": "Club B",
                "team": "Beta",
                "user_eng_name": "Peer Two",
            },
            "KFP1-003": {
                "role": "Manager",
                "unit": "Quality",
                "club": "Club A",
                "team": "Alpha",
                "user_eng_name": "Sup Three",
            },
        }
        with patch(
            "src.overview_collect_export.collect_teams_with_progress",
            return_value=(df_fake, fake_errors),
        ):
            res_all = collect_and_filter_team_relationships(
                gc=None,  # type: ignore[arg-type]
                registry=registry,
                evaluation_year="2026",
                evaluation_round="2",
                relationship_types=("Peer", "Supervisor", "Subordinate"),
                active_only=True,
                delay_seconds=0.0,
                team_member_profiles=profiles,
                fetch_profiles=False,
            )

        self.assertEqual(res_all["summary"]["teams_attempted"], 3)
        self.assertEqual(res_all["summary"]["teams_succeeded"], 2)
        self.assertEqual(res_all["summary"]["teams_failed"], 1)
        self.assertEqual(res_all["summary"]["clean_rows"], 3)
        self.assertEqual(res_all["summary"]["issue_rows"], 3)
        self.assertEqual(list(res_all["df_export"].columns), list(FINAL_MASTER_EXPORT_COLUMNS))
        self.assertEqual(res_all["df_export"].shape[1], 14)
        self.assertIn("Club\u200b of Peer", list(res_all["df_export"].columns))
        first_row = res_all["df_export"].iloc[0]
        self.assertEqual(first_row["ID"], "KFP1-001")
        self.assertEqual(first_row["Name"], "Emp One")
        self.assertEqual(first_row["Position"], "Analyst")
        self.assertEqual(first_row["Unit"], "Quality")
        self.assertEqual(first_row["Club"], "Club A")
        self.assertEqual(first_row["Team"], "Alpha")
        self.assertEqual(first_row["ID Supervisor"], "KFP1-003")
        self.assertEqual(first_row["Supervisor's name"], "Sup Three")
        self.assertEqual(first_row["ID Peer"], "KFP1-002")
        self.assertEqual(first_row["Name 's Peer"], "Peer Two")
        self.assertEqual(first_row["Club\u200b of Peer"], "Club B")
        self.assertEqual(first_row["Team of Peer"], "Beta")
        self.assertEqual(list(res_all["df_relationships"].columns), list(EVALUATION_COLUMNS))
        self.assertEqual(
            res_all["summary"]["relationship_counts"],
            {"Peer": 1, "Supervisor": 1, "Subordinate": 1},
        )
        self.assertEqual(
            set(res_all["df_issues"]["Issue Type"]),
            {"DUPLICATE_RELATIONSHIP", "SELF_EVALUATION", "INVALID_EMPLOYEE"},
        )

        # Peer-only filter still resolves ID Supervisor & Supervisor's name from active-cycle Supervisor rows
        with patch(
            "src.overview_collect_export.collect_teams_with_progress",
            return_value=(df_fake, []),
        ):
            res_peer = collect_and_filter_team_relationships(
                gc=None,  # type: ignore[arg-type]
                registry={"Alpha": {"spreadsheet_id": "sid_Alpha"}},
                evaluation_year="2026",
                evaluation_round="2",
                relationship_types=("Peer",),
                active_only=True,
                delay_seconds=0.0,
                team_member_profiles=profiles,
                fetch_profiles=False,
            )
        self.assertEqual(res_peer["summary"]["clean_rows"], 1)
        self.assertEqual(res_peer["df_relationships"]["relationship_type"].tolist(), ["Peer"])
        self.assertEqual(res_peer["df_export"].iloc[0]["ID Supervisor"], "KFP1-003")
        self.assertEqual(res_peer["df_export"].iloc[0]["Supervisor's name"], "Sup Three")

    def test_write_relationships_blocks_master_and_writes_existing_or_new_tab(self):
        df_export = pd.DataFrame(
            [[f"v_{i}" for i in range(len(FINAL_MASTER_EXPORT_COLUMNS))]],
            columns=list(FINAL_MASTER_EXPORT_COLUMNS),
        )
        master_id = FINAL_MASTER_SPREADSHEET_ID or "MASTER_TEST_ID_12345"
        fake_gc = _FakeGspreadClient({
            "TARGET_SHEET_ID_12345": _FakeSpreadsheet(
                "Target Book",
                worksheets={"existing_tab": _FakeWorksheet("existing_tab", rows=1, cols=2)},
            )
        })

        with self.assertRaises(PermissionError):
            write_relationships_to_google_sheet(
                fake_gc,  # type: ignore[arg-type]
                df_export,
                spreadsheet_id_or_url=master_id,
                worksheet_name="any_tab",
                master_spreadsheet_id=master_id,
            )

        # Existing tab (triggers resize + clear + header + data write)
        res_existing = write_relationships_to_google_sheet(
            fake_gc,  # type: ignore[arg-type]
            df_export,
            spreadsheet_id_or_url="https://docs.google.com/spreadsheets/d/TARGET_SHEET_ID_12345/edit",
            worksheet_name="existing_tab",
            master_spreadsheet_id=master_id,
        )
        ws_existing = fake_gc.open_by_key("TARGET_SHEET_ID_12345").worksheet("existing_tab")
        self.assertEqual(res_existing["rows_written"], 1)
        self.assertEqual(res_existing["columns_written"], 14)
        self.assertIsNotNone(ws_existing.resized_to)
        self.assertTrue(len(ws_existing.cleared_ranges) == 1)
        self.assertEqual(len(ws_existing.updates), 2)
        self.assertEqual(ws_existing.updates[0][0], "A1:N1")
        self.assertEqual(ws_existing.updates[0][1], [list(FINAL_MASTER_EXPORT_COLUMNS)])
        self.assertEqual(ws_existing.updates[1][0], "A2:N2")

        # Newly created tab
        res_new = write_relationships_to_google_sheet(
            fake_gc,  # type: ignore[arg-type]
            df_export,
            spreadsheet_id_or_url="TARGET_SHEET_ID_12345",
            worksheet_name="new_export_tab",
            master_spreadsheet_id=master_id,
        )
        self.assertEqual(res_new["worksheet_name"], "new_export_tab")
        ws_new = fake_gc.open_by_key("TARGET_SHEET_ID_12345").worksheet("new_export_tab")
        self.assertEqual(len(ws_new.updates), 2)

    def test_write_relationships_to_master_a_to_n_clears_and_writes_only_a2_to_n(self):
        class _FakeMasterWs(_FakeWorksheet):
            def __init__(self, title: str, ws_id: int, headers: list[str]):
                super().__init__(title=title, rows=5, cols=26)
                self.id = ws_id
                self._headers = headers

            def get(self, rng: str, **_kwargs):
                if rng == "A1:N1":
                    return [self._headers]
                return []

            def add_rows(self, n: int) -> None:
                self.row_count += n

        class _FakeMasterBook(_FakeSpreadsheet):
            def get_worksheet_by_id(self, gid: int):
                for ws in self._worksheets.values():
                    if getattr(ws, "id", None) == gid:
                        return ws
                return None

        master_id = FINAL_MASTER_SPREADSHEET_ID or "MASTER_TEST_ID_12345"
        ws_master = _FakeMasterWs("list Name 360-Degree V2 Jan", 1255188154, list(FINAL_MASTER_EXPORT_COLUMNS))
        fake_gc = _FakeGspreadClient({
            master_id: _FakeMasterBook("List Name 360 Evaluation", {"list Name 360-Degree V2 Jan": ws_master})
        })
        df_export = pd.DataFrame(
            [[f"v_{i}" for i in range(14)]],
            columns=list(FINAL_MASTER_EXPORT_COLUMNS),
        )

        with patch("src.export_builder.time.sleep"):
            res = write_relationships_to_master_a_to_n(
                fake_gc,  # type: ignore[arg-type]
                df_export,
                spreadsheet_id=master_id,
                worksheet_gid=1255188154,
            )

        self.assertEqual(res["mode"], "master_a2_to_n")
        self.assertEqual(res["rows_written"], 1)
        self.assertEqual(res["columns_written"], 14)
        # Strictly A2:N cleared and A2:N2 written — row 1 headers and O:Z untouched
        self.assertEqual(ws_master.cleared_ranges, [["A2:N5"]])
        self.assertEqual(len(ws_master.updates), 1)
        self.assertEqual(ws_master.updates[0][0], "A2:N2")

    def test_viewer_sees_readonly_notice_without_collect_button(self):
        at = AppTest.from_function(_app_render_collect_export_viewer, default_timeout=10).run()
        self.assertEqual(at.exception, [])
        self.assertTrue(any("Read-Only Mode" in info.value for info in at.info))
        self.assertEqual([b for b in at.button if b.key == "overview_ce_collect_btn"], [])

    def test_admin_search_filters_clean_preview_and_raw_occurrences(self):
        df_fake = _make_collected_df()
        with patch(
            "src.overview_collect_export.collect_teams_with_progress",
            return_value=(df_fake, []),
        ):
            ce_result = collect_and_filter_team_relationships(
                gc=None,  # type: ignore[arg-type]
                registry={"Alpha": {"spreadsheet_id": "sid_Alpha"}, "Beta": {"spreadsheet_id": "sid_Beta"}},
                evaluation_year="2026",
                evaluation_round="2",
                relationship_types=("Peer", "Supervisor", "Subordinate"),
                active_only=True,
                delay_seconds=0.0,
                fetch_profiles=False,
            )

        account_data = {
            "working_ids": {"KFP1-001", "KFP1-999"},
            "records_by_id": {
                "KFP1-001": {"name_eng": "Emp One", "team": "Alpha"},
                "KFP1-999": {"name_eng": "Missing Person", "team": "Laboratory"},
            },
            "df_table": pd.DataFrame([
                {"Code": "KFP1-001", "Name (Eng)": "Emp One", "Team": "Alpha"},
                {"Code": "KFP1-999", "Name (Eng)": "Missing Person", "Team": "Laboratory"},
            ]),
        }
        # Pure helper verification
        df_miss = find_missing_account_employees_in_export(
            ce_result["df_export"],
            account_data["working_ids"],
            account_records_by_id=account_data["records_by_id"],
            df_account_table=account_data["df_table"],
        )
        self.assertEqual(df_miss["Code"].tolist(), ["KFP1-999"])
        self.assertEqual(df_miss["Team"].tolist(), ["Laboratory"])

        at = AppTest.from_function(
            _app_render_collect_export_admin_with_result,
            args=(ce_result, account_data),
            default_timeout=10,
        ).run()
        self.assertEqual(at.exception, [])
        self.assertTrue(
            any(m.label == "Missing from Export (Account)" and m.value == "1" for m in at.metric)
        )
        at.text_input(key="overview_ce_missing_acc_search").set_value("KFP1-999").run()
        self.assertEqual(at.exception, [])
        self.assertTrue(any("KFP1-999" in c.value for c in at.caption))

        # 1. Select duplicate pair via 1-click dropdown (handles 'Peer' vs 'peer' normalization)
        at.selectbox(key="overview_ce_dup_pair_select").set_value("KFP1-001 -> KFP1-002 (Peer)").run()
        self.assertEqual(at.exception, [])
        self.assertTrue(
            any("All Raw Occurrences Matching `KFP1-001 -> KFP1-002 (Peer)`" in m.value for m in at.markdown)
        )
        raw_df = at.dataframe[-1].value
        self.assertEqual(len(raw_df), 2)
        self.assertEqual(set(raw_df["_source_team"]), {"Alpha", "Beta"})
        self.assertEqual(set(raw_df["_source_row_number"]), {"2", "3"})

        # 2. Reset dropdown and test manual Employee ID + Evaluator ID pair filter (AND logic)
        at.selectbox(key="overview_ce_dup_pair_select").set_value("(None — filter manually below)").run()
        at.text_input(key="overview_ce_search_emp").set_value("KFP1-001").run()
        at.text_input(key="overview_ce_search_eval").set_value("KFP1-003").run()
        self.assertEqual(at.exception, [])
        raw_pair_df = at.dataframe[-1].value
        self.assertEqual(len(raw_pair_df), 1)
        self.assertEqual(raw_pair_df.iloc[0]["evaluator_user_id"], "KFP1-003")

        # 3. Issues filter box filters to DUPLICATE_RELATIONSHIP for KFP1-002
        at.text_input(key="overview_ce_issues_search").set_value("KFP1-002").run()
        self.assertEqual(at.exception, [])
        issues_df = next(d.value for d in at.dataframe if "Issue Type" in d.value.columns)
        self.assertEqual(len(issues_df), 1)
        self.assertEqual(issues_df.iloc[0]["Issue Type"], "DUPLICATE_RELATIONSHIP")


if __name__ == "__main__":
    unittest.main()
