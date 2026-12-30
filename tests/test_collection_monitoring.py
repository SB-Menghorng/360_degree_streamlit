"""Offline unit tests for 360-degree collection monitoring (Stage 2: Account Data)."""

from datetime import datetime
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from xml.sax.saxutils import escape
import zipfile

from gspread.exceptions import APIError
import pandas as pd

from src.account_data import (
    classify_employment_status,
    load_account_employees,
    select_latest_account_excel,
    validate_employee_id,
)
from src.collection_monitoring import (
    PROJECT_TRACKER_COLUMNS,
    build_progress_bar_formula,
    fetch_team_spreadsheets_data,
    load_spreadsheet_cycles,
    normalize_relationship_type,
    publish_monitoring_reports_to_sheets,
    reconcile_discovered_with_registry,
    resolve_row_evaluation_round,
    run_collection_monitoring,
    save_monitoring_reports_locally,
)
from src.config import (
    ACCOUNT_DATA_DIR,
    DEFAULT_EVALUATION_ROUND,
    DEFAULT_EVALUATION_YEAR,
    MIN_PEER_COUNT,
    MIN_PEER_COUNT_MULTI_SUBORDINATE,
    MIN_PEER_COUNT_ONE_SUBORDINATE,
    MIN_SUBORDINATE_COUNT_IF_MANAGER,
    MONITORING_WORKSHEET_NAMES,
    REPORT_WORKSHEET_NAMES,
    SPREADSHEET_CYCLES_FILE,
)
from src.registry import load_spreadsheet_registry
from src.sheets_client import (
    call_with_429_retry,
    read_spreadsheet_tabs_with_retry,
    replace_worksheet_snapshot,
)
from src.team_member_sync import (
    TEAM_MEMBER_SYNC_COLUMNS,
    build_multi_team_member_sync,
    reconcile_team_roster,
    validate_team_member_headers,
)


def _col_name(idx: int) -> str:
    name = ""
    n = idx + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        name = chr(65 + rem) + name
    return name


def _build_synthetic_xlsx(
    path: Path,
    sheets: list[dict],
    num_formats: dict[int, str] | None = None,
    cell_xfs: list[int] | None = None,
    omit_sheet_xmls: set[str] | None = None,
) -> None:
    """Create a minimal valid XLSX archive for offline testing."""
    shared_strings: list[str] = []
    ss_index: dict[str, int] = {}

    def get_ss_idx(text: str) -> int:
        if text not in ss_index:
            ss_index[text] = len(shared_strings)
            shared_strings.append(text)
        return ss_index[text]

    omit_sheet_xmls = omit_sheet_xmls or set()
    num_formats = num_formats or {}
    cell_xfs = cell_xfs or [0]

    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        wb_sheets_xml = []
        rels_xml = []

        for idx, sheet in enumerate(sheets, start=1):
            name = sheet["name"]
            rid = f"rId{idx}"
            target = f"worksheets/sheet{idx}.xml"
            wb_sheets_xml.append(
                f'<sheet name="{escape(name)}" sheetId="{idx}" r:id="{rid}"/>'
            )
            rels_xml.append(
                f'<Relationship Id="{rid}" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
                f'Target="{target}"/>'
            )

            if name in omit_sheet_xmls:
                continue

            rows_xml = []
            for r_idx, row_cells in enumerate(sheet["rows"], start=1):
                c_xml = []
                for c_idx, spec in enumerate(row_cells):
                    if spec is None:
                        continue
                    ref = f"{_col_name(c_idx)}{r_idx}"
                    ctype = spec.get("type", "s")
                    style_idx = spec.get("style")
                    s_attr = f' s="{style_idx}"' if style_idx is not None else ""
                    val = spec.get("val", "")
                    formula = spec.get("formula")

                    if ctype == "s":
                        ss_i = get_ss_idx(str(val))
                        f_part = f"<f>{escape(formula)}</f>" if formula else ""
                        c_xml.append(f'<c r="{ref}" t="s"{s_attr}>{f_part}<v>{ss_i}</v></c>')
                    elif ctype == "inlineStr":
                        c_xml.append(
                            f'<c r="{ref}" t="inlineStr"{s_attr}>'
                            f"<is><t>{escape(str(val))}</t></is></c>"
                        )
                    elif ctype == "str":
                        f_part = f"<f>{escape(formula)}</f>" if formula else ""
                        v_part = f"<v>{escape(str(val))}</v>" if val != "" else ""
                        c_xml.append(f'<c r="{ref}" t="str"{s_attr}>{f_part}{v_part}</c>')
                    elif ctype == "e":
                        c_xml.append(f'<c r="{ref}" t="e"{s_attr}><v>{escape(str(val))}</v></c>')
                    elif ctype == "n":
                        f_part = f"<f>{escape(formula)}</f>" if formula else ""
                        v_part = f"<v>{escape(str(val))}</v>" if val != "" else ""
                        c_xml.append(f'<c r="{ref}"{s_attr}>{f_part}{v_part}</c>')
                rows_xml.append(f'<row r="{r_idx}">{"".join(c_xml)}</row>')

            sheet_xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f'<sheetData>{"".join(rows_xml)}</sheetData>'
                "</worksheet>"
            )
            zf.writestr(f"xl/{target}", sheet_xml)

        wb_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets>{"".join(wb_sheets_xml)}</sheets>'
            "</workbook>"
        )
        zf.writestr("xl/workbook.xml", wb_xml)

        wb_rels = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'{"".join(rels_xml)}'
            "</Relationships>"
        )
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)

        ss_items = "".join(f"<si><t>{escape(s)}</t></si>" for s in shared_strings)
        ss_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f"{ss_items}</sst>"
        )
        zf.writestr("xl/sharedStrings.xml", ss_xml)

        num_fmt_els = "".join(
            f'<numFmt numFmtId="{fid}" formatCode="{escape(code)}"/>'
            for fid, code in num_formats.items()
        )
        xf_els = "".join(f'<xf numFmtId="{fid}"/>' for fid in cell_xfs)
        styles_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<numFmts count="{len(num_formats)}">{num_fmt_els}</numFmts>'
            f'<cellXfs count="{len(cell_xfs)}">{xf_els}</cellXfs>'
            "</styleSheet>"
        )
        zf.writestr("xl/styles.xml", styles_xml)


class TestAccountData(unittest.TestCase):
    def test_monitoring_config_defaults(self):
        self.assertEqual(DEFAULT_EVALUATION_YEAR, "2026")
        self.assertEqual(DEFAULT_EVALUATION_ROUND, 2)
        self.assertEqual(MIN_PEER_COUNT, 5)
        self.assertEqual(MIN_PEER_COUNT_ONE_SUBORDINATE, 4)
        self.assertEqual(MIN_PEER_COUNT_MULTI_SUBORDINATE, 1)
        self.assertEqual(MIN_SUBORDINATE_COUNT_IF_MANAGER, 2)

    def test_non_first_sheet_and_column_shared_inline_numeric_leading_zeros_formulas(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            xlsx = Path(tmpdir) / "EmployeeList-20261207.xlsx"
            _build_synthetic_xlsx(
                xlsx,
                num_formats={164: "00000"},
                cell_xfs=[0, 164],
                sheets=[
                    {"name": "Summary", "rows": [[{"type": "s", "val": "Cover"}]]},
                    {
                        "name": "Employees",
                        "rows": [
                            [{"type": "s", "val": "Metadata Banner"}],
                            [None, None, {"type": "s", "val": "KhmerCol"}, {"type": "s", "val": "Code"}],
                            # Shared string ID
                            [None, None, None, {"type": "s", "val": "KFP1-001"}],
                            # Inline string preserving leading zeros
                            [None, None, None, {"type": "inlineStr", "val": "00123"}],
                            # Numeric integer with 00000 custom style preserving leading zeros -> "00045"
                            [None, None, None, {"type": "n", "val": "45", "style": 1}],
                            # Plain numeric integer
                            [None, None, None, {"type": "n", "val": "9001"}],
                            # Formula with cached string result
                            [None, None, None, {"type": "str", "val": "G4A-100", "formula": "CONCAT(\"G4A-\",100)"}],
                            # Formula WITHOUT cached value -> UNKNOWN (FORMULA_NO_CACHE)
                            [None, None, None, {"type": "n", "val": "", "formula": "A1+1"}],
                            # Blank row
                            [None, None, None, None],
                            # Duplicate ID
                            [None, None, None, {"type": "s", "val": "kfp1-001"}],
                            # Ambiguous numeric ID (decimal)
                            [None, None, None, {"type": "n", "val": "123.45"}],
                            # Ambiguous numeric ID (scientific notation)
                            [None, None, None, {"type": "n", "val": "1.23E+05"}],
                            # Excel error cell
                            [None, None, None, {"type": "e", "val": "#N/A"}],
                            # Malformed text ID
                            [None, None, None, {"type": "s", "val": "BAD ID!"}],
                        ],
                    },
                ],
            )

            res = load_account_employees(account_path=xlsx)
            self.assertEqual(res["worksheet_name"], "Employees")
            self.assertEqual(res["header_row_index"], 1)
            self.assertEqual(res["code_column_index"], 3)
            self.assertEqual(
                res["working_ids"],
                {"KFP1-001", "00123", "00045", "9001", "G4A-100"},
            )
            c = res["counts"]
            self.assertEqual(c["valid_id_count"], 5)
            self.assertEqual(c["duplicate_count"], 1)
            self.assertEqual(c["formula_no_cache_count"], 1)
            self.assertEqual(c["blank_row_count"], 1)
            self.assertEqual(c["ambiguous_numeric_count"], 2)
            self.assertEqual(c["malformed_count"], 2)

            # Classification checks
            self.assertEqual(classify_employment_status("00123", res["working_ids"]), "WORKING")
            self.assertEqual(classify_employment_status("00045", res["working_ids"]), "WORKING")
            self.assertEqual(classify_employment_status("G4B-999", res["working_ids"]), "NOT_WORKING")
            self.assertEqual(classify_employment_status("", res["working_ids"]), "UNKNOWN")
            self.assertEqual(classify_employment_status("123.45", res["working_ids"]), "UNKNOWN")
            self.assertEqual(classify_employment_status("Invalid ID", res["working_ids"]), "UNKNOWN")

    def test_validate_employee_id_integrity(self):
        self.assertEqual(validate_employee_id(" g4a-061 "), ("G4A-061", None))
        self.assertEqual(validate_employee_id("0042"), ("0042", None))
        self.assertEqual(validate_employee_id(""), (None, "BLANK"))
        self.assertEqual(validate_employee_id("123.0"), (None, "AMBIGUOUS_NUMERIC_ID"))
        self.assertEqual(validate_employee_id("1.2E+5"), (None, "AMBIGUOUS_NUMERIC_ID"))
        self.assertEqual(validate_employee_id("#REF!"), (None, "MALFORMED_EMPLOYEE_ID"))
        self.assertEqual(validate_employee_id("Invalid ID"), (None, "MALFORMED_EMPLOYEE_ID"))
        self.assertEqual(validate_employee_id("E 101"), (None, "MALFORMED_EMPLOYEE_ID"))

    def test_missing_code_header_and_invalid_worksheets(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            no_code = Path(tmpdir) / "EmployeeList-no-code.xlsx"
            _build_synthetic_xlsx(
                no_code,
                sheets=[{"name": "Sheet1", "rows": [[{"type": "s", "val": "EmployeeName"}]]}],
            )
            with self.assertRaises(ValueError):
                load_account_employees(account_path=no_code)

            missing_xml = Path(tmpdir) / "EmployeeList-missing-xml.xlsx"
            _build_synthetic_xlsx(
                missing_xml,
                sheets=[{"name": "GhostSheet", "rows": []}],
                omit_sheet_xmls={"GhostSheet"},
            )
            with self.assertRaises(ValueError):
                load_account_employees(account_path=missing_xml)

            valid_sheet = Path(tmpdir) / "EmployeeList-valid.xlsx"
            _build_synthetic_xlsx(
                valid_sheet,
                sheets=[{"name": "Staff", "rows": [[{"type": "s", "val": "Code"}], [{"type": "s", "val": "E1"}]]}],
            )
            with self.assertRaises(ValueError):
                load_account_employees(account_path=valid_sheet, target_worksheet="NonExistent")

    def test_latest_valid_file_selection_and_lock_file_exclusion(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            acct_dir = Path(tmpdir)
            older_valid = acct_dir / "EmployeeList-20261201.xlsx"
            newer_valid = acct_dir / "EmployeeList-20261205.xlsx"
            newer_corrupt = acct_dir / "EmployeeList-20261206.xlsx"
            newer_no_code = acct_dir / "EmployeeList-20261207.xlsx"
            lock_file = acct_dir / "~$EmployeeList-20261208.xlsx"

            _build_synthetic_xlsx(
                older_valid,
                sheets=[{"name": "S1", "rows": [[{"type": "s", "val": "Code"}], [{"type": "s", "val": "OLD-1"}]]}],
            )
            _build_synthetic_xlsx(
                newer_valid,
                sheets=[{"name": "S1", "rows": [[{"type": "s", "val": "Code"}], [{"type": "s", "val": "NEW-1"}]]}],
            )
            newer_corrupt.write_text("not a zip", encoding="utf-8")
            _build_synthetic_xlsx(
                newer_no_code,
                sheets=[{"name": "S1", "rows": [[{"type": "s", "val": "WrongHeader"}]]}],
            )
            lock_file.write_text("lock", encoding="utf-8")

            # Set explicit ascending mtimes: older_valid < newer_valid < newer_corrupt < newer_no_code < lock_file
            for offset, p in enumerate([older_valid, newer_valid, newer_corrupt, newer_no_code, lock_file], start=1):
                os.utime(p, (1_700_000_000 + offset * 100, 1_700_000_000 + offset * 100))

            selected = select_latest_account_excel(acct_dir)
            self.assertEqual(selected, newer_valid)
            res = load_account_employees(account_dir=acct_dir)
            self.assertEqual(res["working_ids"], {"NEW-1"})

    def test_real_account_directory_sanitized_counts_only(self):
        if not ACCOUNT_DATA_DIR.exists():
            self.skipTest("data/account directory not present")
        res = load_account_employees(account_dir=ACCOUNT_DATA_DIR)
        self.assertFalse(res["source_file"].startswith("~$"))
        self.assertGreater(res["counts"]["valid_id_count"], 0)
        self.assertEqual(res["counts"]["duplicate_count"], 0)


class TestTeamMemberSync(unittest.TestCase):
    def setUp(self):
        self.working_ids = {"E1", "E2", "E3", "E4", "E5", "EXT-9"}
        self.df_tm = pd.DataFrame([
            {
                "user_id": "E1", "user_kh_name": "K1", "user_eng_name": "Emp 1",
                "user_supervisor_id": "SUP-1", "supervisor_name": "Sup 1",
                "role": "Staff", "club": "Ops", "team": "Alpha", "unit": "U1", "status": "working",
            },
            {
                "user_id": "E1", "user_kh_name": "K1", "user_eng_name": "Emp 1",
                "user_supervisor_id": "SUP-1", "supervisor_name": "Sup 1",
                "role": "Staff", "club": "Ops", "team": "Alpha", "unit": "U1", "status": "working",
            },  # duplicate roster row
            {
                "user_id": "E2", "user_kh_name": "K2", "user_eng_name": "Emp 2",
                "user_supervisor_id": "SUP-1", "supervisor_name": "Sup 1",
                "role": "Staff", "club": "Ops", "team": "Alpha", "unit": "U1", "status": "working",
            },  # in team_member only (not started)
            {"user_id": "", "user_eng_name": ""},  # blank padded row
        ])
        self.df_me = pd.DataFrame([
            # E1 synced
            {
                "employee_user_id": "E1", "employee_name": "Emp 1",
                "employee_club": "Ops", "employee_team": "Alpha",
                "evaluator_user_id": "EXT-9", "evaluator_name": "External Peer",
                "evaluator_club": "Sales", "evaluator_team": "Beta",
                "relationship_type": "Peer", "strength": "1", "status": "ACTIVE",
                "year": "2026", "evaluation_round": "2",
            },
            # E3 missing from team_member, WORKING, even though from Round 1 (cycle-independent!)
            {
                "employee_user_id": "E3", "employee_name": "Emp 3",
                "employee_club": "Ops", "employee_team": "Alpha",
                "evaluator_user_id": "E1", "evaluator_name": "Emp 1",
                "evaluator_club": "Ops", "evaluator_team": "Alpha",
                "relationship_type": "Peer", "strength": "1", "status": "ACTIVE",
                "year": "2025", "evaluation_round": "1",
            },
            # E4 missing from team_member, WORKING, missing employee_club -> MISSING_MEMBER_INFORMATION
            {
                "employee_user_id": "E4", "employee_name": "Emp 4",
                "employee_club": "", "employee_team": "Alpha",
                "evaluator_user_id": "E1", "evaluator_name": "Emp 1",
                "evaluator_club": "Ops", "evaluator_team": "Alpha",
                "relationship_type": "Peer", "strength": "1", "status": "ACTIVE",
                "year": "2026", "evaluation_round": "2",
            },
            # E5 missing from team_member, WORKING, wrong employee_team ('Beta' != 'Alpha') -> REVIEW_REQUIRED
            {
                "employee_user_id": "E5", "employee_name": "Emp 5",
                "employee_club": "Sales", "employee_team": "Beta",
                "evaluator_user_id": "E1", "evaluator_name": "Emp 1",
                "evaluator_club": "Ops", "evaluator_team": "Alpha",
                "relationship_type": "Peer", "strength": "1", "status": "ACTIVE",
                "year": "2026", "evaluation_round": "2",
            },
            # NW-1 missing from team_member, NOT_WORKING -> NOT_WORKING (DO_NOT_ADD)
            {
                "employee_user_id": "NW-1", "employee_name": "Former Emp",
                "employee_club": "Ops", "employee_team": "Alpha",
                "evaluator_user_id": "E1", "evaluator_name": "Emp 1",
                "evaluator_club": "Ops", "evaluator_team": "Alpha",
                "relationship_type": "Peer", "strength": "1", "status": "ACTIVE",
                "year": "2026", "evaluation_round": "2",
            },
            # BAD ID -> UNKNOWN_EMPLOYMENT_STATUS
            {
                "employee_user_id": "BAD ID!", "employee_name": "Unknown",
                "employee_club": "Ops", "employee_team": "Alpha",
                "evaluator_user_id": "E1", "evaluator_name": "Emp 1",
                "evaluator_club": "Ops", "evaluator_team": "Alpha",
                "relationship_type": "Peer", "strength": "1", "status": "ACTIVE",
                "year": "2026", "evaluation_round": "2",
            },
        ])

    def test_reconcile_team_roster_cycle_independent_and_excludes_external_evaluators(self):
        res = reconcile_team_roster(
            team_name="Alpha",
            spreadsheet_id="sheet_alpha",
            df_team_member=self.df_tm,
            df_master_evaluations=self.df_me,
            working_ids=self.working_ids,
        )
        expected_ids = {m["employee_id"] for m in res["expected_members"]}
        # Existing roster (E1, E2) + employee_user_id (E3, E4, E5, NW-1, BAD ID!)
        self.assertEqual(expected_ids, {"E1", "E2", "E3", "E4", "E5", "NW-1", "BAD ID!"})
        # Evaluator-only external ID (EXT-9) must NEVER be treated as a team member
        self.assertNotIn("EXT-9", expected_ids)
        self.assertEqual(res["duplicate_roster_ids"], ["E1"])
        self.assertEqual(res["header_issues"], [])

        sync_df = res["sync_candidates_df"]
        self.assertEqual(list(sync_df.columns), TEAM_MEMBER_SYNC_COLUMNS)
        by_id = sync_df.set_index("Employee ID")
        self.assertEqual(by_id.loc["E3", "Synchronization Status"], "READY_TO_ADD")
        self.assertEqual(by_id.loc["E3", "Proposed Action"], "ADD_TO_TEAM_MEMBER")
        self.assertEqual(by_id.loc["E4", "Synchronization Status"], "MISSING_MEMBER_INFORMATION")
        self.assertEqual(by_id.loc["E5", "Synchronization Status"], "REVIEW_REQUIRED")
        self.assertEqual(by_id.loc["NW-1", "Synchronization Status"], "NOT_WORKING")
        self.assertEqual(by_id.loc["NW-1", "Proposed Action"], "DO_NOT_ADD")
        self.assertEqual(by_id.loc["BAD ID!", "Synchronization Status"], "UNKNOWN_EMPLOYMENT_STATUS")
        # E1 and E2 are already synced in team_member, so they are preserved in expected_members
        # without cluttering sync_candidates_df
        self.assertNotIn("E1", by_id.index)
        self.assertNotIn("E2", by_id.index)
        exp_by_id = {m["employee_id"]: m for m in res["expected_members"]}
        self.assertEqual(exp_by_id["E2"]["sync_status"], "SYNCED")

    def test_header_validation_and_multi_team_sync(self):
        bad_tm = pd.DataFrame([{"user_id": "E1", "club": "Ops"}])  # missing user_eng_name, team
        self.assertEqual(validate_team_member_headers(bad_tm), ["user_eng_name", "team"])

        sync_all, per_team = build_multi_team_member_sync(
            [
                {
                    "team_name": "Alpha",
                    "spreadsheet_id": "s1",
                    "df_team_member": bad_tm,
                    "df_master_evaluations": self.df_me.iloc[[1]],  # E3
                }
            ],
            self.working_ids,
        )
        self.assertEqual(len(per_team["Alpha"]["header_issues"]), 1)
        self.assertEqual(sync_all.iloc[0]["Synchronization Status"], "MISSING_MEMBER_INFORMATION")
        self.assertEqual(sync_all.iloc[0]["Proposed Action"], "FIX_TEAM_MEMBER_HEADERS")


def _make_eval_row(
    emp_id, eval_id, rel_type, status="ACTIVE", year="2026",
    round_val="2", emp_team="Alpha", eval_team="Alpha",
):
    return {
        "employee_user_id": emp_id,
        "employee_name": f"Name {emp_id}",
        "employee_club": "Ops",
        "employee_team": emp_team,
        "evaluator_user_id": eval_id,
        "evaluator_name": f"Name {eval_id}",
        "evaluator_club": "Ops",
        "evaluator_team": eval_team,
        "relationship_type": rel_type,
        "strength": "1",
        "status": status,
        "year": year,
        "evaluation_round": round_val,
    }


def _make_tm_row(uid, sup_id="", team="Alpha"):
    return {
        "user_id": uid,
        "user_kh_name": f"K_{uid}",
        "user_eng_name": f"Name {uid}",
        "user_supervisor_id": sup_id,
        "supervisor_name": "",
        "role": "Staff",
        "club": "Ops",
        "team": team,
        "unit": "U1",
        "status": "working",
    }


class TestCollectionMonitoring(unittest.TestCase):
    def test_spreadsheet_cycles_file_verified_round_2(self):
        cycles = load_spreadsheet_cycles(SPREADSHEET_CYCLES_FILE)
        self.assertEqual(len(cycles), 67)
        self.assertNotIn("1Bdpgc12fzsR1KYwjkRHsOSk5aVIcn49OG9SnWyGnrkQ", cycles)
        self.assertNotIn("1Xg0vy1RijBfNQ8Gcsed-bUWzJcszs_L-MzvnhhePPvM", cycles)
        self.assertIn("1QClzKwukFMv_FWymS6FhXZF1Smh0fjBWUbK_Kz8Biy4", cycles)
        for sid, entry in cycles.items():
            self.assertTrue(entry["verified"])
            self.assertEqual(entry["evaluation_year"], "2026")
            self.assertEqual(entry["evaluation_round"], 2)
            self.assertFalse(entry["contains_multiple_rounds"])

    def test_round_isolation_unverified_exclusion_status_normalization_duplicates_cross_team(self):
        # Peers: P1..P5 (including cross-team P5 in Beta), Mgr: M1, Subordinates: D1, D2
        working_ids = {"E1", "E2", "M1", "P1", "P2", "P3", "P4", "P5", "D1", "D2"}
        # M1 manages D1 (in Beta!) and D2 (in Gamma!) -> global direct reports check!
        # E1 has 0 direct reports globally -> N/A (PASS)
        # E1 completes Round 2 via normalized 'peer' and cross-team P5
        # E2 only has Round 1 rows (5 Peers + 1 Sup in Round 1) -> MUST be NOT_STARTED in Round 2!
        # E1 also has: blank status row, INACTIVE row, duplicate row in Round 2
        e1_r2 = [
            _make_eval_row("E1", "P1", "peer"),          # normalized -> Peer (warning)
            _make_eval_row("E1", "P1", "Peer"),          # duplicate in (2026, 2) -> excluded
            _make_eval_row("E1", "P2", "Peer"),
            _make_eval_row("E1", "P3", "Peer"),
            _make_eval_row("E1", "P4", "Peer"),
            _make_eval_row("E1", "P5", "Peer", eval_team="Beta"),  # cross-team Peer
            _make_eval_row("E1", "M1", "Suppervisor"),   # normalized -> Supervisor (matches roster M1)
            _make_eval_row("E1", "P2", "Peer", status=""),          # blank status -> excluded
            _make_eval_row("E1", "P3", "Peer", status="INACTIVE"),  # INACTIVE -> excluded
            _make_eval_row("E1", "NW-9", "Peer"),        # NOT_WORKING evaluator -> excluded
            _make_eval_row("E1", "E1", "Peer"),          # self-evaluation -> excluded
        ]
        e2_r1_only = [
            _make_eval_row("E2", "P1", "Peer", round_val="1"),
            _make_eval_row("E2", "P2", "Peer", round_val="1"),
            _make_eval_row("E2", "P3", "Peer", round_val="1"),
            _make_eval_row("E2", "P4", "Peer", round_val="1"),
            _make_eval_row("E2", "P5", "Peer", round_val="1"),
            _make_eval_row("E2", "M1", "Supervisor", round_val="1"),
        ]
        # M1 is in Beta; D1 is in Beta, D2 is in Gamma (cross-team direct reports!)
        # M1 has 5 Peers + 1 Sup + 1 Sabodinate (only 1, needs >=2) -> IN_PROGRESS
        m1_r2 = [
            _make_eval_row("M1", "P1", "Peer", emp_team="Beta"),
            _make_eval_row("M1", "P2", "Peer", emp_team="Beta"),
            _make_eval_row("M1", "P3", "Peer", emp_team="Beta"),
            _make_eval_row("M1", "P4", "Peer", emp_team="Beta"),
            _make_eval_row("M1", "P5", "Peer", emp_team="Beta"),
            _make_eval_row("M1", "P1", "Supervisor", emp_team="Beta"),
            _make_eval_row("M1", "D1", "Sabodinate", emp_team="Beta"),  # only 1 subordinate
        ]

        teams_data = [
            {
                "team_name": "Alpha",
                "spreadsheet_id": "s_alpha",
                "spreadsheet_url": "https://docs.google.com/spreadsheets/d/s_alpha",
                "discovery_status": "REGISTERED",
                "access_status": "OK",
                "worksheet_status": "OK",
                "team_member_status": "OK",
                "master_evaluations_status": "OK",
                "df_team_member": pd.DataFrame([_make_tm_row("E1", "M1", "Alpha"), _make_tm_row("E2", "M1", "Alpha")]),
                "df_master_evaluations": pd.DataFrame(e1_r2 + e2_r1_only),
            },
            {
                "team_name": "Beta",
                "spreadsheet_id": "s_beta",
                "spreadsheet_url": "https://docs.google.com/spreadsheets/d/s_beta",
                "discovery_status": "REGISTERED",
                "access_status": "OK",
                "worksheet_status": "OK",
                "team_member_status": "OK",
                "master_evaluations_status": "OK",
                "df_team_member": pd.DataFrame([_make_tm_row("M1", "P1", "Beta"), _make_tm_row("D1", "M1", "Beta")]),
                "df_master_evaluations": pd.DataFrame(m1_r2),
            },
            {
                "team_name": "Gamma",
                "spreadsheet_id": "s_gamma",
                "spreadsheet_url": "https://docs.google.com/spreadsheets/d/s_gamma",
                "discovery_status": "UNREGISTERED",
                "access_status": "OK",
                "worksheet_status": "OK",
                "team_member_status": "OK",
                "master_evaluations_status": "OK",
                "df_team_member": pd.DataFrame([_make_tm_row("D2", "M1", "Gamma")]),
                "df_master_evaluations": pd.DataFrame(columns=list(e1_r2[0].keys())),
            },
        ]

        res = run_collection_monitoring(
            teams_data=teams_data,
            working_ids=working_ids,
            evaluation_year="2026",
            evaluation_round=2,
            auto_derive_subordinates=False,
            now=datetime(2026, 12, 7, 15, 30, 0),
        )
        df_members = res["reports"]["member_progress"].set_index("Employee ID")
        df_tracker = res["reports"]["project_tracker"].set_index("Team Name")
        df_issues = res["reports"]["issue_details"]

        # E1 had duplicate/blank/invalid rows, so even though counts met >=5 & 1, has_data_quality_errors keeps E1 IN_PROGRESS
        self.assertEqual(df_members.loc["E1", "Peer Count"], "5")
        self.assertEqual(df_members.loc["E1", "Supervisor Count"], "1")
        self.assertEqual(df_members.loc["E1", "Subordinate Requirement Status"], "N/A (PASS)")
        self.assertEqual(df_members.loc["E1", "Overall Member Status"], "IN_PROGRESS")

        # E2 only had Round 1 rows -> strictly NOT_STARTED in Round 2!
        self.assertEqual(df_members.loc["E2", "Raw Row Count"], "0")
        self.assertEqual(df_members.loc["E2", "Overall Member Status"], "NOT_STARTED")

        # M1 manages D1 & D2 across Beta & Gamma -> Subordinate count 1 fails (>=2 required)
        self.assertEqual(df_members.loc["M1", "Subordinate Count"], "1")
        self.assertEqual(df_members.loc["M1", "Subordinate Requirement Status"], "FAIL")
        self.assertEqual(df_members.loc["M1", "Overall Member Status"], "IN_PROGRESS")

        # Gamma has 0 rows -> NOT_STARTED
        self.assertEqual(df_tracker.loc["Gamma", "Team Progress Status"], "NOT_STARTED")
        issue_types = set(df_issues["Issue Type"])
        self.assertTrue({
            "DUPLICATE_RELATIONSHIP",
            "MISSING_RELATIONSHIP_STATUS",
            "NOT_WORKING_EVALUATOR",
            "SELF_EVALUATION",
            "NORMALIZED_RELATIONSHIP_TYPE",
            "INSUFFICIENT_SUBORDINATES",
            "UNREGISTERED_TEAM_SPREADSHEET",
        }.issubset(issue_types))

    def test_completed_team_unverified_round_conflict_vs_missing_and_failures(self):
        working_ids = {"C1", "C2", "P1", "P2", "P3", "P4", "P5", "S1", "S2", "U1"}
        # Clean completed team Delta (1 member C1: 5 Peers + 1 Sup, 0 direct reports, 0 errors)
        c1_clean = [
            _make_eval_row("C1", p, "Peer", emp_team="Delta", round_val="2")
            for p in ("P1", "P2", "P3", "P4", "P5")
        ] + [_make_eval_row("C1", "S1", "Supervisor", emp_team="Delta", round_val="2")]

        # Team Epsilon: no row-level round column, unverified -> excluded as UNVERIFIED_EVALUATION_ROUND!
        eps_rows = [
            {k: v for k, v in _make_eval_row("C2", p, "Peer", emp_team="Epsilon").items() if k != "evaluation_round"}
            for p in ("P1", "P2", "P3", "P4", "P5")
        ]
        # Team Zeta: supervisor conflict (tm has S1, master_evaluations has S2)
        zeta_rows = [
            _make_eval_row("U1", "S2", "Supervisor", emp_team="Zeta", round_val="2")
        ]

        teams_data = [
            {
                "team_name": "Delta",
                "spreadsheet_id": "s_delta",
                "spreadsheet_url": "https://docs.google.com/spreadsheets/d/s_delta",
                "discovery_status": "REGISTERED",
                "access_status": "OK",
                "worksheet_status": "OK",
                "team_member_status": "OK",
                "master_evaluations_status": "OK",
                "df_team_member": pd.DataFrame([_make_tm_row("C1", "S1", "Delta")]),
                "df_master_evaluations": pd.DataFrame(c1_clean),
            },
            {
                "team_name": "Epsilon",
                "spreadsheet_id": "s_eps",
                "spreadsheet_url": "https://docs.google.com/spreadsheets/d/s_eps",
                "discovery_status": "REGISTERED",
                "access_status": "OK",
                "worksheet_status": "OK",
                "team_member_status": "OK",
                "master_evaluations_status": "OK",
                "df_team_member": pd.DataFrame([_make_tm_row("C2", "S1", "Epsilon")]),
                "df_master_evaluations": pd.DataFrame(eps_rows),
            },
            {
                "team_name": "Zeta",
                "spreadsheet_id": "s_zeta",
                "spreadsheet_url": "https://docs.google.com/spreadsheets/d/s_zeta",
                "discovery_status": "REGISTERED",
                "access_status": "OK",
                "worksheet_status": "OK",
                "team_member_status": "OK",
                "master_evaluations_status": "OK",
                "df_team_member": pd.DataFrame([_make_tm_row("U1", "S1", "Zeta")]),
                "df_master_evaluations": pd.DataFrame(zeta_rows),
            },
            {
                "team_name": "OfflineSheet",
                "spreadsheet_id": "s_off",
                "spreadsheet_url": "https://docs.google.com/spreadsheets/d/s_off",
                "discovery_status": "REGISTERED",
                "access_status": "FAILED",
                "worksheet_status": "FAILED",
                "team_member_status": "FAILED",
                "master_evaluations_status": "FAILED",
                "df_team_member": pd.DataFrame(),
                "df_master_evaluations": pd.DataFrame(),
                "error_message": "403 Forbidden",
            },
            {
                "team_name": "simi",
                "spreadsheet_id": "s_simi",
                "spreadsheet_url": "https://docs.google.com/spreadsheets/d/s_simi",
                "discovery_status": "REGISTERED",
                "access_status": "OK",
                "worksheet_status": "OK",
                "team_member_status": "OK",
                "master_evaluations_status": "OK",
                "df_team_member": pd.DataFrame([_make_tm_row("C1", "S1", "simi")]),
                "df_master_evaluations": pd.DataFrame([{"employee_user_id": "C1", "Column 5": "P1"}]),
            },
        ]

        res = run_collection_monitoring(
            teams_data=teams_data,
            working_ids=working_ids,
            spreadsheet_cycles={"s_eps": {"verified": False, "evaluation_round": None}},
            evaluation_year="2026",
            evaluation_round=2,
            now=datetime(2026, 12, 7, 15, 35, 0),
        )
        tracker = res["reports"]["project_tracker"].set_index("Team Name")
        members = res["reports"]["member_progress"].set_index(["Team", "Employee ID"])
        issues = res["reports"]["issue_details"]

        # Delta is COMPLETED except global_roster_complete is False (OfflineSheet failed)!
        # Verify global_roster_complete=False marks C1 subordinate applicability UNRESOLVED (never assumes N/A!)
        self.assertFalse(res["global_roster_complete"])
        self.assertEqual(members.loc[("Delta", "C1"), "Subordinate Requirement Status"], "UNRESOLVED")
        self.assertIn("UNRESOLVED_SUBORDINATE_APPLICABILITY", set(issues["Issue Type"]))
        self.assertEqual(tracker.loc["OfflineSheet", "Team Progress Status"], "INSPECTION_FAILED")
        self.assertEqual(tracker.loc["simi", "Team Progress Status"], "INSPECTION_FAILED")
        self.assertEqual(members.loc[("Zeta", "U1"), "Supervisor Requirement Status"], "UNRESOLVED")
        self.assertIn("SUPERVISOR_CONFLICT", set(issues["Issue Type"]))
        self.assertIn("UNVERIFIED_EVALUATION_ROUND", set(issues["Issue Type"]))
        self.assertIn("INACCESSIBLE_SPREADSHEET", set(issues["Issue Type"]))
        self.assertIn("INVALID_HEADER", set(issues["Issue Type"]))

        # When all teams are accessible & valid, Delta reaches COMPLETED (100.0%)
        res_clean = run_collection_monitoring(
            teams_data=[teams_data[0]],
            working_ids=working_ids,
            evaluation_year="2026",
            evaluation_round=2,
            now=datetime(2026, 12, 7, 15, 36, 0),
        )
        self.assertTrue(res_clean["global_roster_complete"])
        self.assertEqual(
            res_clean["reports"]["project_tracker"].iloc[0]["Team Progress Status"],
            "COMPLETED",
        )
        self.assertEqual(
            res_clean["reports"]["project_tracker"].iloc[0]["Progress Percentage"],
            "100.0%",
        )

        # Verify Progress Bar SPARKLINE formula column alignment across tracker rows (U2, U3, ...)
        pct_idx = PROJECT_TRACKER_COLUMNS.index("Progress Percentage")
        self.assertEqual(PROJECT_TRACKER_COLUMNS[pct_idx + 1], "Progress Bar")
        df_tracker_rows = res["reports"]["project_tracker"]
        self.assertEqual(df_tracker_rows.iloc[0]["Progress Bar"], build_progress_bar_formula(2, "U"))
        self.assertEqual(df_tracker_rows.iloc[1]["Progress Bar"], build_progress_bar_formula(3, "U"))
        self.assertTrue(df_tracker_rows.iloc[0]["Progress Bar"].startswith("=IF(ISNUMBER(U2), SPARKLINE(U2,"))

    def test_tiered_peer_and_subordinate_requirements(self):
        # Tier 1 (>=2 working direct reports): >=1 Peer, 1 Sup, >=2 Subs
        # Tier 2 (==1 working direct report): >=4 Peers, 1 Sup, >=1 Sub
        # Tier 3 (==0 working direct reports): >=5 Peers, 1 Sup, 0 Subs (N/A)
        working_ids = {
            "T1_OK", "T1_LOW_PEER", "T1_LOW_SUB",
            "T2_OK", "T2_LOW_PEER", "T2_NO_SUB", "T2_RESIGNED_EXTRA",
            "T3_OK", "T3_LOW_PEER",
            "D1", "D2", "D3", "D4", "D5", "D6", "D7", "D8", "D9",
            "P1", "P2", "P3", "P4", "P5", "SUP",
        }
        # Note: NW_RESIGNED is intentionally NOT in working_ids (NOT_WORKING)
        tm_rows = [
            _make_tm_row("T1_OK", "SUP", "TierTeam"),
            _make_tm_row("T1_LOW_PEER", "SUP", "TierTeam"),
            _make_tm_row("T1_LOW_SUB", "SUP", "TierTeam"),
            _make_tm_row("T2_OK", "SUP", "TierTeam"),
            _make_tm_row("T2_LOW_PEER", "SUP", "TierTeam"),
            _make_tm_row("T2_NO_SUB", "SUP", "TierTeam"),
            _make_tm_row("T2_RESIGNED_EXTRA", "SUP", "TierTeam"),
            _make_tm_row("T3_OK", "SUP", "TierTeam"),
            _make_tm_row("T3_LOW_PEER", "SUP", "TierTeam"),
            # Direct reports in team_member
            _make_tm_row("D1", "T1_OK", "TierTeam"),
            _make_tm_row("D2", "T1_OK", "TierTeam"),
            _make_tm_row("D3", "T1_LOW_PEER", "TierTeam"),
            _make_tm_row("D4", "T1_LOW_PEER", "TierTeam"),
            _make_tm_row("D5", "T1_LOW_SUB", "TierTeam"),
            _make_tm_row("D6", "T1_LOW_SUB", "TierTeam"),
            _make_tm_row("D7", "T2_OK", "TierTeam"),
            _make_tm_row("D8", "T2_LOW_PEER", "TierTeam"),
            _make_tm_row("D9", "T2_NO_SUB", "TierTeam"),
            # 1 working direct report (P5) + 1 NOT_WORKING direct report -> must be Tier 2 (>=4 Peers, >=1 Sub), NOT Tier 1!
            _make_tm_row("P5", "T2_RESIGNED_EXTRA", "TierTeam"),
            _make_tm_row("NW_RESIGNED", "T2_RESIGNED_EXTRA", "TierTeam"),
        ]
        # Give D1..D9 & P5 clean T3 baseline rows so we only test T1/T2/T3 targets explicitly
        me_rows = []
        # Tier 1 OK: 1 Peer + 1 Sup + 2 Subs = COMPLETED
        me_rows += [
            _make_eval_row("T1_OK", "P1", "Peer", emp_team="TierTeam"),
            _make_eval_row("T1_OK", "SUP", "Supervisor", emp_team="TierTeam"),
            _make_eval_row("T1_OK", "D1", "Subordinate", emp_team="TierTeam"),
            _make_eval_row("T1_OK", "D2", "Subordinate", emp_team="TierTeam"),
        ]
        # Tier 1 LOW PEER: 0 Peers + 1 Sup + 2 Subs = IN_PROGRESS (INSUFFICIENT_PEERS)
        me_rows += [
            _make_eval_row("T1_LOW_PEER", "SUP", "Supervisor", emp_team="TierTeam"),
            _make_eval_row("T1_LOW_PEER", "D3", "Subordinate", emp_team="TierTeam"),
            _make_eval_row("T1_LOW_PEER", "D4", "Subordinate", emp_team="TierTeam"),
        ]
        # Tier 1 LOW SUB: 1 Peer + 1 Sup + 1 Sub = IN_PROGRESS (INSUFFICIENT_SUBORDINATES)
        me_rows += [
            _make_eval_row("T1_LOW_SUB", "P1", "Peer", emp_team="TierTeam"),
            _make_eval_row("T1_LOW_SUB", "SUP", "Supervisor", emp_team="TierTeam"),
            _make_eval_row("T1_LOW_SUB", "D5", "Subordinate", emp_team="TierTeam"),
        ]
        # Tier 2 OK: 4 Peers + 1 Sup + 1 Sub = COMPLETED
        me_rows += [
            _make_eval_row("T2_OK", p, "Peer", emp_team="TierTeam")
            for p in ("P1", "P2", "P3", "P4")
        ] + [
            _make_eval_row("T2_OK", "SUP", "Supervisor", emp_team="TierTeam"),
            _make_eval_row("T2_OK", "D7", "Subordinate", emp_team="TierTeam"),
        ]
        # Tier 2 LOW PEER: 3 Peers + 1 Sup + 1 Sub = IN_PROGRESS (INSUFFICIENT_PEERS)
        me_rows += [
            _make_eval_row("T2_LOW_PEER", p, "Peer", emp_team="TierTeam")
            for p in ("P1", "P2", "P3")
        ] + [
            _make_eval_row("T2_LOW_PEER", "SUP", "Supervisor", emp_team="TierTeam"),
            _make_eval_row("T2_LOW_PEER", "D8", "Subordinate", emp_team="TierTeam"),
        ]
        # Tier 2 NO SUB: 4 Peers + 1 Sup + 0 Subs = IN_PROGRESS (INSUFFICIENT_SUBORDINATES)
        me_rows += [
            _make_eval_row("T2_NO_SUB", p, "Peer", emp_team="TierTeam")
            for p in ("P1", "P2", "P3", "P4")
        ] + [
            _make_eval_row("T2_NO_SUB", "SUP", "Supervisor", emp_team="TierTeam"),
        ]
        # Tier 2 with 1 working + 1 NOT_WORKING direct report: only 1 Peer -> must FAIL (>=4 required)
        me_rows += [
            _make_eval_row("T2_RESIGNED_EXTRA", "P1", "Peer", emp_team="TierTeam"),
            _make_eval_row("T2_RESIGNED_EXTRA", "SUP", "Supervisor", emp_team="TierTeam"),
            _make_eval_row("T2_RESIGNED_EXTRA", "P5", "Subordinate", emp_team="TierTeam"),
        ]
        # Tier 3 OK: 5 Peers + 1 Sup + 0 Subs = COMPLETED
        me_rows += [
            _make_eval_row("T3_OK", p, "Peer", emp_team="TierTeam")
            for p in ("P1", "P2", "P3", "P4", "P5")
        ] + [_make_eval_row("T3_OK", "SUP", "Supervisor", emp_team="TierTeam")]
        # Tier 3 LOW PEER: 4 Peers + 1 Sup + 0 Subs = IN_PROGRESS (INSUFFICIENT_PEERS)
        me_rows += [
            _make_eval_row("T3_LOW_PEER", p, "Peer", emp_team="TierTeam")
            for p in ("P1", "P2", "P3", "P4")
        ] + [_make_eval_row("T3_LOW_PEER", "SUP", "Supervisor", emp_team="TierTeam")]

        teams_data = [
            {
                "team_name": "TierTeam",
                "spreadsheet_id": "s_tier",
                "spreadsheet_url": "https://docs.google.com/spreadsheets/d/s_tier",
                "discovery_status": "REGISTERED",
                "access_status": "OK",
                "worksheet_status": "OK",
                "team_member_status": "OK",
                "master_evaluations_status": "OK",
                "df_team_member": pd.DataFrame(tm_rows),
                "df_master_evaluations": pd.DataFrame(me_rows),
            }
        ]
        # 1. Manual-subordinate mode (auto_derive_subordinates=False): strict Subordinate row check
        res_manual = run_collection_monitoring(
            teams_data=teams_data,
            working_ids=working_ids,
            evaluation_year="2026",
            evaluation_round=2,
            auto_derive_subordinates=False,
            now=datetime(2026, 12, 7, 19, 35, 0),
        )
        m = res_manual["reports"]["member_progress"].set_index("Employee ID")
        self.assertEqual(m.loc["T1_OK", "Overall Member Status"], "COMPLETED")
        self.assertEqual(m.loc["T1_LOW_PEER", "Peer Requirement Status"], "FAIL")
        self.assertEqual(m.loc["T1_LOW_PEER", "Overall Member Status"], "IN_PROGRESS")
        self.assertEqual(m.loc["T1_LOW_SUB", "Subordinate Requirement Status"], "FAIL")
        self.assertEqual(m.loc["T1_LOW_SUB", "Overall Member Status"], "IN_PROGRESS")

        self.assertEqual(m.loc["T2_OK", "Overall Member Status"], "COMPLETED")
        self.assertEqual(m.loc["T2_LOW_PEER", "Peer Requirement Status"], "FAIL")
        self.assertEqual(m.loc["T2_LOW_PEER", "Overall Member Status"], "IN_PROGRESS")
        self.assertEqual(m.loc["T2_NO_SUB", "Subordinate Requirement Status"], "FAIL")
        self.assertEqual(m.loc["T2_NO_SUB", "Overall Member Status"], "IN_PROGRESS")
        self.assertEqual(m.loc["T2_RESIGNED_EXTRA", "Peer Requirement Status"], "FAIL")
        self.assertEqual(m.loc["T2_RESIGNED_EXTRA", "Subordinate Requirement Status"], "PASS")

        self.assertEqual(m.loc["T3_OK", "Subordinate Requirement Status"], "N/A (PASS)")
        self.assertEqual(m.loc["T3_OK", "Overall Member Status"], "COMPLETED")
        self.assertEqual(m.loc["T3_LOW_PEER", "Peer Requirement Status"], "FAIL")
        self.assertEqual(m.loc["T3_LOW_PEER", "Overall Member Status"], "IN_PROGRESS")

        # 2. Default auto-derive mode (auto_derive_subordinates=True): T1_LOW_SUB & T2_NO_SUB pass
        # Subordinate requirements automatically from team_member hierarchy without INSUFFICIENT_SUBORDINATES
        res_auto = run_collection_monitoring(
            teams_data=teams_data,
            working_ids=working_ids,
            evaluation_year="2026",
            evaluation_round=2,
            now=datetime(2026, 12, 7, 19, 35, 0),
        )
        m_auto = res_auto["reports"]["member_progress"].set_index("Employee ID")
        self.assertEqual(m_auto.loc["T1_LOW_SUB", "Subordinate Requirement Status"], "PASS")
        self.assertEqual(m_auto.loc["T1_LOW_SUB", "Subordinate Count"], "2")
        self.assertEqual(m_auto.loc["T1_LOW_SUB", "Overall Member Status"], "COMPLETED")
        self.assertEqual(m_auto.loc["T2_NO_SUB", "Subordinate Requirement Status"], "PASS")
        self.assertEqual(m_auto.loc["T2_NO_SUB", "Subordinate Count"], "1")
        self.assertEqual(m_auto.loc["T2_NO_SUB", "Overall Member Status"], "COMPLETED")
        # Peer thresholds by org-chart tier still apply
        self.assertEqual(m_auto.loc["T1_LOW_PEER", "Peer Requirement Status"], "FAIL")
        self.assertEqual(m_auto.loc["T2_LOW_PEER", "Peer Requirement Status"], "FAIL")
        self.assertEqual(m_auto.loc["T3_LOW_PEER", "Peer Requirement Status"], "FAIL")

    def test_no_supervisor_exempt_team_completes_without_missing_supervisor(self):
        working_ids = {"KFP1-001", "P1", "P2", "P3", "P4", "P5"}
        tm_rows = [_make_tm_row("KFP1-001", "", "CEO")]
        me_rows = [
            _make_eval_row("KFP1-001", p, "Peer", emp_team="CEO")
            for p in ("P1", "P2", "P3", "P4", "P5")
        ]
        teams_data = [
            {
                "team_name": "CEO",
                "spreadsheet_id": "s_ceo",
                "spreadsheet_url": "https://docs.google.com/spreadsheets/d/s_ceo",
                "discovery_status": "REGISTERED",
                "access_status": "OK",
                "worksheet_status": "OK",
                "team_member_status": "OK",
                "master_evaluations_status": "OK",
                "df_team_member": pd.DataFrame(tm_rows),
                "df_master_evaluations": pd.DataFrame(me_rows),
            }
        ]
        res = run_collection_monitoring(
            teams_data=teams_data,
            working_ids=working_ids,
            evaluation_year="2026",
            evaluation_round=2,
            no_supervisor_teams=["CEO"],
            now=datetime(2026, 12, 8, 15, 0, 0),
        )
        m = res["reports"]["member_progress"].set_index("Employee ID")
        t = res["reports"]["project_tracker"].set_index("Team Name")
        self.assertEqual(m.loc["KFP1-001", "Supervisor Requirement Status"], "N/A (PASS)")
        self.assertEqual(m.loc["KFP1-001", "Overall Member Status"], "COMPLETED")
        self.assertEqual(t.loc["CEO", "Team Progress Status"], "COMPLETED")
        self.assertNotIn("MISSING_SUPERVISOR", set(res["reports"]["issue_details"]["Issue Type"]))

    def test_subordinates_in_master_evaluations_lower_peer_threshold(self):
        working_ids = {"G4A-258", "KFP1-001", "P1", "P2", "SUB1", "SUB2", "SUB3"}
        tm_rows = [_make_tm_row("G4A-258", "KFP1-001", "CEO")]
        me_rows = [
            _make_eval_row("G4A-258", "KFP1-001", "Supervisor", emp_team="CEO"),
            _make_eval_row("G4A-258", "P1", "Peer", emp_team="CEO"),
            _make_eval_row("G4A-258", "P2", "Peer", emp_team="CEO"),
            _make_eval_row("G4A-258", "SUB1", "Subordinate", emp_team="CEO"),
            _make_eval_row("G4A-258", "SUB2", "Subordinate", emp_team="CEO"),
            _make_eval_row("G4A-258", "SUB3", "Subordinate", emp_team="CEO"),
        ]
        teams_data = [
            {
                "team_name": "CEO",
                "spreadsheet_id": "s_ceo",
                "spreadsheet_url": "https://docs.google.com/spreadsheets/d/s_ceo",
                "discovery_status": "REGISTERED",
                "access_status": "OK",
                "worksheet_status": "OK",
                "team_member_status": "OK",
                "master_evaluations_status": "OK",
                "df_team_member": pd.DataFrame(tm_rows),
                "df_master_evaluations": pd.DataFrame(me_rows),
            }
        ]
        res = run_collection_monitoring(
            teams_data=teams_data,
            working_ids=working_ids,
            evaluation_year="2026",
            evaluation_round=2,
            no_supervisor_teams=["CEO"],
            now=datetime(2026, 12, 8, 15, 0, 0),
        )
        m = res["reports"]["member_progress"].set_index("Employee ID")
        self.assertEqual(m.loc["G4A-258", "Peer Requirement Status"], "PASS")
        self.assertEqual(m.loc["G4A-258", "Subordinate Requirement Status"], "PASS")
        self.assertEqual(m.loc["G4A-258", "Overall Member Status"], "COMPLETED")
        self.assertTrue(res["reports"]["issue_details"].empty)

    def test_team_registry_includes_three_newly_added_teams(self):
        registry = load_spreadsheet_registry()
        self.assertEqual(len(registry), 67)
        for team in ("Construction Engineering", "Ingredients", "Fresh Mango", "Laboratory"):
            self.assertIn(team, registry)

    def test_resolve_row_evaluation_round_strict_rules(self):
        self.assertEqual(resolve_row_evaluation_round({"evaluation_round": "2"}, None), (2, None))
        self.assertEqual(resolve_row_evaluation_round({"evaluation_round": "1"}, None), (1, None))
        self.assertEqual(
            resolve_row_evaluation_round({}, {"verified": False, "evaluation_round": 2}),
            (None, "UNVERIFIED_EVALUATION_ROUND"),
        )
        self.assertEqual(
            resolve_row_evaluation_round(
                {}, {"verified": True, "contains_multiple_rounds": True, "evaluation_round": 2}
            ),
            (None, "AMBIGUOUS_MULTI_ROUND_RECORD"),
        )
        self.assertEqual(
            resolve_row_evaluation_round(
                {}, {"verified": True, "contains_multiple_rounds": False, "evaluation_round": 2}
            ),
            (2, None),
        )
        self.assertEqual(normalize_relationship_type("Sabodinate"), ("Subordinate", True, "Sabodinate"))
        self.assertEqual(normalize_relationship_type("Unknown"), (None, False, "Unknown"))

    def test_reconcile_discovered_with_registry_and_local_preservation(self):
        recon = reconcile_discovered_with_registry(
            [
                {"team_name": "A", "spreadsheet_id": "id_a", "spreadsheet_title": "KFP_Team_Evaluations2_A", "spreadsheet_url": ""},
                {"team_name": "NewB", "spreadsheet_id": "id_b", "spreadsheet_title": "KFP_Team_Evaluations2_NewB", "spreadsheet_url": ""},
            ],
            {"A": {"spreadsheet_id": "id_a"}, "MissingC": {"spreadsheet_id": "id_c"}},
        )
        self.assertEqual(len(recon["unregistered"]), 1)
        self.assertEqual(len(recon["missing_from_drive"]), 1)

        with tempfile.TemporaryDirectory() as tmpdir:
            rdir = Path(tmpdir)
            m1 = run_collection_monitoring([], set(), now=datetime(2026, 12, 7, 15, 40, 0))
            m2 = run_collection_monitoring([], set(), now=datetime(2026, 12, 7, 15, 40, 0))
            p1 = save_monitoring_reports_locally(m1, rdir)
            p2 = save_monitoring_reports_locally(m2, rdir)
            for k in ("project_tracker", "member_progress", "issue_details", "team_member_sync", "run_history", "summary"):
                self.assertTrue(p1[k].exists())
                self.assertTrue(p2[k].exists())
                self.assertNotEqual(p1[k], p2[k])


class TestMonitoringPublisher(unittest.TestCase):
    def _sample_result(self):
        return run_collection_monitoring([], set(), now=datetime(2026, 12, 7, 15, 45, 0))

    def test_publisher_disabled_by_default(self):
        res = self._sample_result()
        mock_gc = MagicMock()
        out = publish_monitoring_reports_to_sheets(res, gc=mock_gc, report_spreadsheet_id="r_id")
        self.assertEqual(out["status"], "DISABLED")
        mock_gc.open_by_key.assert_not_called()

    def test_protected_tabs_refused(self):
        sh = MagicMock()
        df = pd.DataFrame([{"a": "1"}])
        for protected in REPORT_WORKSHEET_NAMES.values():
            with self.assertRaises(ValueError):
                replace_worksheet_snapshot(sh, protected, df)

    def test_snapshot_replacement_and_append_only_history_dedup(self):
        res = self._sample_result()
        store: dict[str, list[list[str]]] = {}

        def get_ws(name):
            ws = MagicMock()
            ws.row_count = 100
            ws.col_count = 30
            ws.get_all_values.side_effect = lambda: store.get(name, [])

            def fake_clear():
                store[name] = []

            def fake_update(values, range_name="A1", value_input_option="USER_ENTERED"):
                store[name] = [list(r) for r in values]

            def fake_append(values, value_input_option="USER_ENTERED"):
                store.setdefault(name, []).extend([list(r) for r in values])

            ws.clear.side_effect = fake_clear
            ws.update.side_effect = fake_update
            ws.append_rows.side_effect = fake_append
            return ws

        sh = MagicMock()
        sh.worksheet.side_effect = get_ws
        gc = MagicMock()
        gc.open_by_key.return_value = sh

        # First publish initializes all 5 monitoring tabs
        out1 = publish_monitoring_reports_to_sheets(
            res, gc=gc, report_spreadsheet_id="r_id", enable_sheets_upload=True
        )
        self.assertEqual(out1["status"], "PUBLISHED")
        self.assertEqual(out1["worksheets"]["run_history"]["status"], "initialized")
        self.assertEqual(len(store[MONITORING_WORKSHEET_NAMES["run_history"]]) - 1, 1)

        # Second publish with SAME run_id skips duplicate append in Monitoring_Run_History
        out2 = publish_monitoring_reports_to_sheets(
            res, gc=gc, report_spreadsheet_id="r_id", enable_sheets_upload=True
        )
        self.assertEqual(out2["worksheets"]["run_history"]["status"], "skipped_duplicate_run_id")
        self.assertEqual(len(store[MONITORING_WORKSHEET_NAMES["run_history"]]) - 1, 1)


class TestRateLimitRetryMechanism(unittest.TestCase):
    @staticmethod
    def _make_api_error(status_code: int, message: str) -> APIError:
        resp = MagicMock()
        resp.status_code = status_code
        resp.json.return_value = {"error": {"code": status_code, "message": message}}
        resp.text = message
        return APIError(resp)

    @staticmethod
    def _make_http_response(status_code: int, payload: dict | None = None, raise_exc: Exception | None = None):
        resp = MagicMock()
        resp.status_code = status_code
        resp.json.return_value = payload or {}
        if raise_exc is not None:
            resp.raise_for_status.side_effect = raise_exc
        else:
            resp.raise_for_status.return_value = None
        return resp

    def test_call_with_429_retry_until_success_beyond_five_attempts(self):
        attempts = {"count": 0}
        err_429 = self._make_api_error(429, "Quota exceeded for quota metric 'Read requests'")

        def flaky():
            attempts["count"] += 1
            if attempts["count"] <= 7:
                raise err_429
            return "ok"

        with patch("src.sheets_client.time.sleep") as mock_sleep:
            result = call_with_429_retry(flaky, retry_forever=True, initial_wait=5.0, max_wait=65.0)

        self.assertEqual(result, "ok")
        self.assertEqual(attempts["count"], 8)
        sleep_waits = [call.args[0] for call in mock_sleep.call_args_list]
        self.assertEqual(sleep_waits, [5.0, 10.0, 20.0, 40.0, 65.0, 65.0, 65.0])

    def test_call_with_429_retry_raises_non_429_immediately(self):
        err_403 = self._make_api_error(403, "The caller does not have permission")
        fn = MagicMock(side_effect=err_403)

        with patch("src.sheets_client.time.sleep") as mock_sleep:
            with self.assertRaises(APIError):
                call_with_429_retry(fn, retry_forever=True)

        self.assertEqual(fn.call_count, 1)
        mock_sleep.assert_not_called()

    def test_call_with_429_retry_retries_transient_503(self):
        err_503 = self._make_api_error(503, "The service is currently unavailable.")
        attempts = {"count": 0}

        def flaky_503():
            attempts["count"] += 1
            if attempts["count"] <= 2:
                raise err_503
            return "recovered"

        with patch("src.sheets_client.time.sleep") as mock_sleep:
            result = call_with_429_retry(flaky_503, retry_forever=True, initial_wait=5.0)

        self.assertEqual(result, "recovered")
        self.assertEqual(attempts["count"], 3)
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [5.0, 10.0])

    def test_read_spreadsheet_tabs_with_retry_handles_429_on_metadata_and_batch_get(self):
        meta_429 = self._make_http_response(429)
        meta_ok = self._make_http_response(
            200,
            {"sheets": [{"properties": {"title": "team_member"}}, {"properties": {"title": "master_evaluations"}}]},
        )
        batch_429 = self._make_http_response(429)
        batch_ok = self._make_http_response(
            200,
            {
                "valueRanges": [
                    {"values": [["user_id", "user_supervisor_id"], ["EMP001", "EMP002"]]},
                    {"values": [["employee_user_id", "evaluator_user_id"], ["EMP001", "EMP003"]]},
                ]
            },
        )

        gc = MagicMock()
        gc.http_client.request.side_effect = [meta_429, meta_ok, batch_429, batch_ok]

        with patch("src.sheets_client.time.sleep") as mock_sleep:
            tab_titles, tab_dfs = read_spreadsheet_tabs_with_retry(
                gc,
                "sid_123",
                ("team_member", "master_evaluations"),
                retry_forever=True,
                initial_wait=5.0,
            )

        self.assertEqual(tab_titles, {"team_member", "master_evaluations"})
        self.assertEqual(list(tab_dfs["team_member"].columns), ["user_id", "user_supervisor_id"])
        self.assertEqual(len(tab_dfs["team_member"]), 1)
        self.assertEqual(len(tab_dfs["master_evaluations"]), 1)
        self.assertEqual(mock_sleep.call_count, 2)

        # Missing tabs returns titles and empty DataFrame dict without batchGet
        meta_missing = self._make_http_response(200, {"sheets": [{"properties": {"title": "other_tab"}}]})
        gc_missing = MagicMock()
        gc_missing.http_client.request.return_value = meta_missing
        titles_only, dfs_empty = read_spreadsheet_tabs_with_retry(
            gc_missing,
            "sid_empty",
            ("team_member", "master_evaluations"),
        )
        self.assertEqual(titles_only, {"other_tab"})
        self.assertEqual(dfs_empty, {})
        self.assertEqual(gc_missing.http_client.request.call_count, 1)

    def test_fetch_team_spreadsheets_data_retries_429_and_fails_fast_on_403(self):
        drive_ok = self._make_http_response(
            200,
            {
                "files": [
                    {"id": "sid_ok", "name": "KFP_Team_Evaluations2_Alpha"},
                    {"id": "sid_403", "name": "KFP_Team_Evaluations2_Beta"},
                ]
            },
        )
        alpha_meta_429 = self._make_http_response(429)
        alpha_meta_ok = self._make_http_response(
            200,
            {"sheets": [{"properties": {"title": "team_member"}}, {"properties": {"title": "master_evaluations"}}]},
        )
        alpha_batch_ok = self._make_http_response(
            200,
            {
                "valueRanges": [
                    {"values": [["user_id"], ["EMP101"]]},
                    {"values": [["employee_user_id"], ["EMP101"]]},
                ]
            },
        )
        beta_403 = self._make_http_response(
            403,
            raise_exc=self._make_api_error(403, "Forbidden"),
        )

        gc = MagicMock()
        gc.http_client.request.side_effect = [
            drive_ok,
            alpha_meta_429,
            alpha_meta_ok,
            alpha_batch_ok,
            beta_403,
        ]
        registry = {
            "Alpha": {"spreadsheet_id": "sid_ok"},
            "Beta": {"spreadsheet_id": "sid_403"},
        }

        with patch("src.collection_monitoring.time.sleep") as mock_sleep:
            teams_data, _ = fetch_team_spreadsheets_data(
                gc,
                registry,
                retry_until_success=True,
                delay_seconds=1.5,
                show_progress=False,
            )

        by_team = {t["team_name"]: t for t in teams_data}
        self.assertEqual(by_team["Alpha"]["access_status"], "OK")
        self.assertEqual(len(by_team["Alpha"]["df_team_member"]), 1)
        self.assertEqual(by_team["Beta"]["access_status"], "FAILED")
        self.assertIn("403", by_team["Beta"]["error_message"])
        # 5.0s backoff sleep for alpha_meta_429 + 1.5s pacing sleep once between the 2 discovered spreadsheets
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [5.0, 1.5])


class TestNameAlignmentAndDuplicates(unittest.TestCase):
    def test_broken_and_blank_names_block_completion_while_mismatches_warn_with_expected_actual(self):
        working_ids = {"E1", "E2", "E3", "P1", "P2", "P3", "P4", "P5", "S1", "X1"}

        # Alpha team_member: E1 valid, E2 has #REF!, E3 has blank name, X1 shares E1's name (duplicate roster name)
        tm_alpha = pd.DataFrame([
            _make_tm_row("E1", "S1", "Alpha"),
            {**_make_tm_row("E2", "S1", "Alpha"), "user_eng_name": "#REF!"},
            {**_make_tm_row("E3", "S1", "Alpha"), "user_eng_name": ""},
            {**_make_tm_row("X1", "S1", "Alpha"), "user_eng_name": "  name   e1 "},
        ])
        # Beta team_member holds cross-team evaluator P5 and supervisor S1 with official names
        tm_beta = pd.DataFrame([
            _make_tm_row("P1", "S1", "Beta"),
            _make_tm_row("P2", "S1", "Beta"),
            _make_tm_row("P3", "S1", "Beta"),
            _make_tm_row("P4", "S1", "Beta"),
            _make_tm_row("P5", "S1", "Beta"),
            _make_tm_row("S1", "", "Beta"),
        ])

        # E1 has 5 Peers + 1 Sup:
        # - whitespace/casing diff on E1's own name ("  name   e1 ") -> should NOT flag mismatch!
        # - spelling mismatch on evaluator P2 ("Wrong Name P2") -> EVALUATOR_NAME_MISMATCH (non-blocking)
        # - cross-team evaluator P5 matches Beta's team_member ("Name P5")
        # - cross-role duplicate pair: P1 appears as both Peer and Supervisor? No, keep E1 clean on counts,
        #   put cross-role duplicate on E3 or E1 with extra row.
        e1_rows = [
            {**_make_eval_row("E1", "P1", "Peer"), "employee_name": "  name   e1 "},
            {**_make_eval_row("E1", "P2", "Peer"), "evaluator_name": "Wrong Name P2"},
            _make_eval_row("E1", "P3", "Peer"),
            _make_eval_row("E1", "P4", "Peer"),
            _make_eval_row("E1", "P5", "Peer", eval_team="Beta"),
            _make_eval_row("E1", "S1", "Supervisor"),
        ]
        # E2 has broken employee_name (#REF!) and broken evaluator_name (#ERROR!) -> blocks COMPLETED
        e2_rows = [
            {**_make_eval_row("E2", "P1", "Peer"), "employee_name": "#REF!"},
            {**_make_eval_row("E2", "P2", "Peer"), "evaluator_name": "#ERROR!"},
            _make_eval_row("E2", "P3", "Peer"),
            _make_eval_row("E2", "P4", "Peer"),
            _make_eval_row("E2", "P5", "Peer", eval_team="Beta"),
            _make_eval_row("E2", "S1", "Supervisor"),
        ]
        # E3 has blank evaluator_name on P1, plus P1 also listed as Supervisor (cross-role duplicate pair),
        # and spelling mismatch on employee_name ("Name E3 Typo")
        e3_rows = [
            {**_make_eval_row("E3", "P1", "Peer"), "evaluator_name": "", "employee_name": "Name E3 Typo"},
            _make_eval_row("E3", "P1", "Supervisor"),
            _make_eval_row("E3", "P2", "Peer"),
            _make_eval_row("E3", "P3", "Peer"),
            _make_eval_row("E3", "P4", "Peer"),
            _make_eval_row("E3", "P5", "Peer", eval_team="Beta"),
        ]

        teams_data = [
            {
                "team_name": "Alpha",
                "spreadsheet_id": "s_alpha",
                "spreadsheet_url": "https://docs.google.com/spreadsheets/d/s_alpha",
                "discovery_status": "REGISTERED",
                "access_status": "OK",
                "worksheet_status": "OK",
                "team_member_status": "OK",
                "master_evaluations_status": "OK",
                "df_team_member": tm_alpha,
                "df_master_evaluations": pd.DataFrame(e1_rows + e2_rows + e3_rows),
            },
            {
                "team_name": "Beta",
                "spreadsheet_id": "s_beta",
                "spreadsheet_url": "https://docs.google.com/spreadsheets/d/s_beta",
                "discovery_status": "REGISTERED",
                "access_status": "OK",
                "worksheet_status": "OK",
                "team_member_status": "OK",
                "master_evaluations_status": "OK",
                "df_team_member": tm_beta,
                "df_master_evaluations": pd.DataFrame(columns=list(e1_rows[0].keys())),
            },
        ]

        res = run_collection_monitoring(
            teams_data=teams_data,
            working_ids=working_ids,
            evaluation_year="2026",
            evaluation_round=2,
            auto_derive_subordinates=True,
            fallback_names={"E2": "Official E2 Name", "E3": "Official E3 Name"},
            now=datetime(2026, 12, 10, 9, 30, 0),
        )
        df_members = res["reports"]["member_progress"].set_index("Employee ID")
        df_issues = res["reports"]["issue_details"]

        # E1: only has EVALUATOR_NAME_MISMATCH (non-blocking) -> remains COMPLETED, whitespace/casing ignored
        self.assertEqual(df_members.loc["E1", "Collection Status"], "COMPLETED")
        self.assertIn("EVALUATOR_NAME_MISMATCH", df_members.loc["E1", "Issue Description"])
        self.assertNotIn("EMPLOYEE_NAME_MISMATCH", df_members.loc["E1", "Issue Description"])

        # E2: BROKEN_ROSTER_NAME, BROKEN_EMPLOYEE_NAME, BROKEN_EVALUATOR_NAME -> blocks COMPLETED
        self.assertEqual(df_members.loc["E2", "Collection Status"], "IN_PROGRESS")
        self.assertIn("BROKEN_ROSTER_NAME", df_members.loc["E2", "Issue Description"])
        self.assertIn("BROKEN_EMPLOYEE_NAME", df_members.loc["E2", "Issue Description"])
        self.assertIn("BROKEN_EVALUATOR_NAME", df_members.loc["E2", "Issue Description"])

        # E3: BLANK_ROSTER_NAME, BLANK_EVALUATOR_NAME -> blocks COMPLETED
        self.assertEqual(df_members.loc["E3", "Collection Status"], "IN_PROGRESS")
        self.assertIn("BLANK_ROSTER_NAME", df_members.loc["E3", "Issue Description"])
        self.assertIn("BLANK_EVALUATOR_NAME", df_members.loc["E3", "Issue Description"])
        self.assertIn("DUPLICATE_EVALUATOR_PAIR", df_members.loc["E3", "Issue Description"])

        # Verify Expected Value vs Actual Value on Issue Details
        e1_mismatch = df_issues[
            (df_issues["Employee ID"] == "E1") & (df_issues["Issue Type"] == "EVALUATOR_NAME_MISMATCH")
        ].iloc[0]
        self.assertEqual(e1_mismatch["Expected Value"], "Name P2")
        self.assertEqual(e1_mismatch["Actual Value"], "Wrong Name P2")

        e2_broken = df_issues[
            (df_issues["Employee ID"] == "E2") & (df_issues["Issue Type"] == "BROKEN_ROSTER_NAME")
        ].iloc[0]
        self.assertEqual(e2_broken["Expected Value"], "Official E2 Name")
        self.assertEqual(e2_broken["Actual Value"], "#REF!")

        dup_roster_name = df_issues[df_issues["Issue Type"] == "DUPLICATE_ROSTER_NAME"]
        self.assertEqual(len(dup_roster_name), 1)
        self.assertIn("E1, X1", dup_roster_name.iloc[0]["Actual Value"])

        # Verify filter_issue_details finds #REF! and Expected Value
        from src.monitoring_dashboard import filter_issue_details
        self.assertGreaterEqual(len(filter_issue_details(df_issues, search_query="#REF!")), 2)
        self.assertGreaterEqual(len(filter_issue_details(df_issues, search_query="Official E2 Name")), 1)

    def test_trimmed_supervisor_header_and_missing_supervisor_column_diagnostics(self):
        working_ids = {"E1", "P1", "P2", "P3", "P4", "P5", "S1"}
        tm_trimmed = pd.DataFrame([_make_tm_row("E1", "S1", "Alpha")]).rename(
            columns={"user_supervisor_id": "user_supervisor_id "}
        )
        me_clean = pd.DataFrame([
            _make_eval_row("E1", p, "Peer") for p in ("P1", "P2", "P3", "P4", "P5")
        ] + [_make_eval_row("E1", "S1", "Supervisor")])

        teams_trimmed = [{
            "team_name": "Alpha",
            "spreadsheet_id": "s_alpha",
            "spreadsheet_url": "https://docs.google.com/spreadsheets/d/s_alpha",
            "discovery_status": "REGISTERED",
            "access_status": "OK",
            "worksheet_status": "OK",
            "team_member_status": "OK",
            "master_evaluations_status": "OK",
            "df_team_member": tm_trimmed,
            "df_master_evaluations": me_clean,
        }]
        res_ok = run_collection_monitoring(
            teams_data=teams_trimmed,
            working_ids=working_ids,
            evaluation_year="2026",
            evaluation_round=2,
            auto_derive_subordinates=True,
            now=datetime(2026, 12, 10, 10, 10, 0),
        )
        self.assertTrue(res_ok["global_roster_complete"])
        self.assertEqual(res_ok["reports"]["project_tracker"].iloc[0]["Team Progress Status"], "COMPLETED")
        self.assertNotIn(
            "UNRESOLVED_SUBORDINATE_APPLICABILITY",
            set(res_ok["reports"]["issue_details"]["Issue Type"]),
        )

        # Missing user_supervisor_id on BrokenTeam must emit INVALID_HEADER and name BrokenTeam in UNRESOLVED_SUBORDINATE_APPLICABILITY
        tm_missing_sup = pd.DataFrame([_make_tm_row("S1", "", "BrokenTeam")]).drop(columns=["user_supervisor_id"])
        teams_with_broken = teams_trimmed + [{
            "team_name": "BrokenTeam",
            "spreadsheet_id": "s_broken",
            "spreadsheet_url": "https://docs.google.com/spreadsheets/d/s_broken",
            "discovery_status": "REGISTERED",
            "access_status": "OK",
            "worksheet_status": "OK",
            "team_member_status": "OK",
            "master_evaluations_status": "OK",
            "df_team_member": tm_missing_sup,
            "df_master_evaluations": pd.DataFrame(columns=list(me_clean.columns)),
        }]
        res_broken = run_collection_monitoring(
            teams_data=teams_with_broken,
            working_ids=working_ids,
            evaluation_year="2026",
            evaluation_round=2,
            auto_derive_subordinates=True,
            now=datetime(2026, 12, 10, 10, 10, 0),
        )
        self.assertFalse(res_broken["global_roster_complete"])
        issues_df = res_broken["reports"]["issue_details"]
        inv_hdr = issues_df[(issues_df["Team"] == "BrokenTeam") & (issues_df["Issue Type"] == "INVALID_HEADER")]
        self.assertEqual(len(inv_hdr), 1)
        self.assertIn("user_supervisor_id", inv_hdr.iloc[0]["Description"])

        unres = issues_df[issues_df["Issue Type"] == "UNRESOLVED_SUBORDINATE_APPLICABILITY"]
        self.assertGreaterEqual(len(unres), 1)
        self.assertIn("BrokenTeam (missing user_supervisor_id)", unres.iloc[0]["Description"])


if __name__ == "__main__":
    unittest.main()
