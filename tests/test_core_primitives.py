"""Offline unit tests for src/core primitives, facade re-exports, and import acyclicity."""

import ast
from pathlib import Path
import tempfile
import unittest

from src.config import (
    ACCOUNT_SPREADSHEET_ID,
    CHECKPOINT_SPREADSHEET_ID,
    COLLECTED_CACHE_SPREADSHEET_ID,
    EXPORT_TARGET_SPREADSHEET_ID,
    FINAL_MASTER_SPREADSHEET_ID,
    REPORT_SPREADSHEET_ID,
    SOURCE_SPREADSHEET_ID,
    TARGET_SPREADSHEET_ID,
    TEMPLATE_SPREADSHEET_ID,
)
from src.core import (
    NON_WORKING_STATUS_VALUES,
    assert_admin_role,
    assert_not_protected_system_spreadsheet,
    classify_employment_status,
    col_index_to_letter,
    is_broken_formula_text,
    is_template_or_empty_evaluation_row,
    normalize_person_name,
    normalize_relationship_type,
    safe_non_overwriting_path,
    validate_employee_id,
    validate_name_against_roster,
)
from src.core.identifiers import _ParsedCell


class TestCoreAuthAndSheetsUtils(unittest.TestCase):
    def test_assert_admin_role_allows_admin_and_blocks_others(self):
        assert_admin_role("admin", "protected action")
        for role in (None, "", "viewer", "ADMIN", "editor"):
            with self.assertRaises(PermissionError):
                assert_admin_role(role, "protected action")

    def test_col_index_to_letter_boundaries(self):
        self.assertEqual(col_index_to_letter(0), "A")
        self.assertEqual(col_index_to_letter(13), "N")
        self.assertEqual(col_index_to_letter(25), "Z")
        self.assertEqual(col_index_to_letter(26), "AA")
        self.assertEqual(col_index_to_letter(27), "AB")
        self.assertEqual(col_index_to_letter(51), "AZ")
        self.assertEqual(col_index_to_letter(52), "BA")
        with self.assertRaises(ValueError):
            col_index_to_letter(-1)

    def test_assert_not_protected_system_spreadsheet_blocks_all_system_ids(self):
        system_ids = [
            FINAL_MASTER_SPREADSHEET_ID,
            TARGET_SPREADSHEET_ID,
            EXPORT_TARGET_SPREADSHEET_ID,
            CHECKPOINT_SPREADSHEET_ID,
            REPORT_SPREADSHEET_ID,
            ACCOUNT_SPREADSHEET_ID,
            COLLECTED_CACHE_SPREADSHEET_ID,
            SOURCE_SPREADSHEET_ID,
            TEMPLATE_SPREADSHEET_ID,
        ]
        non_empty_ids = [sid for sid in system_ids if str(sid or "").strip()]
        self.assertGreater(len(non_empty_ids), 0)
        for sid in non_empty_ids:
            with self.assertRaises(PermissionError):
                assert_not_protected_system_spreadsheet(sid)
        # Non-system team spreadsheet IDs pass cleanly
        assert_not_protected_system_spreadsheet("team_sheet_synthetic_12345")

    def test_safe_non_overwriting_path_never_clobbers_existing_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p1 = safe_non_overwriting_path(root, "report", ".csv", "RUN_20260405_ABC123")
            self.assertEqual(p1.name, "report.csv")
            p1.write_text("v1", encoding="utf-8")

            p2 = safe_non_overwriting_path(root, "report", ".csv", "RUN_20260405_ABC123")
            self.assertEqual(p2.name, "report_ABC123.csv")
            p2.write_text("v2", encoding="utf-8")

            p3 = safe_non_overwriting_path(root, "report", ".csv", "RUN_20260405_ABC123")
            self.assertEqual(p3.name, "report_ABC123_1.csv")
            self.assertEqual(p1.read_text(encoding="utf-8"), "v1")
            self.assertEqual(p2.read_text(encoding="utf-8"), "v2")


class TestCoreIdentifiers(unittest.TestCase):
    def test_validate_employee_id_and_employment_classification(self):
        self.assertEqual(validate_employee_id("00123"), ("00123", None))
        self.assertEqual(validate_employee_id("kfp1-001"), ("KFP1-001", None))
        self.assertEqual(validate_employee_id(""), (None, "BLANK"))
        self.assertEqual(validate_employee_id("1.23E+05"), (None, "AMBIGUOUS_NUMERIC_ID"))
        self.assertEqual(validate_employee_id("123.0"), (None, "AMBIGUOUS_NUMERIC_ID"))
        self.assertEqual(validate_employee_id("#N/A"), (None, "MALFORMED_EMPLOYEE_ID"))
        self.assertEqual(
            validate_employee_id(_ParsedCell("", is_formula_no_cache=True)),
            (None, "FORMULA_NO_CACHE"),
        )

        working = {"00123", "KFP1-001"}
        self.assertEqual(classify_employment_status("00123", working), "WORKING")
        self.assertEqual(classify_employment_status("KFP1-999", working), "NOT_WORKING")
        self.assertEqual(classify_employment_status("#REF!", working), "UNKNOWN")

    def test_normalize_relationship_type_and_template_row_detection(self):
        self.assertEqual(normalize_relationship_type("Peer"), ("Peer", False, "Peer"))
        self.assertEqual(normalize_relationship_type("Suppervisor"), ("Supervisor", True, "Suppervisor"))
        self.assertEqual(normalize_relationship_type("Sabodinate"), ("Subordinate", True, "Sabodinate"))
        self.assertEqual(normalize_relationship_type("Friend"), (None, False, "Friend"))
        self.assertEqual(normalize_relationship_type(float("nan")), (None, False, ""))

        self.assertTrue(is_template_or_empty_evaluation_row({"employee_user_id": "", "evaluator_user_id": ""}))
        self.assertTrue(
            is_template_or_empty_evaluation_row(
                {"employee_user_id": "employee_user_id", "evaluator_user_id": "E002"}
            )
        )
        self.assertTrue(
            is_template_or_empty_evaluation_row({"employee_user_id": "Example", "evaluator_user_id": "E002"})
        )
        self.assertFalse(
            is_template_or_empty_evaluation_row({"employee_user_id": "E001", "evaluator_user_id": "E002"})
        )

    def test_name_validation_and_broken_formula_detection(self):
        for token in ("#REF!", "#N/A", "#ERROR!", "#VALUE!", "  #ref!  "):
            self.assertTrue(is_broken_formula_text(token))
        self.assertFalse(is_broken_formula_text("YIM SAOVIN"))
        self.assertFalse(is_broken_formula_text(None))
        self.assertFalse(is_broken_formula_text(float("nan")))

        self.assertEqual(normalize_person_name("  YIM   SAOVIN  "), "YIM SAOVIN")
        self.assertEqual(normalize_person_name("nan"), "")

        self.assertEqual(
            validate_name_against_roster("  yim   saovin ", "YIM SAOVIN"),
            (None, "yim saovin", "YIM SAOVIN"),
        )
        self.assertEqual(
            validate_name_against_roster("#REF!", "YIM SAOVIN"),
            ("BROKEN_NAME", "#REF!", "YIM SAOVIN"),
        )
        self.assertEqual(
            validate_name_against_roster("   ", "YIM SAOVIN"),
            ("BLANK_NAME", "", "YIM SAOVIN"),
        )
        self.assertEqual(
            validate_name_against_roster("YIM SOVIN", "YIM SAOVIN"),
            ("NAME_MISMATCH", "YIM SOVIN", "YIM SAOVIN"),
        )


class TestFacadeReExportsAndAcyclicity(unittest.TestCase):
    def test_legacy_module_facades_reexport_canonical_core_primitives(self):
        import src.account_data as account_data
        import src.collection_monitoring as collection_monitoring
        import src.configure_dashboard as configure_dashboard
        import src.formalize_dashboard as formalize_dashboard
        import src.reporting as reporting
        import src.sheets_client as sheets_client
        import src.team_collection as team_collection
        import src.ui.components as ui_components

        self.assertIs(account_data.validate_employee_id, validate_employee_id)
        self.assertIs(account_data.classify_employment_status, classify_employment_status)
        self.assertIs(collection_monitoring.normalize_relationship_type, normalize_relationship_type)
        self.assertIs(collection_monitoring._excel_col_letter, col_index_to_letter)
        self.assertIs(collection_monitoring._safe_non_overwriting_path, safe_non_overwriting_path)
        self.assertIs(configure_dashboard.assert_admin_role, assert_admin_role)
        self.assertIs(formalize_dashboard.assert_admin_role, assert_admin_role)
        self.assertIs(formalize_dashboard.normalize_relationship_type, normalize_relationship_type)
        self.assertIs(formalize_dashboard._NON_WORKING_STATUS_VALUES, NON_WORKING_STATUS_VALUES)
        self.assertIs(reporting._unique_report_path, safe_non_overwriting_path)
        self.assertIs(sheets_client._assert_not_protected_system_spreadsheet, assert_not_protected_system_spreadsheet)
        self.assertIs(sheets_client._col_index_to_letter, col_index_to_letter)
        self.assertIs(sheets_client._NON_WORKING_ROSTER_STATUSES, NON_WORKING_STATUS_VALUES)
        self.assertIs(team_collection.is_template_or_empty_evaluation_row, is_template_or_empty_evaluation_row)
        self.assertIs(ui_components.require_admin, assert_admin_role)

    def test_src_and_app_import_graph_has_zero_cycles(self):
        project_root = Path(__file__).resolve().parent.parent
        py_files = [project_root / "app.py"] + sorted((project_root / "src").rglob("*.py"))

        edges: dict[str, set[str]] = {}
        for py_file in py_files:
            rel = py_file.relative_to(project_root).with_suffix("").as_posix().replace("/", ".")
            if rel.endswith(".__init__"):
                rel = rel[:-9]
            tree = ast.parse(py_file.read_text(encoding="utf-8"))
            imports: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("src"):
                    imports.add(node.module)
            edges[rel] = imports

        cycles: list[tuple[str, ...]] = []
        visited: set[str] = set()

        def _dfs(node: str, path: list[str]) -> None:
            for nxt in sorted(edges.get(node, set())):
                if nxt in path:
                    idx = path.index(nxt)
                    cycles.append(tuple(path[idx:] + [nxt]))
                elif nxt not in visited:
                    _dfs(nxt, path + [nxt])
            visited.add(node)

        for mod in sorted(edges):
            if mod not in visited:
                _dfs(mod, [mod])

        self.assertEqual(cycles, [], f"Circular imports detected: {cycles}")


if __name__ == "__main__":
    unittest.main()
