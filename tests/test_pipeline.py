"""Offline unit tests for the refactored 360-degree evaluation modules."""

from datetime import datetime
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import pandas as pd

from src.admin_cleanup import cleanup_kfp_team_spreadsheets
from src.config import (
    EVALUATION_COLUMNS,
    FINAL_MASTER_EXPORT_COLUMNS,
    OFFICIAL_EXPECTED_COLUMNS,
    RAW_EXPORT_COLUMNS,
    REPORT_WORKSHEET_NAMES,
    STANDARDIZED_USER_COLUMNS,
)
from src.data_cleaning import (
    clean_and_rename_dataframe,
    clean_official_users,
    create_unique_standardized_users,
    detect_language,
    get_missing_official_users,
    merge_missing_into_standardized,
    replace_qc_label,
    standardize_missing_org_fields,
)
from src.export_builder import (
    build_master_export_dataframe,
    save_local_export_backup,
    upload_master_export_a_to_n,
)
from src.master_reconciliation import (
    load_master_checkpoints,
    reconcile_master_evaluations,
    save_master_checkpoints,
)
from src.registry import load_spreadsheet_registry, save_spreadsheet_registry
from src.relationships import (
    build_standardized_relationship_dataframe,
    build_standardized_subordinate_dataframe_from_standard,
    build_standardized_supervisor_dataframe_from_standard,
    combine_all_evaluation_relationships,
    reconstruct_raw_format,
)
from src.reporting import (
    generate_run_context,
    save_and_publish_execution_reports,
)
from src.sheets_client import (
    append_dataframe_to_worksheet,
    call_with_429_retry,
    extract_sheet_id,
    read_source,
    resolve_spreadsheet_id,
)
from src.team_collection import (
    collect_all_team_evaluations,
    is_template_or_empty_evaluation_row,
    validate_collected_team_data,
)
from src.team_distribution import (
    build_evaluation_formula_rows,
    build_project_summary,
    build_team_member_formula_rows,
)


class TestConfigAndRegistry(unittest.TestCase):
    def test_real_registry_loads_read_only(self):
        registry = load_spreadsheet_registry()
        self.assertIsInstance(registry, dict)
        self.assertGreater(len(registry), 0)

    def test_registry_roundtrip_and_invalid_json(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            reg_path = Path(tmpdir) / "reg.json"
            self.assertEqual(load_spreadsheet_registry(reg_path), {})

            sample = {"Team A": {"spreadsheet_id": "abc123", "spreadsheet_title": "T_A"}}
            save_spreadsheet_registry(sample, reg_path)
            self.assertEqual(load_spreadsheet_registry(reg_path), sample)

            reg_path.write_text("{bad json", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                load_spreadsheet_registry(reg_path)


class TestSheetsClient(unittest.TestCase):
    def test_extract_sheet_id(self):
        url = "https://docs.google.com/spreadsheets/d/12_j4GeIyKhWmRw7RBLNv0j06IY0vgXs5EEMzwjlGxcY/edit#gid=0"
        self.assertEqual(
            extract_sheet_id(url),
            "12_j4GeIyKhWmRw7RBLNv0j06IY0vgXs5EEMzwjlGxcY",
        )
        self.assertIsNone(extract_sheet_id(""))
        self.assertIsNone(extract_sheet_id(None))

    def test_resolve_spreadsheet_id(self):
        gc = MagicMock()
        registry = {"Alpha": {"spreadsheet_id": "reg_id_1"}}

        self.assertEqual(
            resolve_spreadsheet_id(
                {"team_name": "Alpha", "google_sheet_link": "https://docs.google.com/spreadsheets/d/url_id_1/edit"},
                gc,
                registry,
            ),
            "url_id_1",
        )
        self.assertEqual(
            resolve_spreadsheet_id(
                {"team_name": "Alpha", "google_sheet_link": ""},
                gc,
                registry,
            ),
            "reg_id_1",
        )

    def test_read_source(self):
        ws = MagicMock()
        ws.get_all_values.return_value = [["col1", "col2"], ["a", "b"]]
        sh = MagicMock()
        sh.get_worksheet_by_id.return_value = ws

        df = read_source(123, sh)
        self.assertEqual(list(df.columns), ["col1", "col2"])
        self.assertEqual(len(df), 1)

        sh.get_worksheet_by_id.return_value = None
        with self.assertRaises(ValueError):
            read_source(999, sh)

    @patch("src.sheets_client.time.sleep", return_value=None)
    def test_call_with_429_retry(self, _mock_sleep):
        from gspread.exceptions import APIError

        resp = MagicMock()
        resp.status_code = 429
        resp.text = "429 Quota exceeded"
        resp.json.return_value = {"error": {"code": 429, "message": "429 Quota exceeded"}}
        err = APIError(resp)

        calls = {"count": 0}

        def flaky():
            calls["count"] += 1
            if calls["count"] < 2:
                raise err
            return "ok"

        self.assertEqual(call_with_429_retry(flaky, max_retries=3), "ok")
        self.assertEqual(calls["count"], 2)


class TestDataCleaning(unittest.TestCase):
    def _sample_official(self) -> pd.DataFrame:
        rows = [
            ["FP1", "E1", "", "សុខ", "Sok", "M", "KH", "1990", "36", "2020", "", "HQ", "B1", "", "Ops", "QC", "Staff"],
            ["FP2", "E2", "", "ចាន់", "Chan", "F", "KH", "1988", "38", "2018", "", "HQ", "B1", "", "Ops", "QC", "Lead"],
            ["FP3", "E3", "", "លី", "Ly", "M", "KH", "1995", "31", "2022", "", "HQ", "B1", "", "Sales", "Sales A", "Rep"],
            ["", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "", ""],
        ]
        return clean_official_users(pd.DataFrame(rows, columns=[f"c{i}" for i in range(17)]))

    def _sample_raw(self) -> pd.DataFrame:
        cols = [
            "No", "ID", "Name ", "Position", "Unit", "Club", "Team",
            "ID Supervisor", "Supervisor's name ", "NO", "ID Peer",
            "Name peer (English)", "Club", "Team",
        ]
        rows = [
            [1, "E1", "Sok", "Staff", "Ops", "C1", "QC", "E2", "Chan", "", "E3", "Ly", "C2", "Sales A"],
            [2, "E2", "Chan", "Lead", "Ops", "C1", "QC", "", "", "", "E1", "Sok", "C1", "QC"],
        ]
        return clean_and_rename_dataframe(pd.DataFrame(rows, columns=cols))

    def test_clean_and_rename_dataframe(self):
        df = self._sample_raw()
        self.assertIn("employee_id", df.columns)
        self.assertIn("employee_club", df.columns)
        self.assertIn("employee_team", df.columns)
        self.assertIn("peer_club", df.columns)
        self.assertIn("peer_team", df.columns)
        self.assertIn("no", df.columns)

    def test_clean_official_users_validation(self):
        df_off = self._sample_official()
        self.assertEqual(list(df_off.columns), OFFICIAL_EXPECTED_COLUMNS)
        self.assertEqual(len(df_off), 3)

        with self.assertRaises(ValueError):
            clean_official_users(pd.DataFrame([[1, 2]], columns=["a", "b"]))

    def test_create_unique_standardized_users_and_qc_and_missing(self):
        df_off = self._sample_official()
        df_raw = self._sample_raw()

        df_std = create_unique_standardized_users(df_raw, df_off)
        self.assertEqual(list(df_std.columns), STANDARDIZED_USER_COLUMNS)
        self.assertEqual(len(df_std), 3)

        e1 = df_std[df_std["user_id"] == "E1"].iloc[0]
        self.assertEqual(e1["supervisor_name"], "Chan (ចាន់)")
        self.assertEqual(e1["team"], "QC")

        df_std_qc = replace_qc_label(df_std, ["team", "club"])
        self.assertEqual(df_std_qc[df_std_qc["user_id"] == "E1"].iloc[0]["team"], "Quality Control")

        df_missing_filled = standardize_missing_org_fields(df_std_qc)
        e3 = df_missing_filled[df_missing_filled["user_id"] == "E3"].iloc[0]
        self.assertEqual(e3["club"], "Not applicable")

        df_missing = get_missing_official_users(df_off, df_std[df_std["user_id"] != "E3"], drop_last_row=False)
        self.assertEqual(list(df_missing["id"]), ["E3"])

        df_merged = merge_missing_into_standardized(df_std[df_std["user_id"] != "E3"], df_off, drop_last_row=False)
        self.assertEqual(set(df_merged["user_id"]), {"E1", "E2", "E3"})

    def test_detect_language(self):
        self.assertEqual(detect_language("កោះ សិលាបូពា៍"), "Khmer")
        self.assertEqual(detect_language("Koh Silabopear"), "English")
        self.assertEqual(detect_language("Koh Silabopear", non_khmer_label="English/Non-Khmer"), "English/Non-Khmer")
        self.assertEqual(detect_language(""), "Unknown")
        self.assertEqual(detect_language(None), "Unknown")


class TestRelationships(unittest.TestCase):
    def setUp(self):
        self.df_std = pd.DataFrame([
            {
                "user_id": "E1",
                "user_kh_name": "សុខ",
                "user_eng_name": "Sok",
                "user_supervisor_id": "E2",
                "supervisor_name": "Chan (ចាន់)",
                "role": "Staff",
                "club": "C1",
                "team": "Quality Control",
                "unit": "Ops",
                "status": "working",
            },
            {
                "user_id": "E2",
                "user_kh_name": "ចាន់",
                "user_eng_name": "Chan",
                "user_supervisor_id": "",
                "supervisor_name": "",
                "role": "Lead",
                "club": "C1",
                "team": "Quality Control",
                "unit": "Ops",
                "status": "working",
            },
            {
                "user_id": "E3",
                "user_kh_name": "លី",
                "user_eng_name": "Ly",
                "user_supervisor_id": "E2",
                "supervisor_name": "Chan (ចាន់)",
                "role": "Staff",
                "club": "C1",
                "team": "Quality Control",
                "unit": "Ops",
                "status": "working",
            },
        ])
        self.df_raw = pd.DataFrame([
            {"employee_id": "E1", "id_supervisor": "E2", "id_peer": "E3"},
            {"employee_id": "E1", "id_supervisor": "E2", "id_peer": "E1"},  # self-eval skipped
        ])

    def test_relationship_pipeline_and_reconstruction(self):
        df_peer = build_standardized_relationship_dataframe(self.df_raw, self.df_std)
        self.assertEqual(len(df_peer), 1)
        self.assertEqual(df_peer.iloc[0]["relationship_type"], "Peer")

        df_sub = build_standardized_subordinate_dataframe_from_standard(self.df_std)
        self.assertEqual(len(df_sub), 2)
        self.assertTrue((df_sub["employee_user_id"] == "E2").all())

        df_sup = build_standardized_supervisor_dataframe_from_standard(self.df_std)
        self.assertEqual(len(df_sup), 2)
        self.assertTrue((df_sup["peer_user_id"] == "E2").all())

        df_master = combine_all_evaluation_relationships(df_peer, df_sup, df_sub, self.df_std)
        self.assertEqual(len(df_master), 5)
        self.assertIn("employee_team", df_master.columns)

        df_recon = reconstruct_raw_format(df_master, self.df_std)
        self.assertEqual(list(df_recon.columns), RAW_EXPORT_COLUMNS)
        self.assertEqual(len(df_recon), 5)


class TestTeamDistributionAndCleanup(unittest.TestCase):
    def test_formula_builders_and_summary(self):
        df_members = pd.DataFrame([{"user_id": "E1"}])
        tm_rows = build_team_member_formula_rows(df_members, extra_rows=2)
        self.assertEqual(tm_rows[0], STANDARDIZED_USER_COLUMNS)
        self.assertEqual(len(tm_rows), 4)  # 1 header + 1 member + 2 extra
        self.assertIn("XLOOKUP(A2", tm_rows[1][1])

        df_evals = pd.DataFrame([{
            "employee_user_id": "E1",
            "evaluator_user_id": "E2",
            "relationship_type": "Supervisor",
            "strength": "1",
            "status": "ACTIVE",
            "year": "2026",
        }])
        ev_rows = build_evaluation_formula_rows(df_evals, extra_rows=2)
        self.assertEqual(len(ev_rows), 4)
        self.assertIn("XLOOKUP(A2", ev_rows[1][1])
        self.assertIn("LET(ids, E2", ev_rows[1][5])

        df_std = pd.DataFrame([
            {"team": "Quality Control", "club": "C1", "unit": "Ops"},
        ])
        registry = {
            "Quality Control": {
                "spreadsheet_id": "sheet123",
                "spreadsheet_title": "KFP_Team_Evaluations2_Quality Control",
            }
        }
        summary = build_project_summary(df_std, registry)
        self.assertEqual(len(summary), 1)
        self.assertEqual(
            summary.iloc[0]["google_sheet_link"],
            "https://docs.google.com/spreadsheets/d/sheet123",
        )

    def test_cleanup_dry_run_makes_no_api_calls(self):
        gc = MagicMock()
        with tempfile.TemporaryDirectory() as tmpdir:
            reg_path = Path(tmpdir) / "reg.json"
            reg_path.write_text(
                json.dumps({"Team A": {"spreadsheet_id": "id1", "spreadsheet_title": "T1"}}),
                encoding="utf-8",
            )
            targets = cleanup_kfp_team_spreadsheets(gc, dry_run=True, registry_path=reg_path)
            self.assertEqual(len(targets), 1)
            gc.http_client.request.assert_not_called()


class TestCollectionReconciliationAndExport(unittest.TestCase):
    def setUp(self):
        self.df_std = pd.DataFrame([
            {
                "user_id": "E1",
                "user_kh_name": "សុខ",
                "user_eng_name": "Sok",
                "user_supervisor_id": "E2",
                "supervisor_name": "Chan (ចាន់)",
                "role": "Staff",
                "club": "C1",
                "team": "Team A",
                "unit": "Ops",
                "status": "working",
            },
            {
                "user_id": "E2",
                "user_kh_name": "ចាន់",
                "user_eng_name": "Chan",
                "user_supervisor_id": "",
                "supervisor_name": "",
                "role": "Lead",
                "club": "C1",
                "team": "Team A",
                "unit": "Ops",
                "status": "working",
            },
            {
                "user_id": "E3",
                "user_kh_name": "លី",
                "user_eng_name": "Ly",
                "user_supervisor_id": "E2",
                "supervisor_name": "Chan (ចាន់)",
                "role": "Rep",
                "club": "C2",
                "team": "Team B",
                "unit": "Sales",
                "status": "working",
            },
        ])
        self.df_master = pd.DataFrame([
            {
                "employee_user_id": "E1",
                "employee_name": "Sok",
                "employee_club": "C1",
                "employee_team": "Team A",
                "evaluator_user_id": "E2",
                "evaluator_name": "Chan",
                "evaluator_club": "C1",
                "evaluator_team": "Team A",
                "relationship_type": "Supervisor",
                "strength": "1",
                "status": "ACTIVE",
                "year": "2026",
            },
            {
                "employee_user_id": "E1",
                "employee_name": "Sok",
                "employee_club": "C1",
                "employee_team": "Team A",
                "evaluator_user_id": "E3",
                "evaluator_name": "Ly",
                "evaluator_club": "C2",
                "evaluator_team": "Team B",
                "relationship_type": "Peer",
                "strength": "1",
                "status": "ACTIVE",
                "year": "2026",
            },
        ])

    def test_checkpoint_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cp_dir = Path(tmpdir)
            with self.assertRaises(FileNotFoundError):
                load_master_checkpoints(cp_dir)
            save_master_checkpoints(self.df_std, self.df_master, cp_dir)
            users_loaded, master_loaded = load_master_checkpoints(cp_dir)
            self.assertEqual(len(users_loaded), 3)
            self.assertEqual(len(master_loaded), 2)
            self.assertEqual(list(master_loaded.columns), EVALUATION_COLUMNS)

    @patch("src.team_collection.read_worksheet_values_with_retry")
    def test_collect_all_team_evaluations_skips_blank_and_records_errors(self, mock_read):
        def fake_read(gc, spreadsheet_id, tab_name):
            if spreadsheet_id == "sheet_a":
                rows = [
                    {
                        "employee_user_id": "E1",
                        "employee_name": "Sok",
                        "employee_club": "C1",
                        "employee_team": "Team A",
                        "evaluator_user_id": "E2",
                        "evaluator_name": "Chan",
                        "evaluator_club": "C1",
                        "evaluator_team": "Team A",
                        "relationship_type": "Supervisor",
                        "strength": "1",
                        "status": "ACTIVE",
                        "year": "2026",
                    },
                    {col: "" for col in EVALUATION_COLUMNS},  # padded blank row
                    {**{col: "" for col in EVALUATION_COLUMNS}, "employee_user_id": "template"},
                ]
                return pd.DataFrame(rows)
            raise RuntimeError("404 Not Found")

        mock_read.side_effect = fake_read
        registry = {
            "Team A": {"spreadsheet_id": "sheet_a"},
            "Team Missing": {"spreadsheet_id": "sheet_missing"},
            "Team NoID": {"spreadsheet_id": ""},
        }
        df_collected, errors = collect_all_team_evaluations(
            MagicMock(), registry, delay_seconds=0
        )
        self.assertEqual(len(df_collected), 1)
        self.assertEqual(df_collected.iloc[0]["_source_team"], "Team A")
        self.assertEqual(df_collected.iloc[0]["_source_spreadsheet_id"], "sheet_a")
        self.assertEqual(len(errors), 2)
        self.assertTrue(is_template_or_empty_evaluation_row({"employee_user_id": "", "evaluator_user_id": ""}))

    def test_validate_collected_team_data(self):
        df_collected = pd.DataFrame([
            # Duplicate records
            {**self.df_master.iloc[1].to_dict(), "_source_team": "Team A", "_source_spreadsheet_id": "s1", "_source_row_number": "2"},
            {**self.df_master.iloc[1].to_dict(), "_source_team": "Team A", "_source_spreadsheet_id": "s1", "_source_row_number": "3"},
            # Self-eval + invalid relationship + wrong team (E3 belongs to Team B, submitted in Team A)
            {
                "employee_user_id": "E3", "employee_name": "Ly", "employee_club": "C2", "employee_team": "Team B",
                "evaluator_user_id": "E3", "evaluator_name": "Ly", "evaluator_club": "C2", "evaluator_team": "Team B",
                "relationship_type": "InvalidRel", "strength": "1", "status": "ACTIVE", "year": "2026",
                "_source_team": "Team A", "_source_spreadsheet_id": "s1", "_source_row_number": "4",
            },
            # Missing evaluator_user_id
            {
                "employee_user_id": "E1", "employee_name": "Sok", "employee_club": "C1", "employee_team": "Team A",
                "evaluator_user_id": "", "evaluator_name": "", "evaluator_club": "", "evaluator_team": "",
                "relationship_type": "Peer", "strength": "1", "status": "ACTIVE", "year": "2026",
                "_source_team": "Team A", "_source_spreadsheet_id": "s1", "_source_row_number": "5",
            },
        ])
        report = validate_collected_team_data(df_collected, self.df_std)
        s = report["summary"]
        self.assertEqual(s["duplicate_records"], 2)
        self.assertEqual(s["wrong_team_records"], 1)
        self.assertEqual(s["self_evaluations"], 1)
        self.assertEqual(s["invalid_relationships"], 1)
        self.assertEqual(s["missing_evaluator_id"], 1)

    def test_reconcile_master_evaluations(self):
        df_collected = pd.DataFrame([
            # 1. Update strength to 2, blank status must NOT overwrite baseline 'ACTIVE'
            {
                "employee_user_id": "E1", "evaluator_user_id": "E2",
                "relationship_type": "Supervisor", "strength": "2", "status": "", "year": "2026",
                "_source_team": "Team A",
            },
            # 2. Brand new valid addition (E3 -> E2)
            {
                "employee_user_id": "E3", "evaluator_user_id": "E2",
                "relationship_type": "Supervisor", "strength": "1", "status": "ACTIVE", "year": "2026",
                "_source_team": "Team B",
            },
            # 3. Conflicting pair (E2 -> E3 submitted twice with different relationship_type)
            {
                "employee_user_id": "E2", "evaluator_user_id": "E3",
                "relationship_type": "Subordinate", "strength": "1", "status": "ACTIVE", "year": "2026",
                "_source_team": "Team A",
            },
            {
                "employee_user_id": "E2", "evaluator_user_id": "E3",
                "relationship_type": "Peer", "strength": "1", "status": "ACTIVE", "year": "2026",
                "_source_team": "Team B",
            },
            # 4. Invalid unknown evaluator -> rejected
            {
                "employee_user_id": "E1", "evaluator_user_id": "UNKNOWN",
                "relationship_type": "Peer", "strength": "1", "status": "ACTIVE", "year": "2026",
                "_source_team": "Team A",
            },
        ])
        # Note: baseline record E1->E3 is unreturned and E2->E3 is conflicted;
        # only clean returned/added records remain in df_updated_master.
        res = reconcile_master_evaluations(self.df_master, df_collected, self.df_std)
        s = res["summary"]
        self.assertEqual(s["updated_records"], 1)
        self.assertEqual(s["added_records"], 1)
        self.assertEqual(s["excluded_unreturned_records"], 1)
        self.assertEqual(s["conflict_rows"], 2)
        self.assertEqual(s["rejected_rows"], 1)
        self.assertEqual(s["final_master_records"], 2)

        df_upd = res["df_updated_master"]
        e1_e2 = df_upd[(df_upd["employee_user_id"] == "E1") & (df_upd["evaluator_user_id"] == "E2")].iloc[0]
        self.assertEqual(e1_e2["strength"], "2")
        self.assertEqual(e1_e2["status"], "ACTIVE")  # blank cell did not overwrite
        # Confirm unreturned (E1->E3) and conflicted (E2->E3) rows are excluded from final master
        self.assertTrue(
            df_upd[(df_upd["employee_user_id"] == "E1") & (df_upd["evaluator_user_id"] == "E3")].empty
        )
        self.assertTrue(
            df_upd[(df_upd["employee_user_id"] == "E2") & (df_upd["evaluator_user_id"] == "E3")].empty
        )
        self.assertEqual(len(res["df_missing_from_teams"]), 1)
        self.assertEqual(len(res["df_conflicts"]), 2)
        self.assertIn("excluded_unreturned", set(res["df_audit_log"]["_reconcile_status"]))

    def test_build_master_export_dataframe_and_backup(self):
        df_export = build_master_export_dataframe(self.df_master, self.df_std)
        self.assertEqual(df_export.shape, (2, 14))
        self.assertEqual(list(df_export.columns), FINAL_MASTER_EXPORT_COLUMNS)
        self.assertEqual(list(df_export.columns)[12], "Club\u200b of Peer")
        row0 = df_export.iloc[0]
        self.assertEqual(row0.iloc[0], "")  # Col A: No
        self.assertEqual(row0.iloc[1], "E1")  # Col B: ID
        self.assertEqual(row0.iloc[2], "Sok")  # Col C: Name
        self.assertEqual(row0.iloc[7], "E2")  # Col H: ID Supervisor
        self.assertEqual(row0.iloc[8], "Chan")  # Col I: Supervisor's name (English)
        self.assertEqual(row0.iloc[10], "E2")  # Col K: ID Peer
        self.assertEqual(row0.iloc[11], "Chan")  # Col L: Name 's Peer

        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = save_local_export_backup(df_export, export_dir=Path(tmpdir))
            self.assertTrue(out_path.exists())

    def test_export_backfills_missing_supervisor_from_relationships(self):
        # E3 has blank user_supervisor_id in df_std, and E2 has no supervisor (e.g. CEO)
        df_std_missing_sup = self.df_std.copy()
        df_std_missing_sup.loc[df_std_missing_sup["user_id"] == "E3", "user_supervisor_id"] = ""
        df_std_missing_sup.loc[df_std_missing_sup["user_id"] == "E3", "supervisor_name"] = ""

        df_rels = pd.DataFrame([
            {
                "employee_user_id": "E3", "employee_name": "Ly",
                "employee_club": "C2", "employee_team": "Team B",
                "evaluator_user_id": "E2", "evaluator_name": "Chan",
                "evaluator_club": "C1", "evaluator_team": "Team A",
                "relationship_type": "Supervisor", "strength": "1",
                "status": "ACTIVE", "year": "2026",
            },
            {
                "employee_user_id": "E3", "employee_name": "Ly",
                "employee_club": "C2", "employee_team": "Team B",
                "evaluator_user_id": "E1", "evaluator_name": "Sok",
                "evaluator_club": "C1", "evaluator_team": "Team A",
                "relationship_type": "Peer", "strength": "1",
                "status": "ACTIVE", "year": "2026",
            },
            {
                "employee_user_id": "E2", "employee_name": "Chan",
                "employee_club": "C1", "employee_team": "Team A",
                "evaluator_user_id": "E1", "evaluator_name": "Sok",
                "evaluator_club": "C1", "evaluator_team": "Team A",
                "relationship_type": "Subordinate", "strength": "1",
                "status": "ACTIVE", "year": "2026",
            },
        ])

        df_export = build_master_export_dataframe(df_rels, df_std_missing_sup)
        e3_rows = df_export[df_export["ID"] == "E3"]
        self.assertTrue((e3_rows["ID Supervisor"] == "E2").all())
        self.assertTrue((e3_rows["Supervisor's name"] == "Chan").all())

        # E2 (no supervisor) remains blank
        e2_rows = df_export[df_export["ID"] == "E2"]
        self.assertTrue((e2_rows["ID Supervisor"] == "").all())

    @patch("src.export_builder.time.sleep", return_value=None)
    def test_upload_master_export_a_to_n_preserves_o_to_z(self, _mock_sleep):
        df_export = build_master_export_dataframe(self.df_master, self.df_std)
        ws = MagicMock()
        ws.row_count = 100
        ws.get.return_value = [FINAL_MASTER_EXPORT_COLUMNS]
        sh = MagicMock()
        sh.get_worksheet_by_id.return_value = ws
        gc = MagicMock()
        gc.open_by_key.return_value = sh

        upload_master_export_a_to_n(gc, df_export, batch_size=10)
        ws.clear.assert_not_called()
        ws.batch_clear.assert_called_once_with(["A2:N100"])
        ws.update.assert_called_once()


class TestDualReporting(unittest.TestCase):
    def setUp(self):
        self.registry = {
            "Team A": {"spreadsheet_id": "sheet_a"},
            "Team B": {"spreadsheet_id": "sheet_b"},
        }
        self.df_std = pd.DataFrame([
            {
                "user_id": "E1",
                "user_kh_name": "សុខ",
                "user_eng_name": "Sok",
                "user_supervisor_id": "E2",
                "supervisor_name": "Chan (ចាន់)",
                "role": "Staff",
                "club": "C1",
                "team": "Team A",
                "unit": "Ops",
                "status": "working",
            },
            {
                "user_id": "E2",
                "user_kh_name": "ចាន់",
                "user_eng_name": "Chan",
                "user_supervisor_id": "",
                "supervisor_name": "",
                "role": "Lead",
                "club": "C1",
                "team": "Team A",
                "unit": "Ops",
                "status": "working",
            },
        ])
        self.df_master = pd.DataFrame([
            {
                "employee_user_id": "E1",
                "employee_name": "Sok",
                "employee_club": "C1",
                "employee_team": "Team A",
                "evaluator_user_id": "E2",
                "evaluator_name": "Chan",
                "evaluator_club": "C1",
                "evaluator_team": "Team A",
                "relationship_type": "Supervisor",
                "strength": "1",
                "status": "ACTIVE",
                "year": "2026",
            }
        ])
        self.df_collected = pd.DataFrame([
            {
                **self.df_master.iloc[0].to_dict(),
                "_source_team": "Team A",
                "_source_spreadsheet_id": "sheet_a",
                "_source_row_number": "2",
            }
        ])
        self.collection_errors = [
            {"team_name": "Team B", "spreadsheet_id": "sheet_b", "error": "404 Not Found"}
        ]
        self.validation_report = validate_collected_team_data(
            self.df_collected, self.df_std
        )
        self.reconciliation = reconcile_master_evaluations(
            self.df_master, self.df_collected, self.df_std
        )
        self.df_export = build_master_export_dataframe(
            self.reconciliation["df_updated_master"], self.df_std
        )

    def test_local_reports_historical_preservation_and_no_pii_names(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            reports_dir = Path(tmpdir) / "reports"
            ctx1 = generate_run_context(datetime(2026, 12, 7, 10, 30, 0))
            ctx2 = generate_run_context(datetime(2026, 12, 7, 10, 30, 0))  # same second

            res1 = save_and_publish_execution_reports(
                registry=self.registry,
                df_collected=self.df_collected,
                collection_errors=self.collection_errors,
                validation_report=self.validation_report,
                reconciliation=self.reconciliation,
                df_final_export=self.df_export,
                reports_dir=reports_dir,
                enable_sheets_upload=False,
                run_context=ctx1,
            )
            res2 = save_and_publish_execution_reports(
                registry=self.registry,
                df_collected=self.df_collected,
                collection_errors=self.collection_errors,
                validation_report=self.validation_report,
                reconciliation=self.reconciliation,
                df_final_export=self.df_export,
                reports_dir=reports_dir,
                enable_sheets_upload=False,
                run_context=ctx2,
            )

            for key in ("collection", "validation", "reconciliation", "export", "summary"):
                self.assertTrue(res1["local_paths"][key].exists())
                self.assertTrue(res2["local_paths"][key].exists())
                self.assertNotEqual(res1["local_paths"][key], res2["local_paths"][key])

            # Check run_id consistency and absence of employee names
            for key in ("collection", "validation", "reconciliation", "export"):
                df_csv = pd.read_csv(res1["local_paths"][key], dtype=str, keep_default_na=False)
                self.assertTrue((df_csv["run_id"] == res1["run_id"]).all())
                csv_text = res1["local_paths"][key].read_text(encoding="utf-8-sig")
                self.assertNotIn("Sok", csv_text)
                self.assertNotIn("Chan", csv_text)

            summary_json = json.loads(res1["local_paths"]["summary"].read_text(encoding="utf-8"))
            self.assertEqual(summary_json["run_id"], res1["run_id"])
            self.assertEqual(summary_json["total_teams_processed"], 2)
            self.assertEqual(summary_json["successful_teams"], 1)
            self.assertEqual(summary_json["failed_teams"], 1)
            self.assertEqual(summary_json["export_validation_status"], "PASSED")
            self.assertEqual(summary_json["sheets_reporting_status"], "DISABLED")

    def test_sheets_upload_consistency_and_duplicate_run_id_guard(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            reports_dir = Path(tmpdir) / "reports"
            ctx = generate_run_context(datetime(2026, 12, 7, 11, 0, 0))

            # In-memory sheet store to verify exact local/online parity and duplicate run_id guard
            sheet_store: dict[str, list[list[str]]] = {}

            def make_ws(name):
                ws = MagicMock()
                ws.get_all_values.side_effect = lambda: sheet_store.get(name, [])

                def fake_update(values, range_name="A1", value_input_option="USER_ENTERED"):
                    sheet_store[name] = [list(r) for r in values]

                def fake_append(values, value_input_option="USER_ENTERED"):
                    sheet_store.setdefault(name, []).extend([list(r) for r in values])

                ws.update.side_effect = fake_update
                ws.append_rows.side_effect = fake_append
                return ws

            mock_sh = MagicMock()
            mock_sh.worksheet.side_effect = lambda name: make_ws(name)
            mock_gc = MagicMock()
            mock_gc.open_by_key.return_value = mock_sh

            res = save_and_publish_execution_reports(
                registry=self.registry,
                df_collected=self.df_collected,
                collection_errors=self.collection_errors,
                validation_report=self.validation_report,
                reconciliation=self.reconciliation,
                df_final_export=self.df_export,
                reports_dir=reports_dir,
                gc=mock_gc,
                report_spreadsheet_id="report_sheet_id",
                enable_sheets_upload=True,
                run_context=ctx,
            )
            self.assertEqual(res["summary"]["sheets_reporting_status"], "SUCCESS")

            # Verify local CSV schemas & row counts match Google Sheets exactly
            for key, ws_name in REPORT_WORKSHEET_NAMES.items():
                self.assertIn(ws_name, sheet_store)
                sheet_headers = sheet_store[ws_name][0]
                sheet_rows = sheet_store[ws_name][1:]
                expected_df = res["reports"][key]
                self.assertEqual(sheet_headers, list(expected_df.columns))
                self.assertEqual(len(sheet_rows), len(expected_df))

            # Retry with the exact same run_id -> must be skipped without appending duplicates
            dup_result = append_dataframe_to_worksheet(
                mock_sh,
                REPORT_WORKSHEET_NAMES["collection"],
                res["reports"]["collection"],
                run_id=res["run_id"],
            )
            self.assertEqual(dup_result["status"], "skipped_duplicate_run_id")
            self.assertEqual(dup_result["rows_appended"], 0)
            self.assertEqual(
                len(sheet_store[REPORT_WORKSHEET_NAMES["collection"]]) - 1,
                len(res["reports"]["collection"]),
            )

    def test_append_dataframe_multi_chunk_partial_recovery_and_integrity_guards(self):
        headers = ["run_id", "row_idx", "val"]
        df_full = pd.DataFrame(
            [{"run_id": "RUN_MULTI", "row_idx": str(i), "val": f"V{i}"} for i in range(5)],
            columns=headers,
        )

        def make_in_memory_sh(initial_rows: list[list[str]], fail_on_append_call: int | None = None):
            store = [list(r) for r in initial_rows]
            calls = {"append": 0}
            ws = MagicMock()
            ws.row_count = 100
            ws.col_count = 10
            ws.get_all_values.side_effect = lambda: [list(r) for r in store]

            def fake_update(values, range_name="A1", value_input_option="USER_ENTERED"):
                store.clear()
                store.extend([list(r) for r in values])

            def fake_append(values, value_input_option="USER_ENTERED"):
                calls["append"] += 1
                if fail_on_append_call is not None and calls["append"] == fail_on_append_call:
                    raise RuntimeError("Transient chunk write error")
                store.extend([list(r) for r in values])

            ws.update.side_effect = fake_update
            ws.append_rows.side_effect = fake_append
            sh = MagicMock()
            sh.worksheet.return_value = ws
            return sh, store

        # 1. Empty worksheet: Chunk 0 (2 rows) succeeds, Chunk 1 fails -> retry completes missing 3 rows
        sh_empty, store_empty = make_in_memory_sh([], fail_on_append_call=1)
        with self.assertRaises(RuntimeError):
            append_dataframe_to_worksheet(sh_empty, "Reconciliation_Report", df_full, run_id="RUN_MULTI", batch_size=2)
        self.assertEqual(len(store_empty), 3)  # header + first 2 rows

        sh_empty.worksheet.return_value.append_rows.side_effect = lambda values, value_input_option="USER_ENTERED": store_empty.extend([list(r) for r in values])
        res_empty_resume = append_dataframe_to_worksheet(
            sh_empty, "Reconciliation_Report", df_full, run_id="RUN_MULTI", batch_size=2
        )
        self.assertEqual(res_empty_resume, {"status": "resumed_partial_run_id", "rows_appended": 3})
        self.assertEqual([r[1] for r in store_empty[1:]], ["0", "1", "2", "3", "4"])

        # 2. Existing worksheet with prior run: partial run resumes with only missing suffix rows
        prior = [headers, ["RUN_OLD", "0", "OLD"], ["RUN_MULTI", "0", "V0"], ["RUN_MULTI", "1", "V1"]]
        sh_existing, store_existing = make_in_memory_sh(prior)
        res_existing_resume = append_dataframe_to_worksheet(
            sh_existing, "Reconciliation_Report", df_full, run_id="RUN_MULTI", batch_size=2
        )
        self.assertEqual(res_existing_resume, {"status": "resumed_partial_run_id", "rows_appended": 3})
        self.assertEqual(len(store_existing), 1 + 1 + 5)

        # 3. Completed run: retry skips without adding duplicates
        res_dup = append_dataframe_to_worksheet(
            sh_existing, "Reconciliation_Report", df_full, run_id="RUN_MULTI", batch_size=2
        )
        self.assertEqual(res_dup, {"status": "skipped_duplicate_run_id", "rows_appended": 0})
        self.assertEqual(len(store_existing), 7)

        # 4. Existing prefix mismatch: raises ValueError
        bad_prefix = [headers, ["RUN_MULTI", "0", "WRONG"], ["RUN_MULTI", "1", "V1"]]
        sh_mismatch, _ = make_in_memory_sh(bad_prefix)
        with self.assertRaises(ValueError):
            append_dataframe_to_worksheet(sh_mismatch, "Reconciliation_Report", df_full, run_id="RUN_MULTI", batch_size=2)

        # 5. Unexpected duplicate rows (> expected): raises ValueError
        too_many = [headers] + [["RUN_MULTI", str(i), f"V{i}"] for i in range(5)] + [["RUN_MULTI", "4", "V4"]]
        sh_dups, _ = make_in_memory_sh(too_many)
        with self.assertRaises(ValueError):
            append_dataframe_to_worksheet(sh_dups, "Reconciliation_Report", df_full, run_id="RUN_MULTI", batch_size=2)

        # 6. Interleaved/out-of-order rows or subsequent run after partial run: raises ValueError
        interleaved = [headers, ["RUN_MULTI", "0", "V0"], ["RUN_OTHER", "0", "X"], ["RUN_MULTI", "1", "V1"]]
        sh_interleaved, _ = make_in_memory_sh(interleaved)
        with self.assertRaises(ValueError):
            append_dataframe_to_worksheet(sh_interleaved, "Reconciliation_Report", df_full, run_id="RUN_MULTI", batch_size=2)

        subsequent = [headers, ["RUN_MULTI", "0", "V0"], ["RUN_OTHER", "0", "X"]]
        sh_subsequent, _ = make_in_memory_sh(subsequent)
        with self.assertRaises(ValueError):
            append_dataframe_to_worksheet(sh_subsequent, "Reconciliation_Report", df_full, run_id="RUN_MULTI", batch_size=2)

        # 7. Failure during resumed append: raises exception (never reports success)
        partial_rows = [headers, ["RUN_MULTI", "0", "V0"]]
        sh_resume_fail, _ = make_in_memory_sh(partial_rows, fail_on_append_call=1)
        with self.assertRaises(RuntimeError):
            append_dataframe_to_worksheet(sh_resume_fail, "Reconciliation_Report", df_full, run_id="RUN_MULTI", batch_size=2)

    def test_sheets_failure_preserves_local_reports(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            reports_dir = Path(tmpdir) / "reports"
            ctx = generate_run_context(datetime(2026, 12, 7, 11, 5, 0))
            mock_gc = MagicMock()
            mock_gc.open_by_key.side_effect = RuntimeError("Network timeout")

            res = save_and_publish_execution_reports(
                registry=self.registry,
                df_collected=self.df_collected,
                collection_errors=self.collection_errors,
                validation_report=self.validation_report,
                reconciliation=self.reconciliation,
                df_final_export=self.df_export,
                reports_dir=reports_dir,
                gc=mock_gc,
                report_spreadsheet_id="report_sheet_id",
                enable_sheets_upload=True,
                run_context=ctx,
            )

            self.assertEqual(res["summary"]["sheets_reporting_status"], "FAILED")
            self.assertIn("Network timeout", res["summary"]["sheets_reporting_errors"])
            for key in ("collection", "validation", "reconciliation", "export", "summary"):
                self.assertTrue(res["local_paths"][key].exists())

    @patch("src.sheets_client.time.sleep", return_value=None)
    def test_append_dataframe_resizes_and_batches_large_reports(self, _mock_sleep):
        ws = MagicMock()
        ws.row_count = 3
        ws.col_count = 2
        ws.get_all_values.return_value = []
        sh = MagicMock()
        sh.worksheet.return_value = ws

        df_big = pd.DataFrame([
            {"run_id": "R1", "a": str(i), "b": "x"} for i in range(5)
        ])
        res = append_dataframe_to_worksheet(
            sh, "Reconciliation_Report", df_big, run_id="R1", batch_size=2
        )
        self.assertEqual(res["status"], "initialized")
        self.assertEqual(res["rows_appended"], 5)
        ws.add_rows.assert_called_once_with(3)   # needs 6 rows (1 header + 5 rows), had 3
        ws.add_cols.assert_called_once_with(1)   # needs 3 cols, had 2
        ws.update.assert_called_once()           # header + first 2 rows
        self.assertEqual(ws.append_rows.call_count, 2)  # remaining 2 + 1 rows

    def test_append_dataframe_handles_gspread_empty_nested_list_and_trailing_blanks(self):
        ws = MagicMock()
        ws.row_count = 100
        ws.col_count = 20
        sh = MagicMock()
        sh.worksheet.return_value = ws
        df_small = pd.DataFrame([{"run_id": "R1", "status": "PASSED"}])

        # Case 1: gspread returns [[]] on a brand-new blank worksheet
        ws.get_all_values.return_value = [[]]
        res_init = append_dataframe_to_worksheet(sh, "Collection_Report", df_small, run_id="R1")
        self.assertEqual(res_init["status"], "initialized")
        self.assertEqual(res_init["rows_appended"], 1)

        # Case 2: existing sheet has trailing blank cells in header row
        ws.get_all_values.return_value = [
            ["run_id", "status", "", ""],
            ["R0", "PASSED", "", ""],
        ]
        res_append = append_dataframe_to_worksheet(sh, "Collection_Report", df_small, run_id="R1")
        self.assertEqual(res_append["status"], "appended")
        self.assertEqual(res_append["rows_appended"], 1)


if __name__ == "__main__":
    unittest.main()
