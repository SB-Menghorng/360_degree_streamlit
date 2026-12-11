"""Offline unit tests for src/team_excel_sync.py (synthetic data & fake Sheets only)."""

from __future__ import annotations

from pathlib import Path
import re
import tempfile
import unittest
from urllib.parse import unquote
import zipfile

from src.config import FINAL_MASTER_SPREADSHEET_ID, REPORT_SPREADSHEET_ID
from src.monitoring_dashboard import SnapshotPersistenceError, TeamRescanError
from src.team_excel_sync import (
    apply_team_excel_sync,
    col_num_to_letter,
    detect_excel_layout,
    distribute_supervisors_fairly,
    execute_team_excel_sync_with_rescan,
    list_xlsx_sheet_names,
    parse_team_excel_relationships,
    preview_team_excel_sync,
    read_xlsx_sheet_rows,
)


def _col_letter(idx_0based: int) -> str:
    return col_num_to_letter(idx_0based + 1)


def _write_synthetic_xlsx(path: Path, sheets: dict[str, list[list[str]]]) -> None:
    """Create a minimal valid `.xlsx` archive with inline strings (no openpyxl needed)."""
    with zipfile.ZipFile(path, "w") as zf:
        wb_sheets_xml = []
        rels_xml = []
        for idx, (sheet_name, rows) in enumerate(sheets.items(), start=1):
            wb_sheets_xml.append(
                f'<sheet name="{sheet_name}" sheetId="{idx}" r:id="rId{idx}"/>'
            )
            rels_xml.append(
                f'<Relationship Id="rId{idx}" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
                f'Target="worksheets/sheet{idx}.xml"/>'
            )
            row_xml_parts = []
            for r_num, row in enumerate(rows, start=1):
                cells_xml = []
                for c_idx, val in enumerate(row):
                    if val == "":
                        continue
                    ref = f"{_col_letter(c_idx)}{r_num}"
                    escaped = (
                        str(val)
                        .replace("&", "&amp;")
                        .replace("<", "&lt;")
                        .replace(">", "&gt;")
                    )
                    cells_xml.append(
                        f'<c r="{ref}" t="inlineStr"><is><t>{escaped}</t></is></c>'
                    )
                row_xml_parts.append(f'<row r="{r_num}">{"".join(cells_xml)}</row>')
            ws_xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f'<sheetData>{"".join(row_xml_parts)}</sheetData>'
                "</worksheet>"
            )
            zf.writestr(f"xl/worksheets/sheet{idx}.xml", ws_xml)

        wb_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets>{"".join(wb_sheets_xml)}</sheets>'
            "</workbook>"
        )
        wb_rels = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'{"".join(rels_xml)}'
            "</Relationships>"
        )
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)


def _a1_to_rc(cell_ref: str) -> tuple[int, int]:
    m = re.match(r"^([A-Z]+)(\d+)$", cell_ref.strip().upper())
    if not m:
        raise ValueError(f"Bad cell ref: {cell_ref}")
    col_str, row_str = m.groups()
    col_idx = 0
    for ch in col_str:
        col_idx = col_idx * 26 + (ord(ch) - ord("A") + 1)
    return int(row_str) - 1, col_idx - 1


class _FakeWorksheet:
    def __init__(
        self,
        sheet_id: int,
        title: str,
        display_rows: list[list[str]],
        formula_rows: list[list[str]] | None = None,
        row_count: int = 100,
    ):
        self.id = sheet_id
        self.title = title
        self._display = [list(r) for r in display_rows]
        self._formulas = [list(r) for r in (formula_rows if formula_rows is not None else display_rows)]
        self.row_count = row_count
        self.added_rows = 0

    def _ensure(self, r: int, c: int) -> None:
        while len(self._display) <= r:
            self._display.append([])
        while len(self._formulas) <= r:
            self._formulas.append([])
        while len(self._display[r]) <= c:
            self._display[r].append("")
        while len(self._formulas[r]) <= c:
            self._formulas[r].append("")

    def add_rows(self, count: int) -> None:
        self.row_count += int(count)
        self.added_rows += int(count)

    def get_all_values(self, value_render_option: str = "FORMATTED_VALUE") -> list[list[str]]:
        src = self._formulas if value_render_option == "FORMULA" else self._display
        return [list(r) for r in src]

    def row_values(self, row_num: int) -> list[str]:
        idx = row_num - 1
        return list(self._display[idx]) if 0 <= idx < len(self._display) else []

    def col_values(self, col_num: int) -> list[str]:
        c_idx = col_num - 1
        vals = [r[c_idx] if c_idx < len(r) else "" for r in self._display]
        while vals and vals[-1] == "":
            vals.pop()
        return vals

    def update(self, range_name: str, values: list[list[str]], value_input_option: str = "USER_ENTERED") -> None:
        start_ref = range_name.split(":")[0]
        r0, c0 = _a1_to_rc(start_ref)
        for dr, row in enumerate(values):
            for dc, val in enumerate(row):
                self._ensure(r0 + dr, c0 + dc)
                self._display[r0 + dr][c0 + dc] = str(val)
                self._formulas[r0 + dr][c0 + dc] = str(val)

    def batch_update(self, updates: list[dict], value_input_option: str = "USER_ENTERED") -> None:
        for upd in updates:
            self.update(upd["range"], upd["values"], value_input_option=value_input_option)

    def batch_clear(self, ranges: list[str]) -> None:
        for rng in ranges:
            r0, c0 = _a1_to_rc(rng.split(":")[0])
            self._ensure(r0, c0)
            self._display[r0][c0] = ""
            self._formulas[r0][c0] = ""


class _FakeSpreadsheet:
    def __init__(self, sid: str, tabs: dict[str, _FakeWorksheet]):
        self.id = sid
        self._tabs = tabs

    def worksheet(self, name: str) -> _FakeWorksheet:
        return self._tabs[name]

    def batch_update(self, body: dict) -> None:
        for req in body.get("requests", []):
            if "deleteDimension" in req:
                rng = req["deleteDimension"]["range"]
                gid = rng["sheetId"]
                start = rng["startIndex"]
                end = rng["endIndex"]
                for ws in self._tabs.values():
                    if ws.id == gid:
                        del ws._display[start:end]
                        del ws._formulas[start:end]
                        break


class _FakeHttpResponse:
    def __init__(self, payload: dict):
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


class _FakeHttpClient:
    def __init__(self, spreadsheets: dict[str, _FakeSpreadsheet]):
        self._spreadsheets = spreadsheets

    def request(self, method: str, url: str, **kwargs) -> _FakeHttpResponse:
        m = re.search(r"/spreadsheets/([^/?]+)", url)
        sid = m.group(1) if m else ""
        sp = self._spreadsheets[sid]
        if "values:batchGet" in url:
            ranges = kwargs.get("params", {}).get("ranges") or re.findall(r"ranges=([^&]+)", url)
            value_ranges = []
            for rng in ranges:
                decoded = unquote(rng)
                tab = decoded.split("!")[0].strip("'")
                ws = sp.worksheet(tab)
                value_ranges.append({"range": decoded, "values": ws.get_all_values()})
            return _FakeHttpResponse({"valueRanges": value_ranges})
        if "/values/" in url:
            tab = unquote(url.split("/values/")[-1].split("?")[0]).split("!")[0].strip("'")
            return _FakeHttpResponse({"values": sp.worksheet(tab).get_all_values()})
        return _FakeHttpResponse({
            "properties": {"title": sid},
            "sheets": [
                {"properties": {"sheetId": ws.id, "title": ws.title}}
                for ws in sp._tabs.values()
            ],
        })


class _FakeGspreadClient:
    def __init__(self, spreadsheets: dict[str, _FakeSpreadsheet]):
        self._spreadsheets = spreadsheets
        self.http_client = _FakeHttpClient(spreadsheets)

    def open_by_key(self, sid: str) -> _FakeSpreadsheet:
        return self._spreadsheets[sid]


class TestTeamExcelSync(unittest.TestCase):
    def test_detect_excel_layout_shifted_headers_and_columns(self):
        rows = [
            ["Banner Title"],
            ["Extra Meta"],
            ["Team X", "Count", "50"],
            ["", "No", "Emp ID", "Emp Name", "Sup ID", "Direct Supervisor", "Sub ID", "Team member", "Peer ID", "Colleague"],
            ["", "1", "E001", "Emp One", "S001", "Sup One", "E002", "Emp Two", "E003", "Emp Three"],
        ]
        layout = detect_excel_layout(rows)
        self.assertEqual(layout["header_row_idx"], 3)
        self.assertEqual(layout["data_start_row"], 4)
        self.assertEqual(layout["emp_id_col"], 2)
        self.assertEqual(layout["sup_id_col"], 4)
        self.assertEqual(layout["sup_name_col"], 5)
        self.assertEqual(layout["sub_id_col"], 6)
        self.assertEqual(layout["peer_id_col"], 8)

    def test_parse_filters_non_working_and_extracts_supervisor_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            xlsx_path = Path(tmp) / "Team_Export.xlsx"
            _write_synthetic_xlsx(
                xlsx_path,
                {
                    "Team Alpha ": [
                        ["Team Alpha"],
                        ["Staff", "3"],
                        ["No", "ID", "Name", "ID", "Direct Supervisor", "ID", "Team member", "ID", "Colleague"],
                        ["1", "KFP1-001", "Emp 1", "SUP-01", "Supervisor One", "KFP1-002", "Emp 2", "KFP1-003", "Emp 3"],
                        ["", "#N/A", "", "SUP-02", "Supervisor Two", "#N/A", "", "RESIGN-99", "Left Emp"],
                        ["2", "RESIGN-99", "Left Emp", "SUP-01", "Supervisor One", "#N/A", "", "KFP1-001", "Emp 1"],
                    ]
                },
            )
            self.assertEqual(list_xlsx_sheet_names(xlsx_path), ["Team Alpha "])
            raw_rows = read_xlsx_sheet_rows(xlsx_path, "team alpha")
            working = {"KFP1-001", "KFP1-002", "KFP1-003", "SUP-01", "SUP-02"}
            parsed = parse_team_excel_relationships(raw_rows, working)

            self.assertEqual(parsed["excel_member_ids"], ["KFP1-001"])
            self.assertEqual(parsed["not_working_members"], ["RESIGN-99"])
            self.assertEqual(parsed["not_working_rels_count"], 1)
            self.assertEqual(parsed["excel_sup_candidates_by_emp"], {"KFP1-001": ["SUP-01", "SUP-02"]})
            self.assertEqual(parsed["excel_sup_name_by_id"], {"SUP-01": "Supervisor One", "SUP-02": "Supervisor Two"})

    def test_distribute_supervisors_fairly_balances_overloaded_supervisor(self):
        # SUP-01 already has 25 fixed subordinates; SUP-02 has 0 fixed subordinates.
        # 30 multi-supervisor employees are eligible for both [SUP-01, SUP-02].
        cands: dict[str, list[str]] = {}
        for i in range(1, 26):
            cands[f"FIX-{i:03d}"] = ["SUP-01"]
        for i in range(1, 31):
            cands[f"MUL-{i:03d}"] = ["SUP-01", "SUP-02"]

        dist = distribute_supervisors_fairly(
            cands,
            rebalance_existing_multi_sup=True,
            balance_weight_power=2.0,
            random_seed=42,
        )
        # Eligibility preserved for every employee
        for uid, eligible in cands.items():
            self.assertIn(dist["excel_sup_by_emp"][uid], eligible)
        # SUP-02 must receive the majority of the 30 shared subordinates to balance load
        self.assertGreater(dist["assigned_multi_load"].get("SUP-02", 0), 20)
        self.assertLess(
            abs(dist["sup_load"]["SUP-01"] - dist["sup_load"]["SUP-02"]),
            10,
        )

    def test_apply_rejects_protected_system_spreadsheets_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            xlsx_path = Path(tmp) / "Club_Export.xlsx"
            _write_synthetic_xlsx(
                xlsx_path,
                {
                    "Team Beta": [
                        ["Team Beta"],
                        ["Staff", "2"],
                        ["No", "ID", "Name", "ID", "Direct Supervisor", "ID", "Team member", "ID", "Colleague"],
                        ["1", "KFP1-001", "Emp 1", "SUP-02", "Sup Two", "#N/A", "", "KFP1-002", "Emp 2"],
                        ["2", "KFP1-002", "Emp 2", "SUP-01", "Sup One", "#N/A", "", "KFP1-001", "Emp 1"],
                    ]
                },
            )

            ws_user = _FakeWorksheet(
                1,
                "user",
                [
                    ["user_id", "user_kh_name", "user_eng_name", "user_supervisor_id", "supervisor_name"],
                    ["KFP1-001", "K1", "Emp One", "SUP-01", "Sup One (S1)"],
                    ["KFP1-002", "K2", "Emp Two", "", ""],
                    ["SUP-01", "S1", "Sup One", "", ""],
                    ["SUP-02", "S2", "Sup Two", "", ""],
                ],
            )
            ws_tm = _FakeWorksheet(
                2,
                "team_member",
                [
                    ["user_id", "user_kh_name", "user_eng_name", "user_supervisor_id", "supervisor_name", "role", "club", "team", "unit", "status"],
                    ["KFP1-001", "K1", "Emp One", "SUP-01", "Sup One", "#REF!", "", "", "", "working"],
                ],
                formula_rows=[
                    ["user_id", "user_kh_name", "user_eng_name", "user_supervisor_id", "supervisor_name", "role", "club", "team", "unit", "status"],
                    ["KFP1-001", "=VLOOKUP(A2,user!A:E,2,FALSE)", "=VLOOKUP(A2,user!A:E,3,FALSE)", "=VLOOKUP(A2,user!A:E,4,FALSE)", "=VLOOKUP(A2,user!A:E,5,FALSE)", "=VLOOKUP(A2,user!A:J,{6,7,8,9,10},FALSE)", "", "", "", "working"],
                ],
                row_count=2,  # Forces grid auto-resize when KFP1-002 is appended!
            )
            ws_me = _FakeWorksheet(
                3,
                "master_evaluations",
                [
                    ["employee_user_id", "employee_name", "employee_club", "employee_team", "evaluator_user_id", "evaluator_name", "evaluator_club", "evaluator_team", "relationship_type", "strength", "status", "year", "round"],
                    ["KFP1-001", "Emp One", "C1", "Team Beta", "SUP-01", "Sup One", "C1", "Team Beta", "Supervisor", "", "Active", "2026", "2"],
                ],
                formula_rows=[
                    ["employee_user_id", "employee_name", "employee_club", "employee_team", "evaluator_user_id", "evaluator_name", "evaluator_club", "evaluator_team", "relationship_type", "strength", "status", "year", "round"],
                    ["KFP1-001", "=VLOOKUP(A2,user!A:E,3,FALSE)", "=VLOOKUP(A2,user!A:J,7,FALSE)", "=VLOOKUP(A2,user!A:J,8,FALSE)", "SUP-01", "=VLOOKUP(E2,user!A:E,3,FALSE)", "=VLOOKUP(E2,user!A:J,7,FALSE)", "=VLOOKUP(E2,user!A:J,8,FALSE)", "Supervisor", "", "Active", "2026", "2"],
                ],
                row_count=2,
            )

            sid = "FAKE_TEAM_BETA_SID"
            gc = _FakeGspreadClient({sid: _FakeSpreadsheet(sid, {"user": ws_user, "team_member": ws_tm, "master_evaluations": ws_me})})
            fake_acc = {"source_file": "EmployeeList-test.xlsx", "working_ids": {"KFP1-001", "KFP1-002", "SUP-01", "SUP-02"}}

            preview = preview_team_excel_sync(
                gc,
                excel_sheet_name="Team Beta",
                target_team_name="Team Beta",
                target_spreadsheet_id=sid,
                excel_file_path=xlsx_path,
                account_info=fake_acc,
                evaluation_year="2026",
                evaluation_round="2",
            )

            # Dry run makes no writes
            dry = apply_team_excel_sync(gc, preview, approve_excel_sync=False)
            self.assertEqual(dry["status"], "DRY_RUN")
            self.assertEqual(ws_tm.added_rows, 0)

            # Protected system spreadsheets must be rejected
            for protected_sid in (FINAL_MASTER_SPREADSHEET_ID, REPORT_SPREADSHEET_ID):
                bad_preview = dict(preview, target_spreadsheet_id=protected_sid)
                with self.assertRaises(PermissionError):
                    apply_team_excel_sync(gc, bad_preview, approve_excel_sync=True)

            # Apply #1
            res1 = apply_team_excel_sync(gc, preview, approve_excel_sync=True, remove_extra_supervisors=True)
            self.assertEqual(res1["status"], "APPLIED")
            self.assertEqual(res1["tm_ids_added"], 1)
            self.assertGreater(ws_tm.added_rows, 0)
            self.assertEqual(res1["tm_spill_cleared"], ["J2"])
            self.assertGreater(res1["tm_formulas_repaired"], 0)
            self.assertEqual(res1["me_extra_sup_deleted"], 1)
            self.assertEqual(res1["me_rels_added"], 4)  # 2 Supervisors + 2 Peers
            self.assertGreater(res1["me_formulas_repaired"], 0)
            # Verify formula copied with adjusted row numbers on newly appended master_evaluations rows
            self.assertTrue(ws_me._formulas[1][5].startswith("=VLOOKUP(E2"))
            self.assertTrue(ws_me._formulas[2][5].startswith("=VLOOKUP(E3"))

            # Apply #2 (Idempotency check — even without re-running preview!)
            res2 = apply_team_excel_sync(gc, preview, approve_excel_sync=True, remove_extra_supervisors=True)
            self.assertEqual(res2["tm_ids_added"], 0)
            self.assertEqual(res2["me_rels_added"], 0)
            self.assertEqual(res2["me_extra_sup_deleted"], 0)

    def test_in_memory_bytes_preview_and_rbac_rescan_outcomes(self):
        with tempfile.TemporaryDirectory() as tmp:
            xlsx_path = Path(tmp) / "Uploaded.xlsx"
            _write_synthetic_xlsx(
                xlsx_path,
                {
                    "Team Gamma": [
                        ["Team Gamma"],
                        ["Staff", "1"],
                        ["No", "ID", "Name", "ID", "Direct Supervisor", "ID", "Team member", "ID", "Colleague"],
                        ["1", "KFP1-010", "Emp 10", "SUP-10", "Sup Ten", "#N/A", "", "KFP1-011", "Emp 11"],
                    ]
                },
            )
            xlsx_bytes = xlsx_path.read_bytes()

        ws_user = _FakeWorksheet(1, "user", [["user_id", "user_supervisor_id"], ["KFP1-010", ""], ["SUP-10", ""]])
        ws_tm = _FakeWorksheet(2, "team_member", [["user_id", "user_supervisor_id"]])
        ws_me = _FakeWorksheet(
            3,
            "master_evaluations",
            [["employee_user_id", "employee_name", "employee_club", "employee_team", "evaluator_user_id", "evaluator_name", "evaluator_club", "evaluator_team", "relationship_type", "strength", "status", "year", "round"]],
        )
        sid = "FAKE_GAMMA_SID"
        gc = _FakeGspreadClient({sid: _FakeSpreadsheet(sid, {"user": ws_user, "team_member": ws_tm, "master_evaluations": ws_me})})
        fake_acc = {"source_file": "EmployeeList-test.xlsx", "working_ids": {"KFP1-010", "KFP1-011", "SUP-10"}}

        preview = preview_team_excel_sync(
            gc,
            excel_sheet_name="Team Gamma",
            target_team_name="Team Gamma",
            target_spreadsheet_id=sid,
            excel_bytes=xlsx_bytes,
            excel_filename="Uploaded.xlsx",
            account_info=fake_acc,
        )
        self.assertEqual(preview["excel_member_ids"], ["KFP1-010"])
        self.assertEqual(preview["excel_sup_by_emp"], {"KFP1-010": "SUP-10"})

        # Viewer must be rejected
        with self.assertRaises(PermissionError):
            execute_team_excel_sync_with_rescan("viewer", gc, preview, snapshot={"reports": {}})

        # Happy path with rescan + verification state
        res_ok = execute_team_excel_sync_with_rescan(
            "admin",
            gc,
            preview,
            snapshot={"reports": {}},
            rescan_fn=lambda **kw: {"snapshot": {"rescanned": True}},
        )
        self.assertEqual(res_ok["status"], "synced_and_refreshed")
        self.assertEqual(res_ok["snapshot"], {"rescanned": True})
        self.assertTrue(res_ok["verification"]["verified_clean"])
        self.assertEqual(res_ok["verification"]["tm_ref_errors"], 0)
        self.assertEqual(res_ok["verification"]["remaining_missing_rels"], 0)

        # Persistence error handled distinctly
        def _fail_persist(**kw):
            raise SnapshotPersistenceError("disk full", {"in_mem": True}, OSError("disk full"))

        res_persist = execute_team_excel_sync_with_rescan(
            "admin", gc, preview, snapshot={"reports": {}}, rescan_fn=_fail_persist
        )
        self.assertEqual(res_persist["status"], "synced_but_persistence_failed")
        self.assertEqual(res_persist["snapshot"], {"in_mem": True})

        # Rescan error handled distinctly
        def _fail_rescan(**kw):
            raise TeamRescanError("quota error")

        res_err = execute_team_excel_sync_with_rescan(
            "admin", gc, preview, snapshot={"reports": {}}, rescan_fn=_fail_rescan
        )
        self.assertEqual(res_err["status"], "synced_but_refresh_failed")
        self.assertIsNone(res_err["snapshot"])

    def test_overview_excel_upload_ui_rbac_and_render(self):
        from streamlit.testing.v1 import AppTest

        def _render_panel(role_arg: str):
            import pandas as pd

            from src.ui.page_overview import render_team_excel_sync_panel

            fake_snapshot = {
                "reports": {
                    "project_tracker": pd.DataFrame([
                        {"Team Name": "Packing T", "Spreadsheet ID": "FAKE_SID_1"}
                    ])
                }
            }
            render_team_excel_sync_panel(fake_snapshot, role=role_arg)

        # Viewer sees read-only notice, no uploader
        at_viewer = AppTest.from_function(_render_panel, args=("viewer",)).run(timeout=15)
        self.assertEqual(len(at_viewer.exception), 0)
        self.assertTrue(any("Fix Team Issues from Uploaded Excel" in sh.value for sh in at_viewer.subheader))
        self.assertTrue(any("read-only" in info.value.lower() for info in at_viewer.info))

        # Admin sees the panel and prompt to upload .xlsx without error
        at_admin = AppTest.from_function(_render_panel, args=("admin",)).run(timeout=15)
        self.assertEqual(len(at_admin.exception), 0)
        self.assertTrue(any("Upload a `.xlsx` file" in info.value for info in at_admin.info))

    def test_official_verification_filter_by_select_and_typed_id_or_name(self):
        import pandas as pd

        from src.ui.page_processing import filter_official_verification_df

        df = pd.DataFrame([
            {"user_id": "G4A-119", "roster_name": "HOU SINAT", "accounting_name": "HOU SINAT", "verification_status": "MATCHED"},
            {"user_id": "G4A-120", "roster_name": "KHORN SEAKYI", "accounting_name": "KHORN SEAKYI", "verification_status": "MATCHED"},
            {"user_id": "G4B-999", "roster_name": "ALICE ONE", "accounting_name": "ALICE UPDATED", "verification_status": "INCONSISTENT"},
        ])

        self.assertEqual(
            filter_official_verification_df(df, selected_ids=["G4A-119"])["user_id"].tolist(),
            ["G4A-119"],
        )
        self.assertEqual(
            filter_official_verification_df(df, id_query="4b-9")["user_id"].tolist(),
            ["G4B-999"],
        )
        self.assertEqual(
            filter_official_verification_df(df, selected_names=["ALICE UPDATED"])["user_id"].tolist(),
            ["G4B-999"],
        )
        self.assertEqual(
            filter_official_verification_df(df, name_query="seak")["user_id"].tolist(),
            ["G4A-120"],
        )
        self.assertEqual(
            filter_official_verification_df(df, status_filter=["MATCHED"], id_query="G4A-")["user_id"].tolist(),
            ["G4A-119", "G4A-120"],
        )

    def test_fetch_team_member_profiles_and_populate_export_position_and_unit(self):
        import pandas as pd

        from src.config import EVALUATION_COLUMNS, FINAL_MASTER_EXPORT_COLUMNS, STANDARDIZED_USER_COLUMNS
        from src.formalize_dashboard import (
            enrich_users_with_team_member_fields,
            fetch_team_member_profiles_across_teams,
            prepare_configurable_export_preview,
        )

        ws_tm_1 = _FakeWorksheet(
            1,
            "team_member",
            [
                ["user_id", "user_kh_name", "user_eng_name", "user_supervisor_id", "supervisor_name", "role", "club", "team", "unit", "status"],
                ["G4A-044", "KH1", "EMP ONE", "G4A-135", "SUP", "Engineer", "Physical Infrastructure", "Construction", "Physical Infrastructure", "working"],
            ],
        )
        ws_tm_2 = _FakeWorksheet(
            2,
            "team_member",
            [
                ["user_id", "user_kh_name", "user_eng_name", "user_supervisor_id", "supervisor_name", "role", "club", "team", "unit", "status"],
                ["G4A-049", "KH2", "EMP TWO", "KFP1-103", "SUP", "Buyer", "Purchase", "Farming Contract", "Supply Chain", "working"],
                ["G4A-999", "KH3", "BROKEN", "", "", "#REF!", "Purchase", "Farming Contract", "#N/A", "working"],
            ],
        )
        gc = _FakeGspreadClient({
            "SID_T1": _FakeSpreadsheet("SID_T1", {"team_member": ws_tm_1}),
            "SID_T2": _FakeSpreadsheet("SID_T2", {"team_member": ws_tm_2}),
        })

        profiles, stats = fetch_team_member_profiles_across_teams(
            gc,
            team_spreadsheets=[("Construction", "SID_T1"), ("Farming Contract", "SID_T2")],
        )
        self.assertEqual(stats["teams_scanned"], 2)
        self.assertEqual(stats["teams_failed"], 0)
        self.assertEqual(profiles["G4A-044"]["role"], "Engineer")
        self.assertEqual(profiles["G4A-044"]["unit"], "Physical Infrastructure")
        self.assertEqual(profiles["G4A-049"]["role"], "Buyer")
        self.assertEqual(profiles["G4A-049"]["unit"], "Supply Chain")
        self.assertNotIn("role", profiles["G4A-999"])
        self.assertNotIn("unit", profiles["G4A-999"])

        df_users = pd.DataFrame(
            [
                {**{c: "" for c in STANDARDIZED_USER_COLUMNS}, "user_id": "G4A-044", "user_eng_name": "EMP ONE", "club": "Physical Infrastructure", "team": "Construction", "user_supervisor_id": "G4A-135", "status": "working"},
                {**{c: "" for c in STANDARDIZED_USER_COLUMNS}, "user_id": "G4A-049", "user_eng_name": "EMP TWO", "club": "Purchase", "team": "Farming Contract", "user_supervisor_id": "KFP1-103", "status": "working"},
            ],
            columns=STANDARDIZED_USER_COLUMNS,
        )
        enriched, counts = enrich_users_with_team_member_fields(df_users, profiles)
        self.assertEqual(counts["role_filled"], 2)
        self.assertEqual(counts["unit_filled"], 2)

        df_rel = pd.DataFrame(
            [
                {**{c: "" for c in EVALUATION_COLUMNS}, "employee_user_id": "G4A-044", "evaluator_user_id": "G4A-049", "relationship_type": "Peer", "status": "ACTIVE"},
            ],
            columns=EVALUATION_COLUMNS,
        )
        prev = prepare_configurable_export_preview(
            reconciliation_result={"df_updated_master": df_rel},
            df_standardized_users=df_users,
            target_spreadsheet_id="NON_MASTER_EXPORT_SID",
            worksheet_name="Export_Tab",
            grid_rows=100,
            grid_cols=26,
            column_headers=list(FINAL_MASTER_EXPORT_COLUMNS),
            team_member_profiles=profiles,
        )
        df_exp = prev["df_export"]
        self.assertEqual(df_exp.iloc[0]["Position"], "Engineer")
        self.assertEqual(df_exp.iloc[0]["Unit"], "Physical Infrastructure")

    def test_preview_uses_google_sheet_account_data_when_local_dir_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            xlsx_path = Path(tmp) / "Uploaded.xlsx"
            _write_synthetic_xlsx(
                xlsx_path,
                {
                    "Team Delta": [
                        ["Team Delta"],
                        ["Staff", "1"],
                        ["No", "ID", "Name", "ID", "Direct Supervisor", "ID", "Team member", "ID", "Colleague"],
                        ["1", "KFP1-020", "Emp 20", "SUP-20", "Sup Twenty", "#N/A", "", "KFP1-021", "Emp 21"],
                    ]
                },
            )
            xlsx_bytes = xlsx_path.read_bytes()
            missing_dir = Path(tmp) / "nonexistent_account_dir"

            ws_acc = _FakeWorksheet(
                10,
                "Employee",
                [
                    ["Code", "Full Name"],
                    ["KFP1-020", "Emp 20"],
                    ["KFP1-021", "Emp 21"],
                    ["SUP-20", "Sup Twenty"],
                ],
            )
            ws_user = _FakeWorksheet(1, "user", [["user_id", "user_supervisor_id"], ["KFP1-020", ""]])
            ws_tm = _FakeWorksheet(2, "team_member", [["user_id", "user_supervisor_id"]])
            ws_me = _FakeWorksheet(3, "master_evaluations", [["employee_user_id", "evaluator_user_id", "relationship_type"]])

            acc_sid = "FAKE_ACCOUNT_SHEET_SID"
            team_sid = "FAKE_TEAM_DELTA_SID"
            gc = _FakeGspreadClient({
                acc_sid: _FakeSpreadsheet(acc_sid, {"Employee": ws_acc}),
                team_sid: _FakeSpreadsheet(team_sid, {"user": ws_user, "team_member": ws_tm, "master_evaluations": ws_me}),
            })

            preview = preview_team_excel_sync(
                gc,
                excel_sheet_name="Team Delta",
                target_team_name="Team Delta",
                target_spreadsheet_id=team_sid,
                excel_bytes=xlsx_bytes,
                excel_filename="Uploaded.xlsx",
                search_dir=missing_dir,
                account_spreadsheet_id=acc_sid,
                account_worksheet_name="Employee",
            )
            self.assertEqual(preview["excel_member_ids"], ["KFP1-020"])
            self.assertEqual(preview["excel_sup_by_emp"], {"KFP1-020": "SUP-20"})
            self.assertIn("Google Sheet:", preview["account_info"]["source_file"])


if __name__ == "__main__":
    unittest.main()
