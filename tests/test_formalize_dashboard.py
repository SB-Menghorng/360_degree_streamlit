"""Offline unit tests for Phase 3 Task 3A (src/formalize_dashboard.py)."""

from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import pandas as pd

from src.config import EVALUATION_COLUMNS, FINAL_MASTER_EXPORT_COLUMNS
from src.formalize_dashboard import (
    apply_conflict_resolution,
    apply_incomplete_evaluation_autofill,
    apply_relationship_typo_fixes,
    apply_staging_category_deletion,
    apply_staging_duplicate_resolution,
    apply_staging_manual_edits,
    apply_wrong_team_resolution,
    assert_admin_role,
    collect_teams_with_progress,
    commit_staging_changes_and_revalidate,
    evaluate_step4_readiness,
    execute_protected_master_sync,
    get_or_create_batch_run_context,
    load_checkpoints_from_local,
    load_checkpoints_from_sheets,
    load_checkpoints_from_uploads,
    load_collected_teams_from_sheet,
    prepare_master_export_preview,
    preview_conflict_resolution,
    preview_incomplete_evaluation_autofill,
    preview_relationship_typo_fixes,
    preview_staging_category_deletion,
    preview_staging_duplicate_resolution,
    preview_wrong_team_groups,
    retry_execution_reports,
    run_formalize_validation_and_reconciliation,
    save_collected_teams_to_sheet,
    suggest_relationship_type_fix,
)


def _sample_users_df() -> pd.DataFrame:
    return pd.DataFrame([
        {
            "user_id": "00123",
            "user_kh_name": "ក",
            "user_eng_name": "User One",
            "user_supervisor_id": "00999",
            "supervisor_name": "Sup One",
            "role": "Staff",
            "club": "Club A",
            "team": "TeamA",
            "unit": "Unit 1",
            "status": "working",
        },
        {
            "user_id": "00456",
            "user_kh_name": "ខ",
            "user_eng_name": "User Two",
            "user_supervisor_id": "00999",
            "supervisor_name": "Sup One",
            "role": "Peer",
            "club": "Club A",
            "team": "TeamA",
            "unit": "Unit 1",
            "status": "working",
        },
        {
            "user_id": "00999",
            "user_kh_name": "គ",
            "user_eng_name": "Sup One",
            "user_supervisor_id": "",
            "supervisor_name": "",
            "role": "Manager",
            "club": "Club A",
            "team": "TeamA",
            "unit": "Unit 1",
            "status": "working",
        },
    ])


def _sample_baseline_df() -> pd.DataFrame:
    return pd.DataFrame([
        {
            "employee_user_id": "00123",
            "employee_name": "User One",
            "employee_club": "Club A",
            "employee_team": "TeamA",
            "evaluator_user_id": "00456",
            "evaluator_name": "User Two",
            "evaluator_club": "Club A",
            "evaluator_team": "TeamA",
            "relationship_type": "Peer",
            "strength": "1",
            "status": "ACTIVE",
            "year": "2026",
        }
    ])


def _mock_target_sheet(a_to_n_rows: list[list[str]], o_to_z_headers: list[str]) -> MagicMock:
    ws = MagicMock()
    ws.title = "list Name 360-Degree"
    ws.id = 1255188154
    ws.row_count = 100
    ws.col_count = 26

    def _ws_get(range_name, value_render_option="FORMATTED_VALUE"):
        if range_name == "A1:Z5":
            first_row = (a_to_n_rows[0] if a_to_n_rows else []) + o_to_z_headers
            return [first_row]
        if range_name == "A1:N":
            return a_to_n_rows
        if range_name == "A1:N1":
            return [a_to_n_rows[0]] if a_to_n_rows else []
        if range_name == "O1:Z1":
            return [o_to_z_headers]
        return []

    ws.get.side_effect = _ws_get
    sh = MagicMock()
    sh.title = "List Name 360 Evaluation"
    sh.get_worksheet_by_id.return_value = ws
    gc = MagicMock()
    gc.open_by_key.return_value = sh
    return gc


class TestFormalizeDashboardAdapter(unittest.TestCase):
    def test_checkpoint_uploads_preserve_leading_zeros_and_reject_invalid_schemas(self):
        users_csv = _sample_users_df().to_csv(index=False).encode("utf-8")
        master_csv = _sample_baseline_df().to_csv(index=False).encode("utf-8")

        df_u, df_m = load_checkpoints_from_uploads(users_csv, master_csv)
        self.assertIn("00123", set(df_u["user_id"]))
        self.assertNotIn("123", set(df_u["user_id"]))
        self.assertIn("00456", set(df_m["evaluator_user_id"]))

        bad_users_csv = b"wrong_col\n00123\n"
        with self.assertRaises(ValueError):
            load_checkpoints_from_uploads(bad_users_csv, master_csv)

        bad_master_csv = b"employee_user_id\n00123\n"
        with self.assertRaises(ValueError) as ctx_m:
            load_checkpoints_from_uploads(users_csv, bad_master_csv)
        self.assertIn("master_relationships", str(ctx_m.exception))

        empty_users_csv = _sample_users_df().iloc[0:0].to_csv(index=False).encode("utf-8")
        with self.assertRaises(ValueError) as ctx_eu:
            load_checkpoints_from_uploads(empty_users_csv, master_csv)
        self.assertIn("standardized_users", str(ctx_eu.exception))

        empty_master_csv = _sample_baseline_df().iloc[0:0].to_csv(index=False).encode("utf-8")
        with self.assertRaises(ValueError) as ctx_em:
            load_checkpoints_from_uploads(users_csv, empty_master_csv)
        self.assertIn("master_relationships", str(ctx_em.exception))

    def test_local_checkpoints_require_master_relationships_csv_not_master_evaluations_csv(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cp_dir = Path(tmpdir)
            _sample_users_df().to_csv(cp_dir / "standardized_users.csv", index=False, encoding="utf-8-sig")
            # Writing master_evaluations.csv instead of master_relationships.csv must fail
            _sample_baseline_df().to_csv(cp_dir / "master_evaluations.csv", index=False, encoding="utf-8-sig")

            with self.assertRaises(FileNotFoundError) as ctx_missing:
                load_checkpoints_from_local(cp_dir)
            self.assertIn("master_relationships.csv", str(ctx_missing.exception))
            self.assertNotIn("standardized_users.csv", str(ctx_missing.exception))

            # Writing the canonical master_relationships.csv succeeds and reconciles cleanly
            _sample_baseline_df().to_csv(cp_dir / "master_relationships.csv", index=False, encoding="utf-8-sig")
            df_u, df_m = load_checkpoints_from_local(cp_dir)
            self.assertIn("00123", set(df_u["user_id"]))
            self.assertEqual(list(df_m.columns), list(EVALUATION_COLUMNS))

            rec = run_formalize_validation_and_reconciliation(
                df_collected=_sample_baseline_df(),
                df_master_baseline=df_m,
                df_standardized_users=df_u,
            )
            self.assertEqual(len(rec["reconciliation"]["df_updated_master"]), 1)
            self.assertEqual(rec["reconciliation"]["df_updated_master"].iloc[0]["employee_user_id"], "00123")

    def test_collect_teams_with_progress_and_bounded_retries(self):
        registry = {
            "TeamA": {"spreadsheet_id": "sid_a"},
            "TeamB": {"spreadsheet_id": "sid_b"},
        }
        progress_log: list[tuple[int, int, str]] = []

        with self.assertRaises(ValueError):
            collect_teams_with_progress(MagicMock(), registry, max_retries=0)

        def fake_read(gc, spreadsheet_id, tab_name, max_retries=5, retry_forever=False):
            self.assertEqual(max_retries, 3)
            self.assertFalse(retry_forever)
            if spreadsheet_id == "sid_a":
                return _sample_baseline_df()
            raise RuntimeError("403 Forbidden")

        with patch("src.formalize_dashboard.read_worksheet_values_with_retry", side_effect=fake_read):
            df_all, errors = collect_teams_with_progress(
                gc=MagicMock(),
                registry=registry,
                delay_seconds=0.0,
                max_retries=3,
                progress_callback=lambda c, t, name: progress_log.append((c, t, name)),
            )

        self.assertEqual(progress_log, [(1, 2, "TeamA"), (2, 2, "TeamB")])
        self.assertEqual(len(df_all), 1)
        self.assertEqual(df_all.iloc[0]["_source_team"], "TeamA")
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["team_name"], "TeamB")

    def test_batch_run_id_reuse_and_invalidation_on_change(self):
        df1 = pd.DataFrame([["", "00123"]], columns=["No", "ID"])
        df2 = pd.DataFrame([["", "00456"]], columns=["No", "ID"])

        b1 = get_or_create_batch_run_context(df1, now=datetime(2026, 12, 7, 22, 55, 0))
        self.assertFalse(b1["reused"])

        b1_retry = get_or_create_batch_run_context(df1, previous_batch=b1)
        self.assertTrue(b1_retry["reused"])
        self.assertEqual(b1_retry["run_context"]["run_id"], b1["run_context"]["run_id"])

        b2 = get_or_create_batch_run_context(df2, previous_batch=b1, now=datetime(2026, 12, 7, 22, 56, 0))
        self.assertFalse(b2["reused"])
        self.assertNotEqual(b2["run_context"]["run_id"], b1["run_context"]["run_id"])

    def test_protected_sync_rbac_stale_detection_post_write_mismatch_and_partial_failure(self):
        df_u = _sample_users_df()
        df_base = _sample_baseline_df()
        df_coll = df_base.copy()
        df_coll["_source_team"] = "TeamA"
        df_coll["_source_spreadsheet_id"] = "sid_a"
        df_coll["_source_row_number"] = "2"

        orchestrated = run_formalize_validation_and_reconciliation(df_coll, df_base, df_u)
        o_to_z = ["Formula_O", "Formula_P"]
        gc = _mock_target_sheet([list(FINAL_MASTER_EXPORT_COLUMNS)], o_to_z)

        preview = prepare_master_export_preview(
            gc,
            orchestrated["reconciliation"],
            df_u,
        )
        self.assertTrue(preview["schema_match"])
        df_export = preview["df_export"]
        expected_snap = preview["destination_snapshot"]
        batch_info = preview["batch_info"]
        registry = {"TeamA": {"spreadsheet_id": "sid_a"}}

        # 1. Non-Admin rejected at operation boundary
        with self.assertRaises(PermissionError):
            assert_admin_role("viewer", "sync")
        with self.assertRaises(PermissionError):
            execute_protected_master_sync(
                role="viewer",
                confirmed=True,
                gc=gc,
                registry=registry,
                df_collected=df_coll,
                collection_errors=[],
                validation_report=orchestrated["validation"],
                reconciliation_result=orchestrated["reconciliation"],
                df_export=df_export,
                expected_destination_snapshot=expected_snap,
                batch_info=batch_info,
            )

        # 2. Missing explicit confirmation rejected
        with self.assertRaises(PermissionError):
            execute_protected_master_sync(
                role="admin",
                confirmed=False,
                gc=gc,
                registry=registry,
                df_collected=df_coll,
                collection_errors=[],
                validation_report=orchestrated["validation"],
                reconciliation_result=orchestrated["reconciliation"],
                df_export=df_export,
                expected_destination_snapshot=expected_snap,
                batch_info=batch_info,
            )

        # 3. Stale destination detected -> raises RuntimeError and performs 0 writes
        stale_gc = _mock_target_sheet(
            [list(FINAL_MASTER_EXPORT_COLUMNS), ["1", "EXTERNAL_EDIT"] + [""] * 12],
            o_to_z,
        )
        with tempfile.TemporaryDirectory() as td, self.assertRaises(RuntimeError):
            execute_protected_master_sync(
                role="admin",
                confirmed=True,
                gc=stale_gc,
                registry=registry,
                df_collected=df_coll,
                collection_errors=[],
                validation_report=orchestrated["validation"],
                reconciliation_result=orchestrated["reconciliation"],
                df_export=df_export,
                expected_destination_snapshot=expected_snap,
                batch_info=batch_info,
                export_dir=Path(td) / "exports",
                reports_dir=Path(td) / "reports",
            )
        stale_ws = stale_gc.open_by_key.return_value.get_worksheet_by_id.return_value
        stale_ws.batch_clear.assert_not_called()
        stale_ws.update.assert_not_called()

        # 4. Post-write mismatch (destination values don't match df_export) -> VERIFICATION_FAILED
        with (
            tempfile.TemporaryDirectory() as td,
            patch("src.formalize_dashboard.upload_master_export_a_to_n"),
            patch(
                "src.formalize_dashboard.save_and_publish_execution_reports",
                return_value={"summary": {"sheets_reporting_status": "SUCCESS", "sheets_reporting_errors": ""}},
            ),
        ):
            res_mismatch = execute_protected_master_sync(
                role="admin",
                confirmed=True,
                gc=gc,
                registry=registry,
                df_collected=df_coll,
                collection_errors=[],
                validation_report=orchestrated["validation"],
                reconciliation_result=orchestrated["reconciliation"],
                df_export=df_export,
                expected_destination_snapshot=expected_snap,
                batch_info=batch_info,
                export_dir=Path(td) / "exports",
                reports_dir=Path(td) / "reports",
            )
        self.assertEqual(res_mismatch["status"], "VERIFICATION_FAILED")
        self.assertFalse(res_mismatch["verification"]["values_match"])

        # 5. Successful write + O:Z intact, but audit report fails -> PARTIAL_FAILURE (not SUCCESS)
        state_after = {
            "spreadsheet_title": "List Name 360 Evaluation",
            "worksheet_title": "list Name 360-Degree",
            "worksheet_gid": 1255188154,
            "row_count": 100,
            "col_count": 26,
            "headers_a_to_n": list(FINAL_MASTER_EXPORT_COLUMNS),
            "headers_o_plus": o_to_z,
            "populated_body_rows": len(df_export),
            "body_rows_a_to_n": df_export.fillna("").astype(str).values.tolist(),
            "content_hash": "after_hash",
        }
        with (
            tempfile.TemporaryDirectory() as td,
            patch(
                "src.formalize_dashboard.capture_destination_state",
                side_effect=[expected_snap, state_after],
            ),
            patch("src.formalize_dashboard.upload_master_export_a_to_n"),
            patch(
                "src.formalize_dashboard.save_and_publish_execution_reports",
                side_effect=RuntimeError("Sheets audit quota error"),
            ),
        ):
            res_partial = execute_protected_master_sync(
                role="admin",
                confirmed=True,
                gc=gc,
                registry=registry,
                df_collected=df_coll,
                collection_errors=[],
                validation_report=orchestrated["validation"],
                reconciliation_result=orchestrated["reconciliation"],
                df_export=df_export,
                expected_destination_snapshot=expected_snap,
                batch_info=batch_info,
                export_dir=Path(td) / "exports",
                reports_dir=Path(td) / "reports",
            )
        self.assertEqual(res_partial["status"], "PARTIAL_FAILURE")
        self.assertTrue(res_partial["verification"]["passed"])
        self.assertTrue(res_partial["verification"]["o_to_z_intact"])
        self.assertIn("Sheets audit quota error", res_partial["report_error"])

        # 6. Full success: post-write values match + O:Z intact + audit published -> SUCCESS
        with (
            tempfile.TemporaryDirectory() as td,
            patch(
                "src.formalize_dashboard.capture_destination_state",
                side_effect=[expected_snap, state_after],
            ),
            patch("src.formalize_dashboard.upload_master_export_a_to_n"),
            patch(
                "src.formalize_dashboard.save_and_publish_execution_reports",
                return_value={"summary": {"sheets_reporting_status": "SUCCESS", "sheets_reporting_errors": ""}},
            ),
        ):
            res_ok = execute_protected_master_sync(
                role="admin",
                confirmed=True,
                gc=gc,
                registry=registry,
                df_collected=df_coll,
                collection_errors=[],
                validation_report=orchestrated["validation"],
                reconciliation_result=orchestrated["reconciliation"],
                df_export=df_export,
                expected_destination_snapshot=expected_snap,
                batch_info=batch_info,
                export_dir=Path(td) / "exports",
                reports_dir=Path(td) / "reports",
            )
        self.assertEqual(res_ok["status"], "SUCCESS")
        self.assertTrue(res_ok["verification"]["passed"])
        self.assertEqual(res_ok["run_id"], batch_info["run_context"]["run_id"])
        self.assertIsNone(res_ok["retry_context"])

    def test_reporting_contract_integration_real_save_and_publish_and_disabled_mode(self):
        df_u = _sample_users_df()
        df_base = _sample_baseline_df()
        df_coll = df_base.copy()
        df_coll["_source_team"] = "TeamA"
        df_coll["_source_spreadsheet_id"] = "sid_a"
        df_coll["_source_row_number"] = "2"

        orchestrated = run_formalize_validation_and_reconciliation(df_coll, df_base, df_u)
        o_to_z = ["Formula_O", "Formula_P"]
        gc = _mock_target_sheet([list(FINAL_MASTER_EXPORT_COLUMNS)], o_to_z)
        preview = prepare_master_export_preview(gc, orchestrated["reconciliation"], df_u)
        df_export = preview["df_export"]
        expected_snap = preview["destination_snapshot"]
        batch_info = preview["batch_info"]
        registry = {"TeamA": {"spreadsheet_id": "sid_a"}}

        state_after = {
            **expected_snap,
            "populated_body_rows": len(df_export),
            "body_rows_a_to_n": df_export.fillna("").astype(str).values.tolist(),
            "content_hash": "after_hash",
        }

        # 1. Real save_and_publish_execution_reports with enable_sheets_reporting=True -> SUCCESS
        with (
            tempfile.TemporaryDirectory() as td,
            patch("src.formalize_dashboard.capture_destination_state", side_effect=[expected_snap, state_after]),
            patch("src.formalize_dashboard.upload_master_export_a_to_n"),
            patch("src.reporting.append_dataframe_to_worksheet", return_value={"status": "appended", "rows_appended": 1}) as mock_append,
        ):
            res_enabled = execute_protected_master_sync(
                role="admin",
                confirmed=True,
                gc=gc,
                registry=registry,
                df_collected=df_coll,
                collection_errors=[],
                validation_report=orchestrated["validation"],
                reconciliation_result=orchestrated["reconciliation"],
                df_export=df_export,
                expected_destination_snapshot=expected_snap,
                batch_info=batch_info,
                report_spreadsheet_id="report_sid",
                enable_sheets_reporting=True,
                export_dir=Path(td) / "exports",
                reports_dir=Path(td) / "reports",
            )
            self.assertEqual(res_enabled["status"], "SUCCESS")
            self.assertIsNone(res_enabled["report_error"])
            self.assertIsNone(res_enabled["retry_context"])
            self.assertEqual(res_enabled["report_result"]["summary"]["sheets_reporting_status"], "SUCCESS")
            self.assertTrue(Path(res_enabled["backup_path"]).exists())
            self.assertTrue(res_enabled["report_result"]["local_paths"]["summary"].exists())
            self.assertEqual(mock_append.call_count, 5)

        # 2. Real save_and_publish_execution_reports with enable_sheets_reporting=False -> SUCCESS (DISABLED is valid)
        with (
            tempfile.TemporaryDirectory() as td,
            patch("src.formalize_dashboard.capture_destination_state", side_effect=[expected_snap, state_after]),
            patch("src.formalize_dashboard.upload_master_export_a_to_n"),
        ):
            res_disabled = execute_protected_master_sync(
                role="admin",
                confirmed=True,
                gc=gc,
                registry=registry,
                df_collected=df_coll,
                collection_errors=[],
                validation_report=orchestrated["validation"],
                reconciliation_result=orchestrated["reconciliation"],
                df_export=df_export,
                expected_destination_snapshot=expected_snap,
                batch_info=batch_info,
                report_spreadsheet_id="",
                enable_sheets_reporting=False,
                export_dir=Path(td) / "exports",
                reports_dir=Path(td) / "reports",
            )
            self.assertEqual(res_disabled["status"], "SUCCESS")
            self.assertIsNone(res_disabled["report_error"])
            self.assertEqual(res_disabled["report_result"]["summary"]["sheets_reporting_status"], "DISABLED")

    def test_report_only_retry_recovery_dedup_and_tamper_guards(self):
        df_u = _sample_users_df()
        df_base = _sample_baseline_df()
        df_coll = df_base.copy()
        df_coll["_source_team"] = "TeamA"
        df_coll["_source_spreadsheet_id"] = "sid_a"
        df_coll["_source_row_number"] = "2"

        orchestrated = run_formalize_validation_and_reconciliation(df_coll, df_base, df_u)
        o_to_z = ["Formula_O", "Formula_P"]
        gc = _mock_target_sheet([list(FINAL_MASTER_EXPORT_COLUMNS)], o_to_z)
        preview = prepare_master_export_preview(gc, orchestrated["reconciliation"], df_u)
        df_export = preview["df_export"]
        expected_snap = preview["destination_snapshot"]
        batch_info = preview["batch_info"]
        registry = {"TeamA": {"spreadsheet_id": "sid_a"}}

        state_after = {
            **expected_snap,
            "populated_body_rows": len(df_export),
            "body_rows_a_to_n": df_export.fillna("").astype(str).values.tolist(),
            "content_hash": "after_hash",
        }

        with tempfile.TemporaryDirectory() as td:
            exp_dir = Path(td) / "exports"
            rep_dir = Path(td) / "reports"

            # Attempt 1: Master write & verify succeed, reporting fails on reconciliation tab -> PARTIAL_FAILURE
            def flaky_append(report_sh, ws_name, df, run_id=None):
                if ws_name == "Reconciliation_Report":
                    raise RuntimeError("Transient 503 on Reconciliation_Report")
                return {"status": "appended", "rows_appended": len(df)}

            with (
                patch("src.formalize_dashboard.capture_destination_state", side_effect=[expected_snap, state_after]),
                patch("src.formalize_dashboard.upload_master_export_a_to_n") as mock_upload,
                patch("src.reporting.append_dataframe_to_worksheet", side_effect=flaky_append),
            ):
                partial = execute_protected_master_sync(
                    role="admin",
                    confirmed=True,
                    gc=gc,
                    registry=registry,
                    df_collected=df_coll,
                    collection_errors=[],
                    validation_report=orchestrated["validation"],
                    reconciliation_result=orchestrated["reconciliation"],
                    df_export=df_export,
                    expected_destination_snapshot=expected_snap,
                    batch_info=batch_info,
                    report_spreadsheet_id="report_sid",
                    enable_sheets_reporting=True,
                    export_dir=exp_dir,
                    reports_dir=rep_dir,
                )
            self.assertEqual(partial["status"], "PARTIAL_FAILURE")
            self.assertIsNotNone(partial["retry_context"])
            mock_upload.assert_called_once()

            # Tamper & authorization guards on retry_execution_reports
            with self.assertRaises(PermissionError):
                retry_execution_reports(
                    role="viewer",
                    previous_sync_result=partial,
                    gc=gc,
                    registry=registry,
                    df_collected=df_coll,
                    collection_errors=[],
                    validation_report=orchestrated["validation"],
                    reconciliation_result=orchestrated["reconciliation"],
                    df_export=df_export,
                )
            with self.assertRaises(PermissionError):
                retry_execution_reports(
                    role="admin",
                    previous_sync_result={"status": "VERIFICATION_FAILED", "retry_context": None},
                    gc=gc,
                    registry=registry,
                    df_collected=df_coll,
                    collection_errors=[],
                    validation_report=orchestrated["validation"],
                    reconciliation_result=orchestrated["reconciliation"],
                    df_export=df_export,
                )
            forged = {
                "retry_context": {
                    **partial["retry_context"],
                    "seal": "0" * 64,
                }
            }
            with self.assertRaises(PermissionError):
                retry_execution_reports(
                    role="admin",
                    previous_sync_result=forged,
                    gc=gc,
                    registry=registry,
                    df_collected=df_coll,
                    collection_errors=[],
                    validation_report=orchestrated["validation"],
                    reconciliation_result=orchestrated["reconciliation"],
                    df_export=df_export,
                    report_spreadsheet_id="report_sid",
                )
            changed_export = df_export.copy()
            changed_export.iloc[0, 1] = "99999"
            with self.assertRaises(ValueError):
                retry_execution_reports(
                    role="admin",
                    previous_sync_result=partial,
                    gc=gc,
                    registry=registry,
                    df_collected=df_coll,
                    collection_errors=[],
                    validation_report=orchestrated["validation"],
                    reconciliation_result=orchestrated["reconciliation"],
                    df_export=changed_export,
                    report_spreadsheet_id="report_sid",
                )

            # Retry fails again -> preserves retry_context and original run_id
            with (
                patch("src.formalize_dashboard.capture_destination_state") as mock_cap_fail,
                patch("src.formalize_dashboard.upload_master_export_a_to_n") as mock_up_fail,
                patch("src.reporting.append_dataframe_to_worksheet", side_effect=flaky_append),
            ):
                retry_fail = retry_execution_reports(
                    role="admin",
                    previous_sync_result=partial,
                    gc=gc,
                    registry=registry,
                    df_collected=df_coll,
                    collection_errors=[],
                    validation_report=orchestrated["validation"],
                    reconciliation_result=orchestrated["reconciliation"],
                    df_export=df_export,
                    report_spreadsheet_id="report_sid",
                    enable_sheets_reporting=True,
                    reports_dir=rep_dir,
                )
            mock_cap_fail.assert_not_called()
            mock_up_fail.assert_not_called()
            self.assertEqual(retry_fail["status"], "PARTIAL_FAILURE")
            self.assertEqual(retry_fail["run_id"], partial["run_id"])
            self.assertIsNotNone(retry_fail["retry_context"])

            # Retry succeeds -> deduplicates by run_id on already-published tabs and returns SUCCESS
            seen_tabs: set[str] = {"Collection_Report", "Validation_Report"}
            seen_run_ids: list[str] = []

            def dedup_append(report_sh, ws_name, df, run_id=None):
                seen_run_ids.append(str(run_id))
                if ws_name in seen_tabs:
                    return {"status": "skipped_duplicate_run_id", "rows_appended": 0}
                seen_tabs.add(ws_name)
                return {"status": "appended", "rows_appended": len(df)}

            master_ws = gc.open_by_key.return_value.get_worksheet_by_id.return_value
            master_ws.batch_clear.reset_mock()
            master_ws.update.reset_mock()

            with (
                patch("src.formalize_dashboard.capture_destination_state") as mock_cap_ok,
                patch("src.formalize_dashboard.upload_master_export_a_to_n") as mock_up_ok,
                patch("src.reporting.append_dataframe_to_worksheet", side_effect=dedup_append),
            ):
                retry_ok = retry_execution_reports(
                    role="admin",
                    previous_sync_result=retry_fail,
                    gc=gc,
                    registry=registry,
                    df_collected=df_coll,
                    collection_errors=[],
                    validation_report=orchestrated["validation"],
                    reconciliation_result=orchestrated["reconciliation"],
                    df_export=df_export,
                    report_spreadsheet_id="report_sid",
                    enable_sheets_reporting=True,
                    reports_dir=rep_dir,
                )
            mock_cap_ok.assert_not_called()
            mock_up_ok.assert_not_called()
            master_ws.batch_clear.assert_not_called()
            master_ws.update.assert_not_called()
            self.assertEqual(retry_ok["status"], "SUCCESS")
            self.assertEqual(retry_ok["run_id"], partial["run_id"])
            self.assertEqual(retry_ok["backup_path"], partial["backup_path"])
            self.assertIsNone(retry_ok["retry_context"])
            self.assertEqual(set(seen_run_ids), {partial["run_id"]})

    def test_write_failure_and_o_to_z_tampering(self):
        df_u = _sample_users_df()
        df_base = _sample_baseline_df()
        df_coll = df_base.copy()
        df_coll["_source_team"] = "TeamA"
        df_coll["_source_spreadsheet_id"] = "sid_a"
        df_coll["_source_row_number"] = "2"

        orchestrated = run_formalize_validation_and_reconciliation(df_coll, df_base, df_u)
        o_to_z = ["Formula_O", "Formula_P"]
        gc = _mock_target_sheet([list(FINAL_MASTER_EXPORT_COLUMNS)], o_to_z)
        preview = prepare_master_export_preview(gc, orchestrated["reconciliation"], df_u)
        df_export = preview["df_export"]
        expected_snap = preview["destination_snapshot"]
        batch_info = preview["batch_info"]
        registry = {"TeamA": {"spreadsheet_id": "sid_a"}}

        # 1. Master write failure -> preserves local backup and never publishes reports
        with (
            tempfile.TemporaryDirectory() as td,
            patch("src.formalize_dashboard.capture_destination_state", return_value=expected_snap),
            patch("src.formalize_dashboard.upload_master_export_a_to_n", side_effect=RuntimeError("Write interrupted")),
            patch("src.formalize_dashboard.save_and_publish_execution_reports") as mock_pub,
        ):
            with self.assertRaises(RuntimeError):
                execute_protected_master_sync(
                    role="admin",
                    confirmed=True,
                    gc=gc,
                    registry=registry,
                    df_collected=df_coll,
                    collection_errors=[],
                    validation_report=orchestrated["validation"],
                    reconciliation_result=orchestrated["reconciliation"],
                    df_export=df_export,
                    expected_destination_snapshot=expected_snap,
                    batch_info=batch_info,
                    export_dir=Path(td) / "exports",
                    reports_dir=Path(td) / "reports",
                )
            mock_pub.assert_not_called()
            self.assertTrue((Path(td) / "exports" / "final_master_a_to_n.csv").exists())

        # 2. O:Z header tampering post-write -> VERIFICATION_FAILED and retry_context is None
        tampered_after = {
            **expected_snap,
            "headers_o_plus": ["TAMPERED_O", "Formula_P"],
            "populated_body_rows": len(df_export),
            "body_rows_a_to_n": df_export.fillna("").astype(str).values.tolist(),
            "content_hash": "tampered_hash",
        }
        with (
            tempfile.TemporaryDirectory() as td,
            patch("src.formalize_dashboard.capture_destination_state", side_effect=[expected_snap, tampered_after]),
            patch("src.formalize_dashboard.upload_master_export_a_to_n"),
            patch("src.reporting.append_dataframe_to_worksheet", return_value={"status": "appended", "rows_appended": 1}),
        ):
            res_oz = execute_protected_master_sync(
                role="admin",
                confirmed=True,
                gc=gc,
                registry=registry,
                df_collected=df_coll,
                collection_errors=[],
                validation_report=orchestrated["validation"],
                reconciliation_result=orchestrated["reconciliation"],
                df_export=df_export,
                expected_destination_snapshot=expected_snap,
                batch_info=batch_info,
                report_spreadsheet_id="report_sid",
                enable_sheets_reporting=True,
                export_dir=Path(td) / "exports",
                reports_dir=Path(td) / "reports",
            )
        self.assertEqual(res_oz["status"], "VERIFICATION_FAILED")
        self.assertFalse(res_oz["verification"]["o_to_z_intact"])
        self.assertIsNone(res_oz["retry_context"])

    def test_retry_context_rejects_any_payload_or_metadata_substitution(self):
        df_u = _sample_users_df()
        df_base = _sample_baseline_df()
        df_coll = df_base.copy()
        df_coll["_source_team"] = "TeamA"
        df_coll["_source_spreadsheet_id"] = "sid_a"
        df_coll["_source_row_number"] = "2"

        orchestrated = run_formalize_validation_and_reconciliation(df_coll, df_base, df_u)
        o_to_z = ["Formula_O", "Formula_P"]
        gc = _mock_target_sheet([list(FINAL_MASTER_EXPORT_COLUMNS)], o_to_z)
        preview = prepare_master_export_preview(gc, orchestrated["reconciliation"], df_u)
        df_export = preview["df_export"]
        expected_snap = preview["destination_snapshot"]
        batch_info = preview["batch_info"]
        registry = {"TeamA": {"spreadsheet_id": "sid_a"}}

        state_after = {
            **expected_snap,
            "populated_body_rows": len(df_export),
            "body_rows_a_to_n": df_export.fillna("").astype(str).values.tolist(),
            "content_hash": "after_hash",
        }

        with tempfile.TemporaryDirectory() as td:
            with (
                patch("src.formalize_dashboard.capture_destination_state", side_effect=[expected_snap, state_after]),
                patch("src.formalize_dashboard.upload_master_export_a_to_n"),
                patch(
                    "src.formalize_dashboard.save_and_publish_execution_reports",
                    side_effect=RuntimeError("Report tab down"),
                ),
            ):
                partial = execute_protected_master_sync(
                    role="admin",
                    confirmed=True,
                    gc=gc,
                    registry=registry,
                    df_collected=df_coll,
                    collection_errors=[],
                    validation_report=orchestrated["validation"],
                    reconciliation_result=orchestrated["reconciliation"],
                    df_export=df_export,
                    expected_destination_snapshot=expected_snap,
                    batch_info=batch_info,
                    report_spreadsheet_id="report_sid",
                    enable_sheets_reporting=True,
                    export_dir=Path(td) / "exports",
                    reports_dir=Path(td) / "reports",
                )

            master_ws = gc.open_by_key.return_value.get_worksheet_by_id.return_value
            master_ws.batch_clear.reset_mock()
            master_ws.update.reset_mock()

            # Mutating any reporting input or metadata must be rejected with zero reports published
            bad_rec = {
                **orchestrated["reconciliation"],
                "summary": {**orchestrated["reconciliation"]["summary"], "added_records": 999},
            }
            bad_val = {
                **orchestrated["validation"],
                "summary": {**orchestrated["validation"]["summary"], "total_collected": 999},
            }
            bad_coll = df_coll.copy()
            bad_coll.iloc[0, 0] = "99999"
            bad_reg = {"TeamA": {"spreadsheet_id": "sid_tampered"}}
            bad_errs = [{"team_name": "TeamX", "spreadsheet_id": "sid_x", "error": "fake"}]
            bad_batch_sync = {
                **partial,
                "retry_context": {
                    **partial["retry_context"],
                    "batch_info": {
                        **partial["retry_context"]["batch_info"],
                        "run_context": {
                            **partial["retry_context"]["batch_info"]["run_context"],
                            "execution_timestamp": "2099-01-01T00:00:00",
                        },
                    },
                },
            }

            cases = [
                ("reconciliation_result", {"reconciliation_result": bad_rec}, ValueError),
                ("validation_report", {"validation_report": bad_val}, ValueError),
                ("df_collected", {"df_collected": bad_coll}, ValueError),
                ("registry", {"registry": bad_reg}, ValueError),
                ("collection_errors", {"collection_errors": bad_errs}, ValueError),
                ("batch_info.execution_timestamp", {"previous_sync_result": bad_batch_sync}, PermissionError),
                ("report_spreadsheet_id", {"report_spreadsheet_id": "other_report_sid"}, PermissionError),
            ]

            with patch("src.formalize_dashboard.save_and_publish_execution_reports") as mock_pub:
                for label, overrides, exc_type in cases:
                    kwargs = {
                        "role": "admin",
                        "previous_sync_result": partial,
                        "gc": gc,
                        "registry": registry,
                        "df_collected": df_coll,
                        "collection_errors": [],
                        "validation_report": orchestrated["validation"],
                        "reconciliation_result": orchestrated["reconciliation"],
                        "df_export": df_export,
                        "report_spreadsheet_id": "report_sid",
                        "enable_sheets_reporting": True,
                        "reports_dir": Path(td) / "reports",
                    }
                    kwargs.update(overrides)
                    with self.subTest(case=label), self.assertRaises(exc_type):
                        retry_execution_reports(**kwargs)
                mock_pub.assert_not_called()
            master_ws.batch_clear.assert_not_called()
            master_ws.update.assert_not_called()

    def test_load_checkpoints_from_sheets_validates_and_normalizes(self):
        df_u = pd.DataFrame([
            {"user_id": "00123", "user_kh_name": "សុខ", "user_eng_name": "Sok", "user_supervisor_id": "00999", "role": "Member", "club": "Club A", "team": "TeamA", "unit": "Unit 1", "status": "Working"},
        ])
        df_m = pd.DataFrame([
            {
                "employee_user_id": "00123",
                "employee_name": "Sok",
                "employee_club": "Club A",
                "employee_team": "TeamA",
                "evaluator_user_id": "00999",
                "evaluator_name": "Sup",
                "evaluator_club": "Club A",
                "evaluator_team": "TeamA",
                "relationship_type": "Supervisor",
                "strength": "1",
                "status": "ACTIVE",
                "year": "2026",
            },
        ])
        with patch(
            "src.formalize_dashboard.read_spreadsheet_tabs_with_retry",
            return_value=({"user", "master_evaluations"}, {"user": df_u, "master_evaluations": df_m}),
        ) as mock_read:
            u_out, m_out = load_checkpoints_from_sheets(
                spreadsheet_id="cp_sheet_123",
                users_tab="user",
                master_tab="master_evaluations",
                gc=MagicMock(),
            )
        mock_read.assert_called_once()
        self.assertEqual(u_out.iloc[0]["user_id"], "00123")
        self.assertEqual(m_out.iloc[0]["employee_user_id"], "00123")

        with patch("src.formalize_dashboard.CHECKPOINT_SPREADSHEET_ID", ""), patch("src.formalize_dashboard.TARGET_SPREADSHEET_ID", ""):
            with self.assertRaisesRegex(ValueError, "Checkpoint Spreadsheet ID"):
                load_checkpoints_from_sheets(spreadsheet_id="", gc=MagicMock())

        with patch(
            "src.formalize_dashboard.read_spreadsheet_tabs_with_retry",
            return_value=({"user"}, {"user": df_u}),
        ):
            with self.assertRaisesRegex(ValueError, "missing worksheet"):
                load_checkpoints_from_sheets(spreadsheet_id="cp_sheet_123", gc=MagicMock())

    def test_save_and_load_collected_teams_sheet_cache(self):
        df_coll = _sample_baseline_df().copy()
        df_coll["_source_team"] = "TeamA"
        df_coll["_source_spreadsheet_id"] = "sid_a"
        df_coll["_source_row_number"] = "2"

        mock_gc = MagicMock()
        mock_sh = MagicMock()
        mock_gc.open_by_key.return_value = mock_sh
        with patch(
            "src.formalize_dashboard.replace_worksheet_snapshot",
            return_value={"status": "replaced", "rows_written": len(df_coll)},
        ) as mock_replace:
            saved = save_collected_teams_to_sheet(
                df_coll,
                spreadsheet_id="target_sid",
                worksheet_name="collected_team_updates",
                gc=mock_gc,
            )
        mock_replace.assert_called_once()
        self.assertEqual(saved["status"], "saved")
        self.assertEqual(saved["rows_written"], len(df_coll))

        with patch(
            "src.formalize_dashboard.read_spreadsheet_tabs_with_retry",
            return_value=({"collected_team_updates"}, {"collected_team_updates": df_coll}),
        ):
            loaded = load_collected_teams_from_sheet(
                spreadsheet_id="target_sid",
                worksheet_name="collected_team_updates",
                gc=mock_gc,
            )
        self.assertIsNotNone(loaded)
        self.assertEqual(len(loaded), len(df_coll))
        self.assertEqual(loaded.iloc[0]["employee_user_id"], "00123")

        # Missing tab returns None cleanly so auto-load skips
        with patch(
            "src.formalize_dashboard.read_spreadsheet_tabs_with_retry",
            return_value=({"user"}, {}),
        ):
            self.assertIsNone(
                load_collected_teams_from_sheet(
                    spreadsheet_id="target_sid",
                    worksheet_name="collected_team_updates",
                    gc=mock_gc,
                )
            )

    def test_step3_hybrid_resolution_dedup_bulk_delete_manual_edit_and_rollback(self):
        df_u = _sample_users_df()
        df_base = _sample_baseline_df()
        df_coll = pd.DataFrame([
            # Duplicate pair: row 2 is incomplete, row 3 is complete -> row 3 must be kept
            {
                "employee_user_id": "00123", "employee_name": "User One", "employee_club": "Club A", "employee_team": "TeamA",
                "evaluator_user_id": "00999", "evaluator_name": "Sup One", "evaluator_club": "Club A", "evaluator_team": "TeamA",
                "relationship_type": "Supervisor", "strength": "1", "status": "", "year": "",
                "_source_team": "TeamA", "_source_spreadsheet_id": "sid_a", "_source_row_number": "2",
            },
            {
                "employee_user_id": "00123", "employee_name": "User One", "employee_club": "Club A", "employee_team": "TeamA",
                "evaluator_user_id": "00999", "evaluator_name": "Sup One", "evaluator_club": "Club A", "evaluator_team": "TeamA",
                "relationship_type": "Supervisor", "strength": "1", "status": "ACTIVE", "year": "2026",
                "_source_team": "TeamA", "_source_spreadsheet_id": "sid_a", "_source_row_number": "3",
            },
            # Blocking: missing evaluator_user_id
            {
                "employee_user_id": "00456", "employee_name": "User Two", "employee_club": "Club A", "employee_team": "TeamA",
                "evaluator_user_id": "", "evaluator_name": "", "evaluator_club": "", "evaluator_team": "",
                "relationship_type": "Peer", "strength": "1", "status": "ACTIVE", "year": "2026",
                "_source_team": "TeamA", "_source_spreadsheet_id": "sid_a", "_source_row_number": "4",
            },
            # Blocking: self-evaluation (will be fixed via manual edit)
            {
                "employee_user_id": "00456", "employee_name": "User Two", "employee_club": "Club A", "employee_team": "TeamA",
                "evaluator_user_id": "00456", "evaluator_name": "User Two", "evaluator_club": "Club A", "evaluator_team": "TeamA",
                "relationship_type": "Peer", "strength": "1", "status": "ACTIVE", "year": "2026",
                "_source_team": "TeamA", "_source_spreadsheet_id": "sid_a", "_source_row_number": "5",
            },
        ])

        vr0 = run_formalize_validation_and_reconciliation(df_coll, df_base, df_u)
        # 1. Deterministic duplicate resolution keeps row 3 and drops row 2
        dup_plan = preview_staging_duplicate_resolution(df_coll, vr0["validation"])
        self.assertEqual(dup_plan["group_count"], 1)
        self.assertEqual(dup_plan["drop_count"], 1)
        df_after_dedup = apply_staging_duplicate_resolution(df_coll, dup_plan["drop_indices"])
        self.assertEqual(len(df_after_dedup), 3)
        self.assertEqual(df_after_dedup.iloc[0]["_source_row_number"], "3")

        # 2. Atomic rollback on cache save failure leaves original df_coll untouched
        with patch("src.formalize_dashboard.save_collected_teams_to_sheet", side_effect=RuntimeError("Sheets 500")):
            with self.assertRaisesRegex(RuntimeError, "rolled back"):
                commit_staging_changes_and_revalidate(
                    role="admin",
                    df_original_collected=df_coll,
                    df_candidate_collected=df_after_dedup,
                    df_users=df_u,
                    df_master_baseline=df_base,
                    action_label="Dedup",
                    action_details="Test rollback",
                    save_to_cache=True,
                    cache_spreadsheet_id="target_sid",
                    gc=MagicMock(),
                )
        self.assertEqual(len(df_coll), 4)

        # 3. Commit dedup + re-validate (still blocked by missing_evaluator_id & self_evaluations)
        c1 = commit_staging_changes_and_revalidate(
            role="admin",
            df_original_collected=df_coll,
            df_candidate_collected=df_after_dedup,
            df_users=df_u,
            df_master_baseline=df_base,
            action_label="Dedup",
            action_details="Removed 1 duplicate",
            save_to_cache=False,
        )
        self.assertEqual(c1["audit_entry"]["before_rows"], 4)
        self.assertEqual(c1["audit_entry"]["after_rows"], 3)
        self.assertEqual(c1["audit_entry"]["duplicate_warnings_after"], 0)
        self.assertGreater(c1["audit_entry"]["blocking_errors_after"], 0)

        # Step 4 must still be blocked while blocking errors remain
        readiness_blocked = evaluate_step4_readiness(
            role="admin",
            df_users=df_u,
            df_master_baseline=df_base,
            df_collected=c1["df_collected"],
            registry={"TeamA": {"spreadsheet_id": "sid_a"}},
            collection_errors=[],
            validation_reconcile=c1["validation_reconcile"],
            include_unreturned=False,
            include_conflicted_baseline=False,
            reconcile_input_hash=c1["reconcile_input_hash"],
            export_preview=None,
            preview_reconcile_hash="",
        )
        self.assertFalse(readiness_blocked["can_preview"])

        # 4. Bulk delete missing_evaluator_id
        del_plan = preview_staging_category_deletion(
            c1["df_collected"], c1["validation_reconcile"]["validation"], "missing_evaluator_id"
        )
        self.assertEqual(del_plan["delete_count"], 1)
        df_after_del = apply_staging_category_deletion(c1["df_collected"], del_plan["target_indices"])

        # 5. Manual inline edit fixes self-evaluation while preserving leading-zero ID "00123"
        edited_df = pd.DataFrame([
            {
                "_staging_idx": 1,
                "Delete": False,
                "employee_user_id": "00456",
                "evaluator_user_id": "00123",
                "relationship_type": "Peer",
            }
        ])
        df_after_edit, stats = apply_staging_manual_edits(df_after_del, edited_df)
        self.assertEqual(stats["modified_count"], 1)
        self.assertEqual(df_after_edit.iloc[1]["evaluator_user_id"], "00123")

        c2 = commit_staging_changes_and_revalidate(
            role="admin",
            df_original_collected=df_after_del,
            df_candidate_collected=df_after_edit,
            df_users=df_u,
            df_master_baseline=df_base,
            action_label="Manual Edit",
            action_details="Fixed self-eval",
            save_to_cache=False,
        )
        self.assertEqual(c2["audit_entry"]["blocking_errors_after"], 0)

    def test_relationship_type_typo_suggestions_and_apply(self):
        self.assertEqual(suggest_relationship_type_fix("peer"), "Peer")
        self.assertEqual(suggest_relationship_type_fix("Suppervisor"), "Supervisor")
        self.assertEqual(suggest_relationship_type_fix("Sabodinate"), "Subordinate")
        self.assertEqual(suggest_relationship_type_fix("Subordnate"), "Subordinate")
        self.assertEqual(suggest_relationship_type_fix("xyz_unknown"), "")

        df_u = _sample_users_df()
        df_base = _sample_baseline_df()
        df_coll = pd.DataFrame([
            {
                "employee_user_id": "00123", "employee_name": "User One", "employee_club": "Club A", "employee_team": "TeamA",
                "evaluator_user_id": "00456", "evaluator_name": "User Two", "evaluator_club": "Club A", "evaluator_team": "TeamA",
                "relationship_type": "Sabodinate", "strength": "1", "status": "ACTIVE", "year": "2026",
                "_source_team": "TeamA", "_source_spreadsheet_id": "sid_a", "_source_row_number": "2",
            },
            {
                "employee_user_id": "00456", "employee_name": "User Two", "employee_club": "Club A", "employee_team": "TeamA",
                "evaluator_user_id": "00999", "evaluator_name": "Sup One", "evaluator_club": "Club A", "evaluator_team": "TeamA",
                "relationship_type": "Suppervisor", "strength": "1", "status": "ACTIVE", "year": "2026",
                "_source_team": "TeamA", "_source_spreadsheet_id": "sid_a", "_source_row_number": "3",
            },
        ])
        vr = run_formalize_validation_and_reconciliation(df_coll, df_base, df_u)
        plan = preview_relationship_typo_fixes(df_coll, vr["validation"])
        self.assertEqual(plan["fixable_count"], 2)
        self.assertEqual(plan["unmatched_count"], 0)

        df_fixed = apply_relationship_typo_fixes(df_coll, plan["updates"])
        self.assertEqual(list(df_fixed["relationship_type"]), ["Subordinate", "Supervisor"])
        vr_after = run_formalize_validation_and_reconciliation(df_fixed, df_base, df_u)
        self.assertEqual(vr_after["validation"]["summary"]["invalid_relationships"], 0)

    def test_wrong_team_resolution_strategies_clear_warning_on_revalidation(self):
        df_u = _sample_users_df()  # 00123 belongs to TeamA
        df_base = _sample_baseline_df()
        # Simulate both TeamA and TeamB submitting rows for 00123 (the cycle scenario)
        df_coll = pd.DataFrame([
            {
                "employee_user_id": "00123", "employee_name": "User One", "employee_club": "Club A", "employee_team": "TeamA",
                "evaluator_user_id": "00456", "evaluator_name": "User Two", "evaluator_club": "Club A", "evaluator_team": "TeamA",
                "relationship_type": "Peer", "strength": "1", "status": "ACTIVE", "year": "2026",
                "_source_team": "TeamA", "_source_spreadsheet_id": "sid_a", "_source_row_number": "2",
            },
            {
                "employee_user_id": "00123", "employee_name": "User One", "employee_club": "Club A", "employee_team": "TeamB",
                "evaluator_user_id": "00999", "evaluator_name": "Sup One", "evaluator_club": "Club A", "evaluator_team": "TeamA",
                "relationship_type": "Supervisor", "strength": "1", "status": "ACTIVE", "year": "2026",
                "_source_team": "TeamB", "_source_spreadsheet_id": "sid_b", "_source_row_number": "2",
            },
        ])
        vr = run_formalize_validation_and_reconciliation(df_coll, df_base, df_u)
        groups = preview_wrong_team_groups(df_coll, df_u, vr["validation"])
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["expected_team"], "TeamA")
        self.assertEqual(groups[0]["source_team"], "TeamB")
        indices = groups[0]["indices"]

        # 1. Assign to Expected Team (TeamA) -> removes TeamB row automatically, 0 wrong_team_records
        c_exp, u_exp = apply_wrong_team_resolution(df_coll, df_u, indices, "use_expected_team")
        self.assertEqual(list(c_exp["_source_team"]), ["TeamA"])
        vr_exp = run_formalize_validation_and_reconciliation(c_exp, df_base, u_exp)
        self.assertEqual(vr_exp["validation"]["summary"]["wrong_team_records"], 0)

        # 2. Assign to Submitted Team (TeamB) -> updates user 00123 to TeamB & removes TeamA row (no cycle!)
        c_src, u_src = apply_wrong_team_resolution(df_coll, df_u, indices, "use_source_team")
        self.assertEqual(u_src.loc[u_src["user_id"] == "00123", "team"].iloc[0], "TeamB")
        self.assertEqual(list(c_src["_source_team"]), ["TeamB"])
        vr_src = run_formalize_validation_and_reconciliation(c_src, df_base, u_src)
        self.assertEqual(vr_src["validation"]["summary"]["wrong_team_records"], 0)

        # 3. Delete Wrong-Team Rows Only -> removes only TeamB row
        c_del, _ = apply_wrong_team_resolution(df_coll, df_u, indices, "delete_rows")
        self.assertEqual(list(c_del["_source_team"]), ["TeamA"])

    def test_incomplete_evaluation_autofill_infers_supervisor_subordinate_peer_and_defaults(self):
        df_u = _sample_users_df()  # 00123 -> sup 00999; 00456 -> sup 00999
        df_base = _sample_baseline_df()
        df_coll = pd.DataFrame([
            # 00123 evaluated by 00999 (supervisor of 00123) -> Supervisor
            {
                "employee_user_id": "00123", "employee_name": "User One", "employee_club": "Club A", "employee_team": "TeamA",
                "evaluator_user_id": "00999", "evaluator_name": "Sup One", "evaluator_club": "Club A", "evaluator_team": "TeamA",
                "relationship_type": "", "strength": "", "status": "", "year": "",
                "_source_team": "TeamA", "_source_spreadsheet_id": "sid_a", "_source_row_number": "2",
            },
            # 00999 evaluated by 00123 (00999 is supervisor of 00123) -> Subordinate
            {
                "employee_user_id": "00999", "employee_name": "Sup One", "employee_club": "Club A", "employee_team": "TeamA",
                "evaluator_user_id": "00123", "evaluator_name": "User One", "evaluator_club": "Club A", "evaluator_team": "TeamA",
                "relationship_type": "", "strength": "", "status": "", "year": "",
                "_source_team": "TeamA", "_source_spreadsheet_id": "sid_a", "_source_row_number": "3",
            },
            # 00123 evaluated by 00456 (neither is supervisor of the other) -> Peer; existing status preserved
            {
                "employee_user_id": "00123", "employee_name": "User One", "employee_club": "Club A", "employee_team": "TeamA",
                "evaluator_user_id": "00456", "evaluator_name": "User Two", "evaluator_club": "Club A", "evaluator_team": "TeamA",
                "relationship_type": "", "strength": "1", "status": "PENDING", "year": "",
                "_source_team": "TeamA", "_source_spreadsheet_id": "sid_a", "_source_row_number": "4",
            },
        ])

        vr = run_formalize_validation_and_reconciliation(df_coll, df_base, df_u)
        plan = preview_incomplete_evaluation_autofill(
            df_collected=df_coll,
            df_users=df_u,
            validation_report=vr["validation"],
            default_year="2026",
            default_status="ACTIVE",
        )
        self.assertEqual(plan["fixable_count"], 3)
        df_filled = apply_incomplete_evaluation_autofill(df_coll, plan["updates"])
        self.assertEqual(list(df_filled["relationship_type"]), ["Supervisor", "Subordinate", "Peer"])
        self.assertEqual(list(df_filled["year"]), ["2026", "2026", "2026"])
        self.assertEqual(list(df_filled["status"]), ["ACTIVE", "ACTIVE", "PENDING"])
        self.assertEqual(list(df_filled["strength"]), ["1", "1", "1"])

        vr_after = run_formalize_validation_and_reconciliation(df_filled, df_base, df_u)
        self.assertEqual(vr_after["validation"]["summary"]["incomplete_evaluations"], 0)

    def test_conflict_resolution_subordinate_precedence_and_peer_fallback(self):
        # 00123's supervisor is 00999; 00456's supervisor is 00999 (so 00456 IS subordinate of 00999; 00456 is NOT subordinate of 00123)
        df_u = _sample_users_df()
        df_base = _sample_baseline_df()
        df_coll = pd.DataFrame([
            # Conflict 1: 00999 evaluated by 00456 (00456 IS true subordinate of 00999) -> Subordinate wins
            {
                "employee_user_id": "00999", "employee_name": "Sup One", "employee_club": "Club A", "employee_team": "TeamA",
                "evaluator_user_id": "00456", "evaluator_name": "User Two", "evaluator_club": "Club A", "evaluator_team": "TeamA",
                "relationship_type": "Peer", "strength": "1", "status": "ACTIVE", "year": "2026",
                "_source_team": "TeamA", "_source_spreadsheet_id": "sid_a", "_source_row_number": "2",
            },
            {
                "employee_user_id": "00999", "employee_name": "Sup One", "employee_club": "Club A", "employee_team": "TeamA",
                "evaluator_user_id": "00456", "evaluator_name": "User Two", "evaluator_club": "Club A", "evaluator_team": "TeamA",
                "relationship_type": "Subordinate", "strength": "1", "status": "ACTIVE", "year": "2026",
                "_source_team": "TeamA", "_source_spreadsheet_id": "sid_a", "_source_row_number": "3",
            },
            # Conflict 2: 00123 evaluated by 00456 (00456 is NOT subordinate of 00123) -> Peer wins
            {
                "employee_user_id": "00123", "employee_name": "User One", "employee_club": "Club A", "employee_team": "TeamA",
                "evaluator_user_id": "00456", "evaluator_name": "User Two", "evaluator_club": "Club A", "evaluator_team": "TeamA",
                "relationship_type": "Peer", "strength": "1", "status": "ACTIVE", "year": "2026",
                "_source_team": "TeamA", "_source_spreadsheet_id": "sid_a", "_source_row_number": "4",
            },
            {
                "employee_user_id": "00123", "employee_name": "User One", "employee_club": "Club A", "employee_team": "TeamA",
                "evaluator_user_id": "00456", "evaluator_name": "User Two", "evaluator_club": "Club A", "evaluator_team": "TeamA",
                "relationship_type": "Subordinate", "strength": "1", "status": "ACTIVE", "year": "2026",
                "_source_team": "TeamA", "_source_spreadsheet_id": "sid_a", "_source_row_number": "5",
            },
        ])

        vr = run_formalize_validation_and_reconciliation(df_coll, df_base, df_u)
        self.assertEqual(vr["reconciliation"]["summary"]["conflict_rows"], 4)

        plan = preview_conflict_resolution(df_coll, df_u, vr["reconciliation"])
        self.assertEqual(plan["group_count"], 2)
        self.assertEqual(plan["drop_count"], 2)

        df_resolved = apply_conflict_resolution(df_coll, plan["drop_indices"])
        self.assertEqual(len(df_resolved), 2)
        rels = dict(zip(df_resolved["employee_user_id"], df_resolved["relationship_type"]))
        self.assertEqual(rels["00999"], "Subordinate")
        self.assertEqual(rels["00123"], "Peer")

        vr_after = run_formalize_validation_and_reconciliation(df_resolved, df_base, df_u)
        self.assertEqual(vr_after["reconciliation"]["summary"]["conflict_rows"], 0)

    def test_auto_backfill_subordinate_rows_derives_missing_without_duplicates(self):
        df_u = _sample_users_df()
        df_base = _sample_baseline_df()
        # Only a Supervisor row exists for 00123 -> 00999; Subordinate row for 00999 -> 00123 is missing
        df_coll = pd.DataFrame([
            {
                "employee_user_id": "00123", "employee_name": "User One", "employee_club": "Club A", "employee_team": "TeamA",
                "evaluator_user_id": "00999", "evaluator_name": "Sup One", "evaluator_club": "Club A", "evaluator_team": "TeamA",
                "relationship_type": "Supervisor", "strength": "1", "status": "ACTIVE", "year": "2026",
                "_source_team": "TeamA", "_source_spreadsheet_id": "sid_a", "_source_row_number": "2",
            }
        ])
        vr = run_formalize_validation_and_reconciliation(
            df_coll, df_base, df_u, auto_backfill_subordinates=True
        )
        rec = vr["reconciliation"]
        df_out = rec["df_updated_master"]
        sub_rows = df_out[
            (df_out["employee_user_id"] == "00999")
            & (df_out["relationship_type"] == "Subordinate")
        ]
        self.assertGreaterEqual(len(sub_rows), 1)
        self.assertIn("00123", set(sub_rows["evaluator_user_id"]))
        self.assertGreaterEqual(rec["summary"]["auto_subordinate_records"], 1)

        # Running backfill a second time must not duplicate existing Subordinate rows
        from src.master_reconciliation import auto_backfill_subordinate_rows

        df_again, audit_again = auto_backfill_subordinate_rows(df_out, df_u)
        self.assertEqual(len(df_again), len(df_out))
        self.assertEqual(audit_again, [])

    def test_single_pipeline_consolidate_master_update_users_and_list_worksheets(self):
        from src.formalize_dashboard import (
            consolidate_unique_master_evaluations,
            list_target_spreadsheet_worksheets,
            update_baseline_users_from_collected,
        )

        df_base_users = pd.DataFrame([
            {
                "user_id": "G4A-100",
                "user_kh_name": "សុខ",
                "user_eng_name": "",
                "user_supervisor_id": "G4A-001",
                "supervisor_name": "Boss",
                "role": "Lead",
                "club": "",
                "team": "Security",
                "unit": "Tech",
                "status": "working",
            }
        ])
        df_collected = pd.DataFrame([
            {
                "employee_user_id": "G4A-100", "employee_name": "Sok Eng", "employee_club": "Eng", "employee_team": "IT",
                "evaluator_user_id": "G4A-200", "evaluator_name": "New Eval", "evaluator_club": "Eng", "evaluator_team": "IT",
                "relationship_type": "Peer", "strength": "1", "status": "ACTIVE", "year": "2026",
                "_source_team": "IT", "_source_row_number": "2",
            },
            # Cross-team duplicate of G4A-100 -> G4A-200 (Peer, 2026) in old Baseline Team 'Security' -> should choose Maintain Team 'IT'
            {
                "employee_user_id": "G4A-100", "employee_name": "Sok Eng", "employee_club": "Eng", "employee_team": "Security",
                "evaluator_user_id": "G4A-200", "evaluator_name": "New Eval", "evaluator_club": "Eng", "evaluator_team": "Security",
                "relationship_type": "Peer", "strength": "1", "status": "ACTIVE", "year": "2026",
                "_source_team": "Security", "_source_row_number": "5",
            },
        ])

        # 1. Consolidate unique master_evaluations -> chooses Maintain Team ('IT') over Baseline Team ('Security')
        cons = consolidate_unique_master_evaluations(df_collected, df_baseline_users=df_base_users)
        self.assertEqual(cons["input_rows"], 2)
        self.assertEqual(cons["unique_rows"], 1)
        self.assertEqual(cons["duplicates_removed"], 1)
        self.assertEqual(cons["cross_team_duplicates"], 1)
        self.assertEqual(cons["df_consolidated"].iloc[0]["_source_team"], "IT")
        self.assertEqual(cons["duplicate_preview_df"].iloc[0]["Baseline Team"], "Security")
        self.assertEqual(cons["duplicate_preview_df"].iloc[0]["Maintain Team"], "IT")

        # 2. Update baseline users (updates team from 'Security' -> 'IT', preserves Khmer name, adds G4A-200)
        ures = update_baseline_users_from_collected(df_base_users, cons["df_consolidated"])
        self.assertEqual(ures["added_users_count"], 1)
        self.assertEqual(ures["filled_fields_count"], 2)
        self.assertEqual(ures["team_updates_count"], 1)
        self.assertEqual(ures["team_comparison_df"].iloc[0]["Baseline Team"], "Security")
        self.assertEqual(ures["team_comparison_df"].iloc[0]["Maintain Team"], "IT")
        self.assertEqual(ures["team_comparison_df"].iloc[0]["Chosen Team"], "IT")
        u_by_id = ures["df_updated_users"].set_index("user_id")
        self.assertEqual(u_by_id.loc["G4A-100", "user_kh_name"], "សុខ")
        self.assertEqual(u_by_id.loc["G4A-100", "user_eng_name"], "Sok Eng")
        self.assertEqual(u_by_id.loc["G4A-100", "club"], "Eng")
        self.assertEqual(u_by_id.loc["G4A-100", "team"], "IT")
        self.assertEqual(u_by_id.loc["G4A-200", "user_eng_name"], "New Eval")

        # Re-running with the updated baseline and multi-team collected rows must be idempotent (0 team updates, no ping-pong)
        ures_rerun = update_baseline_users_from_collected(ures["df_updated_users"], df_collected)
        self.assertEqual(ures_rerun["team_updates_count"], 0)
        self.assertTrue(ures_rerun["team_comparison_df"].empty)

        # 3. Target worksheet listing blocks Master spreadsheet and lists target sheets
        mock_gc = MagicMock()
        ws1, ws2 = MagicMock(), MagicMock()
        ws1.title, ws2.title = "list Name 360-Degree", "Export_2026_R2"
        mock_gc.open_by_key.return_value.worksheets.return_value = [ws1, ws2]
        titles = list_target_spreadsheet_worksheets(mock_gc, "target_123", master_spreadsheet_id="master_999")
        self.assertEqual(titles, ["list Name 360-Degree", "Export_2026_R2"])
        with self.assertRaises(PermissionError):
            list_target_spreadsheet_worksheets(mock_gc, "master_999", master_spreadsheet_id="master_999")

        # 4. Sync updated baseline users to Baseline Google Sheet (blocks Viewer & Master Sheet)
        from src.formalize_dashboard import sync_updated_users_to_baseline_sheet

        with self.assertRaises(PermissionError):
            sync_updated_users_to_baseline_sheet("viewer", mock_gc, ures["df_updated_users"], spreadsheet_id="cp_123")
        with self.assertRaises(PermissionError):
            sync_updated_users_to_baseline_sheet(
                "admin", mock_gc, ures["df_updated_users"], spreadsheet_id="master_999", master_spreadsheet_id="master_999"
            )
        with patch(
            "src.formalize_dashboard.replace_worksheet_snapshot",
            return_value={"status": "replaced", "rows_written": len(ures["df_updated_users"])},
        ) as mock_rep:
            sres = sync_updated_users_to_baseline_sheet(
                "admin", mock_gc, ures["df_updated_users"], spreadsheet_id="cp_123", users_tab="user"
            )
        mock_rep.assert_called_once()
        self.assertEqual(sres["status"], "synced")
        self.assertEqual(sres["rows_written"], 2)

    def test_working_only_baseline_users_and_dual_sheet_sync(self):
        from src.formalize_dashboard import (
            sync_updated_baseline_to_sheet,
            update_baseline_users_from_collected,
        )

        df_base_users = pd.DataFrame([
            {
                "user_id": "G4A-100", "user_kh_name": "សុខ", "user_eng_name": "Sok",
                "user_supervisor_id": "G4A-001", "supervisor_name": "Boss",
                "role": "Lead", "club": "Eng", "team": "IT", "unit": "Tech", "status": "working",
            },
            {
                "user_id": "G4A-901", "user_kh_name": "", "user_eng_name": "Resigned User",
                "user_supervisor_id": "G4A-001", "supervisor_name": "Boss",
                "role": "Staff", "club": "Eng", "team": "IT", "unit": "Tech", "status": "resigned",
            },
            {
                "user_id": "G4A-902", "user_kh_name": "", "user_eng_name": "Overview Not Working",
                "user_supervisor_id": "G4A-001", "supervisor_name": "Boss",
                "role": "Staff", "club": "Eng", "team": "IT", "unit": "Tech", "status": "working",
            },
        ])
        df_collected = pd.DataFrame([
            {
                "employee_user_id": "G4A-100", "employee_name": "Sok", "employee_club": "Eng", "employee_team": "IT",
                "evaluator_user_id": "G4A-200", "evaluator_name": "Active Eval", "evaluator_club": "Eng", "evaluator_team": "IT",
                "relationship_type": "Peer", "strength": "1", "status": "ACTIVE", "year": "2026",
                "_source_team": "IT", "_source_row_number": "2",
            },
        ])

        ures = update_baseline_users_from_collected(
            df_base_users,
            df_collected,
            working_only=True,
            working_ids={"G4A-100", "G4A-200"},
            not_working_ids={"G4A-902"},
        )
        self.assertEqual(ures["non_working_removed_count"], 2)
        self.assertEqual(ures["updated_user_count"], 2)
        self.assertEqual(set(ures["df_updated_users"]["user_id"]), {"G4A-100", "G4A-200"})

        mock_gc = MagicMock()
        with self.assertRaises(PermissionError):
            sync_updated_baseline_to_sheet(
                "viewer", mock_gc, ures["df_updated_users"], df_updated_master=df_collected, spreadsheet_id="cp_123"
            )
        with self.assertRaises(PermissionError):
            sync_updated_baseline_to_sheet(
                "admin", mock_gc, ures["df_updated_users"], df_updated_master=df_collected,
                spreadsheet_id="master_999", master_spreadsheet_id="master_999"
            )

        with patch(
            "src.formalize_dashboard.replace_worksheet_snapshot",
            side_effect=[
                {"status": "replaced", "rows_written": len(ures["df_updated_users"])},
                {"status": "replaced", "rows_written": len(df_collected)},
            ],
        ) as mock_rep:
            sres = sync_updated_baseline_to_sheet(
                "admin",
                mock_gc,
                ures["df_updated_users"],
                df_updated_master=df_collected,
                spreadsheet_id="cp_123",
                users_tab="user",
                master_tab="evaluation_master",
            )
        self.assertEqual(mock_rep.call_count, 2)
        self.assertEqual(sres["status"], "synced")
        self.assertEqual(sres["users_worksheet"], "user")
        self.assertEqual(sres["users_rows_written"], 2)
        self.assertEqual(sres["master_worksheet"], "evaluation_master")
        self.assertEqual(sres["master_rows_written"], 1)
        written_master_df = mock_rep.call_args_list[1].args[2]
        self.assertNotIn("_source_team", written_master_df.columns)
        self.assertIn("employee_user_id", written_master_df.columns)

    def test_overview_relationship_unique_rows_split_by_type(self):
        from src.ui.tab_monitor import _compute_overview_relationship_counts

        df_members = pd.DataFrame([
            {"Employee ID": "G4A-100", "Peer Count": "5", "Subordinate Count": "2", "Supervisor Count": "1"},
            {"Employee ID": "G4A-100", "Peer Count": "5", "Subordinate Count": "2", "Supervisor Count": "1"},
            {"Employee ID": "G4A-200", "Peer Count": "4", "Subordinate Count": "0", "Supervisor Count": "1"},
        ])
        res_m = _compute_overview_relationship_counts(df_members)
        self.assertEqual(res_m, {"total": 13, "peer": 9, "subordinate": 2, "supervisor": 2})

        df_collected = pd.DataFrame([
            {"employee_user_id": "G4A-100", "evaluator_user_id": "G4A-200", "relationship_type": "Peer", "year": "2026"},
            {"employee_user_id": "G4A-100", "evaluator_user_id": "G4A-200", "relationship_type": "Peer", "year": "2026"},
            {"employee_user_id": "G4A-100", "evaluator_user_id": "G4A-001", "relationship_type": "Supervisor", "year": "2026"},
            {"employee_user_id": "G4A-100", "evaluator_user_id": "G4A-300", "relationship_type": "Subordinate", "year": "2026"},
        ])
        res_c = _compute_overview_relationship_counts(df_members, df_collected)
        self.assertEqual(res_c, {"total": 3, "peer": 1, "subordinate": 1, "supervisor": 1})

    def test_overview_working_members_matches_collect_working_baseline_users(self):
        from src.formalize_dashboard import update_baseline_users_from_collected
        from src.ui.page_collect import _extract_overview_employment_sets
        from src.ui.tab_monitor import _compute_overview_member_counts

        df_members = pd.DataFrame([
            {"Team": "Ingredients", "Employee ID": "G4B-400", "Employment Status": "WORKING", "Collection Status": "COMPLETED"},
            {"Team": "Finish Goods", "Employee ID": "G4B-400", "Employment Status": "WORKING", "Collection Status": "COMPLETED"},
            {"Team": "Electrical", "Employee ID": "G4A-285", "Employment Status": "WORKING", "Collection Status": "COMPLETED"},
            {"Team": "Electricity", "Employee ID": "G4A-285", "Employment Status": "WORKING", "Collection Status": "NOT_STARTED"},
            {"Team": "IT", "Employee ID": "G4A-100", "Employment Status": "WORKING", "Collection Status": "IN_PROGRESS"},
            {"Team": "IT", "Employee ID": "G4A-999", "Employment Status": "NOT_WORKING", "Collection Status": "NOT_STARTED"},
        ])
        snapshot = {"reports": {"member_progress": df_members}}
        ov_counts = _compute_overview_member_counts(df_members)
        working_ids, not_working_ids = _extract_overview_employment_sets(snapshot)

        df_base_users = pd.DataFrame([
            {
                "user_id": "G4B-400", "user_kh_name": "", "user_eng_name": "Kheun",
                "user_supervisor_id": "G4A-001", "supervisor_name": "Boss",
                "role": "Staff", "club": "Ops", "team": "Finish Goods", "unit": "Ops", "status": "working",
            },
            {
                "user_id": "G4A-285", "user_kh_name": "", "user_eng_name": "Khun",
                "user_supervisor_id": "G4A-001", "supervisor_name": "Boss",
                "role": "Staff", "club": "Eng", "team": "Electrical", "unit": "Eng", "status": "working",
            },
            {
                "user_id": "G4A-100", "user_kh_name": "", "user_eng_name": "Sok",
                "user_supervisor_id": "G4A-001", "supervisor_name": "Boss",
                "role": "Lead", "club": "IT", "team": "IT", "unit": "Tech", "status": "working",
            },
            {
                "user_id": "G4A-999", "user_kh_name": "", "user_eng_name": "Old",
                "user_supervisor_id": "G4A-001", "supervisor_name": "Boss",
                "role": "Staff", "club": "IT", "team": "IT", "unit": "Tech", "status": "resigned",
            },
        ])
        df_collected = pd.DataFrame([
            {
                "employee_user_id": "G4B-400", "employee_name": "Kheun", "employee_club": "Ops", "employee_team": "Ingredients",
                "evaluator_user_id": "G4A-100", "evaluator_name": "Sok", "evaluator_club": "IT", "evaluator_team": "IT",
                "relationship_type": "Peer", "strength": "1", "status": "ACTIVE", "year": "2026",
                "_source_team": "Ingredients", "_source_row_number": "2",
            },
        ])

        ures = update_baseline_users_from_collected(
            df_base_users,
            df_collected,
            working_only=True,
            working_ids=working_ids,
            not_working_ids=not_working_ids,
        )
        self.assertEqual(ov_counts["working_members"], 3)
        self.assertEqual(ov_counts["completed_members"], 2)
        self.assertEqual(ov_counts["in_progress_members"], 1)
        self.assertEqual(ov_counts["not_started_members"], 0)
        self.assertEqual(ov_counts["working_members"], ures["updated_user_count"])

    def test_local_session_snapshot_save_restore_and_clear(self):
        import tempfile

        from src.workflow_state import (
            clear_local_session_snapshot,
            restore_local_session_snapshot,
            save_local_session_snapshot,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            snap_dir = Path(tmpdir) / ".session_snapshot"
            state_src = {
                "tab2_df_users": pd.DataFrame([
                    {
                        "user_id": "00123", "user_kh_name": "", "user_eng_name": "Sok",
                        "user_supervisor_id": "00001", "supervisor_name": "Boss",
                        "role": "Lead", "club": "IT", "team": "IT", "unit": "Tech", "status": "working",
                    },
                    {
                        "user_id": "00456", "user_kh_name": "", "user_eng_name": "Peer",
                        "user_supervisor_id": "00001", "supervisor_name": "Boss",
                        "role": "Staff", "club": "IT", "team": "IT", "unit": "Tech", "status": "working",
                    },
                ]),
                "tab2_df_master_baseline": pd.DataFrame([
                    {
                        "employee_user_id": "00123", "employee_name": "Sok", "employee_club": "IT", "employee_team": "IT",
                        "evaluator_user_id": "00456", "evaluator_name": "Peer", "evaluator_club": "IT", "evaluator_team": "IT",
                        "relationship_type": "Peer", "strength": "1", "status": "ACTIVE", "year": "2026",
                    }
                ]),
                "tab2_df_collected": pd.DataFrame([
                    {
                        "employee_user_id": "00123", "employee_name": "Sok", "employee_club": "IT", "employee_team": "IT",
                        "evaluator_user_id": "00456", "evaluator_name": "Peer", "evaluator_club": "IT", "evaluator_team": "IT",
                        "relationship_type": "Peer", "strength": "1", "status": "ACTIVE", "year": "2026",
                    }
                ]),
                "nav_active_section": "Data Processing",
                "tab2_step": 2,
                "tab2_reconcile_input_hash": "abc123",
                "tab2_review_confirmed": True,
                "tab2_review_confirmed_hash": "abc123",
            }
            self.assertTrue(save_local_session_snapshot(snapshot_dir=snap_dir, state=state_src))
            self.assertFalse(save_local_session_snapshot(snapshot_dir=snap_dir, state=state_src))

            state_new = {}
            self.assertTrue(restore_local_session_snapshot(snapshot_dir=snap_dir, state=state_new, restore_nav=True))
            self.assertEqual(state_new["nav_active_section"], "Data Processing")
            self.assertEqual(state_new["tab2_df_users"].iloc[0]["user_id"], "00123")
            self.assertIsNotNone(state_new.get("tab2_validation_reconcile"))
            self.assertTrue(state_new["tab2_review_confirmed"])

            clear_local_session_snapshot(snapshot_dir=snap_dir)
            self.assertFalse(snap_dir.exists())

    def test_workflow_stage_processing_completed_without_separate_master_baseline(self):
        from src.formalize_dashboard import commit_staging_changes_and_revalidate
        from src.workflow_state import STAGE_STATUS_COMPLETED, compute_workflow_stage_statuses

        df_u = pd.DataFrame([
            {
                "user_id": "00123", "user_kh_name": "", "user_eng_name": "Sok",
                "user_supervisor_id": "00001", "supervisor_name": "Boss",
                "role": "Lead", "club": "IT", "team": "IT", "unit": "Tech", "status": "working",
            },
            {
                "user_id": "00456", "user_kh_name": "", "user_eng_name": "Peer",
                "user_supervisor_id": "00001", "supervisor_name": "Boss",
                "role": "Staff", "club": "IT", "team": "IT", "unit": "Tech", "status": "working",
            },
        ])
        df_c = pd.DataFrame([
            {
                "employee_user_id": "00123", "employee_name": "Sok", "employee_club": "IT", "employee_team": "IT",
                "evaluator_user_id": "00456", "evaluator_name": "Peer", "evaluator_club": "IT", "evaluator_team": "IT",
                "relationship_type": "Peer", "strength": "1", "status": "ACTIVE", "year": "2026",
                "_source_team": "IT", "_source_spreadsheet_id": "s1", "_source_row_number": "2",
            }
        ])
        res = commit_staging_changes_and_revalidate(
            role="admin",
            df_original_collected=df_c,
            df_candidate_collected=df_c,
            df_users=df_u,
            df_master_baseline=None,
            action_label="Test",
            action_details="Test",
        )
        state = {
            "tab2_df_users": df_u,
            "tab2_df_collected": res["df_collected"],
            "tab2_validation_reconcile": res["validation_reconcile"],
            "tab2_reconcile_input_hash": res["reconcile_input_hash"],
        }
        wf = compute_workflow_stage_statuses(None, state=state)
        self.assertTrue(wf["reconcile_fresh"])
        self.assertEqual(wf["stages"]["Data Processing"]["status"], STAGE_STATUS_COMPLETED)

    def test_compute_most_selected_peers_ranking_dedup_year_scope_and_exclusions(self):
        from src.formalize_dashboard import compute_most_selected_peers

        # Empty / None input returns has_data=False cleanly
        empty_res = compute_most_selected_peers(None)
        self.assertFalse(empty_res["has_data"])
        self.assertTrue(empty_res["df_ranked"].empty)

        df_users = pd.DataFrame([
            {"user_id": "G4A-101", "user_eng_name": "Alice Peer", "team": "IT", "club": "Tech", "status": "working"},
            {"user_id": "G4A-102", "user_eng_name": "Bob Peer", "team": "Finance", "club": "Corp", "status": "working"},
            {"user_id": "G4A-201", "user_eng_name": "Emp One", "team": "IT", "club": "Tech", "status": "working"},
            {"user_id": "G4A-202", "user_eng_name": "Emp Two", "team": "IT", "club": "Tech", "status": "working"},
            {"user_id": "G4A-203", "user_eng_name": "Emp Three", "team": "Finance", "club": "Corp", "status": "working"},
            {"user_id": "G4A-999", "user_eng_name": "Resigned Peer", "team": "IT", "club": "Tech", "status": "resigned"},
        ])

        df_eval = pd.DataFrame([
            # Alice selected by 3 unique employees in 2026 (+ 1 duplicate cross-team row that must not double-count)
            {"employee_user_id": "G4A-201", "evaluator_user_id": "G4A-101", "evaluator_name": "Alice", "relationship_type": "Peer", "status": "ACTIVE", "year": "2026"},
            {"employee_user_id": "G4A-201", "evaluator_user_id": "G4A-101", "evaluator_name": "Alice", "relationship_type": "Peer", "status": "ACTIVE", "year": "2026"},
            {"employee_user_id": "G4A-202", "evaluator_user_id": "G4A-101", "evaluator_name": "Alice", "relationship_type": "Peer", "status": "ACTIVE", "year": "2026"},
            {"employee_user_id": "G4A-203", "evaluator_user_id": "G4A-101", "evaluator_name": "Alice", "relationship_type": "Peer", "status": "ACTIVE", "year": "2026"},
            # Bob selected by 1 employee in 2026
            {"employee_user_id": "G4A-201", "evaluator_user_id": "G4A-102", "evaluator_name": "Bob", "relationship_type": "Peer", "status": "ACTIVE", "year": "2026"},
            # Exclusions: Supervisor row, INACTIVE row, wrong year (2025), self-evaluation, resigned peer, invalid ID, template row
            {"employee_user_id": "G4A-202", "evaluator_user_id": "G4A-102", "evaluator_name": "Bob", "relationship_type": "Supervisor", "status": "ACTIVE", "year": "2026"},
            {"employee_user_id": "G4A-203", "evaluator_user_id": "G4A-102", "evaluator_name": "Bob", "relationship_type": "Peer", "status": "INACTIVE", "year": "2026"},
            {"employee_user_id": "G4A-203", "evaluator_user_id": "G4A-102", "evaluator_name": "Bob", "relationship_type": "Peer", "status": "ACTIVE", "year": "2025"},
            {"employee_user_id": "G4A-102", "evaluator_user_id": "G4A-102", "evaluator_name": "Bob", "relationship_type": "Peer", "status": "ACTIVE", "year": "2026"},
            {"employee_user_id": "G4A-201", "evaluator_user_id": "G4A-999", "evaluator_name": "Resigned", "relationship_type": "Peer", "status": "ACTIVE", "year": "2026"},
            {"employee_user_id": "G4A-201", "evaluator_user_id": "BAD ID!", "evaluator_name": "Bad", "relationship_type": "Peer", "status": "ACTIVE", "year": "2026"},
            {"employee_user_id": "example", "evaluator_user_id": "template", "evaluator_name": "Tpl", "relationship_type": "Peer", "status": "ACTIVE", "year": "2026"},
        ])

        res = compute_most_selected_peers(df_eval, df_users=df_users, evaluation_year="2026", top_n=10)
        self.assertTrue(res["has_data"])
        self.assertEqual(res["summary"]["total_unique_peer_selections"], 4)
        self.assertEqual(res["summary"]["unique_peers_selected"], 2)
        self.assertEqual(res["summary"]["top_peer_id"], "G4A-101")
        self.assertEqual(res["summary"]["top_peer_name"], "Alice Peer")
        self.assertEqual(res["summary"]["max_selections"], 3)
        self.assertEqual(res["summary"]["excluded_duplicate_count"], 1)
        self.assertGreaterEqual(res["summary"]["excluded_invalid_count"], 3)
        self.assertEqual(list(res["df_ranked"]["evaluator_user_id"]), ["G4A-101", "G4A-102"])
        self.assertEqual(list(res["df_ranked"]["selection_count"]), [3, 1])

        # Team filter scopes to Finance only
        fin_res = compute_most_selected_peers(
            df_eval, df_users=df_users, evaluation_year="2026", team_filter="Finance"
        )
        self.assertTrue(fin_res["has_data"])
        self.assertEqual(list(fin_res["df_ranked"]["evaluator_user_id"]), ["G4A-102"])

        # Team aggregation ranks IT (3 selections) ahead of Finance (1 selection)
        from src.formalize_dashboard import compute_peer_selections_by_team

        df_teams = compute_peer_selections_by_team(res["df_all_ranked"], top_n=10)
        self.assertEqual(list(df_teams["team"]), ["IT", "Finance"])
        self.assertEqual(list(df_teams["total_selections"]), [3, 1])
        self.assertEqual(df_teams.iloc[0]["top_peer_name"], "Alice Peer")
        df_teams_search = compute_peer_selections_by_team(res["df_all_ranked"], search_query="bob")
        self.assertEqual(list(df_teams_search["team"]), ["Finance"])
        self.assertEqual(int(df_teams_search.iloc[0]["rank"]), 2)

    def test_validation_and_reconciliation_verify_against_accounting_working_ids(self):
        # standardized_users has G4A-180 and STALE_STD, but is missing KFP1-058 (which IS in Accounting)
        df_std = pd.DataFrame([
            {"user_id": "G4A-180", "user_eng_name": "YEAB DALIN", "team": "Quality Control"},
            {"user_id": "STALE_STD", "user_eng_name": "Resigned User", "team": "Quality Control"},
        ])
        df_coll = pd.DataFrame([
            {
                "employee_user_id": "G4A-180", "employee_name": "YEAB DALIN",
                "employee_club": "QC", "employee_team": "Quality Control",
                "evaluator_user_id": "KFP1-058", "evaluator_name": "ROEN USA",
                "evaluator_club": "FST", "evaluator_team": "Laboratory",
                "relationship_type": "Peer", "strength": "1", "status": "ACTIVE", "year": "2026",
            },
            {
                "employee_user_id": "G4A-180", "employee_name": "YEAB DALIN",
                "employee_club": "QC", "employee_team": "Quality Control",
                "evaluator_user_id": "STALE_STD", "evaluator_name": "Resigned User",
                "evaluator_club": "QC", "evaluator_team": "Quality Control",
                "relationship_type": "Peer", "strength": "1", "status": "ACTIVE", "year": "2026",
            },
        ])
        df_master = pd.DataFrame(columns=list(df_coll.columns))

        # Accounting working IDs include G4A-180 and KFP1-058, but NOT STALE_STD
        res = run_formalize_validation_and_reconciliation(
            df_collected=df_coll,
            df_master_baseline=df_master,
            df_standardized_users=df_std,
            accounting_working_ids={"G4A-180", "KFP1-058"},
        )
        unk_df = res["validation"]["unknown_user_ids"]
        self.assertEqual(len(unk_df), 1)
        self.assertEqual(unk_df.iloc[0]["evaluator_user_id"], "STALE_STD")
        self.assertEqual(res["reconciliation"]["summary"]["added_records"], 1)
        self.assertEqual(len(res["reconciliation"]["df_rejected"]), 1)

        # Case-insensitive ID matching + Overview extra_direct_reports subordinate backfill
        df_lower = pd.DataFrame([
            {
                "employee_user_id": "g4a-180", "employee_name": "YEAB DALIN",
                "employee_club": "QC", "employee_team": "Quality Control",
                "evaluator_user_id": "kfp1-058", "evaluator_name": "ROEN USA",
                "evaluator_club": "FST", "evaluator_team": "Laboratory",
                "relationship_type": "Peer", "strength": "1", "status": "ACTIVE", "year": "2026",
            },
        ])
        res_aligned = run_formalize_validation_and_reconciliation(
            df_collected=df_lower,
            df_master_baseline=df_master,
            df_standardized_users=df_std,
            auto_backfill_subordinates=True,
            accounting_working_ids={"G4A-180", "KFP1-058"},
            extra_direct_reports={"KFP1-058": ["G4A-180"]},
        )
        self.assertEqual(res_aligned["validation"]["summary"]["unknown_user_ids"], 0)
        self.assertEqual(len(res_aligned["reconciliation"]["df_rejected"]), 0)
        df_upd = res_aligned["reconciliation"]["df_updated_master"]
        sub_rows = df_upd[df_upd["relationship_type"] == "Subordinate"]
        self.assertEqual(len(sub_rows), 1)
        self.assertEqual(sub_rows.iloc[0]["employee_user_id"], "KFP1-058")
        self.assertEqual(sub_rows.iloc[0]["evaluator_user_id"], "G4A-180")
        self.assertEqual(sub_rows.iloc[0]["employee_name"], "ROEN USA")

    def test_baseline_user_enrichment_priority_and_exact_accounting_names(self):
        from src.formalize_dashboard import update_baseline_users_from_collected

        # Existing baseline has 1 user with stale spelling and blank metadata; 3 more users are newly discovered
        df_base_users = pd.DataFrame([
            {
                "user_id": "G4A-001",
                "user_kh_name": "",
                "user_eng_name": "sokha old",
                "user_supervisor_id": "",
                "supervisor_name": "",
                "role": "",
                "club": "Ops",
                "team": "QC",
                "unit": "",
                "status": "working",
            },
        ])
        df_collected = pd.DataFrame([
            # G4A-001 has explicit Supervisor relationship -> SUP-REL (must beat team_member SUP-TM and Account SUP-ACC)
            {
                "employee_user_id": "G4A-001", "employee_name": "Sokha Typo",
                "employee_club": "Ops", "employee_team": "QC",
                "evaluator_user_id": "SUP-REL", "evaluator_name": "Rel Manager Typo",
                "evaluator_club": "Ops", "evaluator_team": "QC",
                "relationship_type": "Supervisor", "strength": "1", "status": "ACTIVE", "year": "2026",
            },
            # G4A-002 has no Supervisor row, only Peer -> must fall back to team_member (global_direct_reports -> SUP-TM)
            {
                "employee_user_id": "G4A-002", "employee_name": "Dara Sheet",
                "employee_club": "Tech", "employee_team": "IT",
                "evaluator_user_id": "G4A-001", "evaluator_name": "Sokha Typo",
                "evaluator_club": "Ops", "evaluator_team": "QC",
                "relationship_type": "Peer", "strength": "1", "status": "ACTIVE", "year": "2026",
            },
            # G4A-003 has neither Supervisor row nor team_member supervisor -> must fall back to Accounting (SUP-ACC)
            {
                "employee_user_id": "G4A-003", "employee_name": "Vanna Sheet",
                "employee_club": "", "employee_team": "Finance",
                "evaluator_user_id": "G4A-002", "evaluator_name": "Dara Sheet",
                "evaluator_club": "Tech", "evaluator_team": "IT",
                "relationship_type": "Peer", "strength": "1", "status": "ACTIVE", "year": "2026",
            },
        ])
        accounting_records = {
            "G4A-001": {
                "name": "SOKHA EXACT",
                "name_kh": "សុខា",
                "role": "QC Officer",
                "unit": "Unit A",
                "club": "Ops",
                "team": "QC",
                "supervisor_id": "SUP-ACC",
            },
            "G4A-002": {
                "name": "DARA EXACT",
                "name_kh": "តារា",
                "role": "IT Specialist",
                "unit": "Unit B",
                "club": "Tech",
                "team": "IT",
                "supervisor_id": "SUP-ACC",
            },
            "G4A-003": {
                "name": "VANNA EXACT",
                "name_kh": "វណ្ណា",
                "role": "Accountant",
                "unit": "Unit C",
                "club": "Corp",
                "team": "Finance",
                "supervisor_id": "SUP-ACC",
            },
            "SUP-REL": {"name": "REL MANAGER EXACT", "role": "QC Lead", "unit": "Unit A"},
            "SUP-TM": {"name": "TM MANAGER EXACT", "role": "IT Lead", "unit": "Unit B"},
            "SUP-ACC": {"name": "ACC MANAGER EXACT", "role": "Finance Lead", "unit": "Unit C"},
        }
        global_direct_reports = {
            "SUP-TM": ["G4A-001", "G4A-002"],
        }

        res = update_baseline_users_from_collected(
            df_base_users,
            df_collected,
            accounting_records=accounting_records,
            global_direct_reports=global_direct_reports,
        )
        u_by_id = res["df_updated_users"].set_index("user_id")

        # 1. Exact Accounting names enforced for both existing and new users
        self.assertEqual(u_by_id.loc["G4A-001", "user_eng_name"], "SOKHA EXACT")
        self.assertEqual(u_by_id.loc["G4A-002", "user_eng_name"], "DARA EXACT")
        self.assertEqual(u_by_id.loc["G4A-003", "user_eng_name"], "VANNA EXACT")
        self.assertEqual(u_by_id.loc["SUP-REL", "user_eng_name"], "REL MANAGER EXACT")

        # 2. Supervisor ID priority: Relationship > team_member > Accounting
        self.assertEqual(u_by_id.loc["G4A-001", "user_supervisor_id"], "SUP-REL")
        self.assertEqual(u_by_id.loc["G4A-001", "supervisor_name"], "REL MANAGER EXACT")
        self.assertEqual(u_by_id.loc["G4A-002", "user_supervisor_id"], "SUP-TM")
        self.assertEqual(u_by_id.loc["G4A-002", "supervisor_name"], "TM MANAGER EXACT")
        self.assertEqual(u_by_id.loc["G4A-003", "user_supervisor_id"], "SUP-ACC")
        self.assertEqual(u_by_id.loc["G4A-003", "supervisor_name"], "ACC MANAGER EXACT")

        # 3. Missing metadata (user_kh_name, role, unit, club) populated from Accounting fallback
        self.assertEqual(u_by_id.loc["G4A-001", "user_kh_name"], "សុខា")
        self.assertEqual(u_by_id.loc["G4A-001", "role"], "QC Officer")
        self.assertEqual(u_by_id.loc["G4A-001", "unit"], "Unit A")
        self.assertEqual(u_by_id.loc["G4A-003", "club"], "Corp")
        self.assertEqual(u_by_id.loc["G4A-003", "role"], "Accountant")
        self.assertEqual(u_by_id.loc["G4A-003", "unit"], "Unit C")

        # 4. Enrichment summary counts accurately tracked
        enr = res["enrichment_summary"]
        self.assertEqual(enr["supervisor_from_relationship"], 1)
        self.assertEqual(enr["supervisor_from_team_member"], 1)
        self.assertEqual(enr["supervisor_from_accounting"], 1)

        # 5. Re-running on updated baseline is idempotent (0 new fills)
        res_rerun = update_baseline_users_from_collected(
            res["df_updated_users"],
            df_collected,
            accounting_records=accounting_records,
            global_direct_reports=global_direct_reports,
        )
        self.assertEqual(res_rerun["added_users_count"], 0)
        self.assertEqual(res_rerun["filled_fields_count"], 0)

    def test_account_excel_bytes_enrichment_and_sheet_sync_guards(self):
        import io
        from xml.sax.saxutils import escape
        import zipfile

        from src.account_data import (
            load_account_employees_from_bytes,
            sync_account_excel_to_google_sheet,
        )

        # Build a minimal valid in-memory XLSX with all Accounting columns including leading-zero Code
        headers = ["Code", "Name (Kh)", "Name (Eng)", "Position", "Unit", "Group", "Team", "Supervisor ID"]
        rows_data = [
            headers,
            ["00123", "សុខា", "SOKHA EXACT", "QC Officer", "Unit A", "Ops", "Quality Control", "KFP1-052"],
            ["G4A-061", "វឿង ចន្ថា", "VOEUNG CHANTHA", "Analyst", "Unit B", "Ops", "Quality Control", "KFP1-052"],
        ]

        def _col_name(idx: int) -> str:
            return chr(ord("A") + idx)

        sheet_rows_xml = []
        for r_idx, row_vals in enumerate(rows_data, start=1):
            cells_xml = "".join(
                f'<c r="{_col_name(c_idx)}{r_idx}" t="inlineStr"><is><t>{escape(val)}</t></is></c>'
                for c_idx, val in enumerate(row_vals)
            )
            sheet_rows_xml.append(f'<row r="{r_idx}">{cells_xml}</row>')

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(
                "xl/workbook.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                '<sheets><sheet name="Employees" sheetId="1" r:id="rId1"/></sheets></workbook>',
            )
            zf.writestr(
                "xl/_rels/workbook.xml.rels",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
                'Target="worksheets/sheet1.xml"/></Relationships>',
            )
            zf.writestr(
                "xl/worksheets/sheet1.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f'<sheetData>{"".join(sheet_rows_xml)}</sheetData></worksheet>',
            )
        xlsx_bytes = buf.getvalue()

        parsed = load_account_employees_from_bytes(xlsx_bytes, filename="EmployeeList-2026.xlsx")
        self.assertEqual(parsed["working_ids"], {"00123", "G4A-061"})
        self.assertEqual(parsed["records_by_id"]["00123"]["name"], "SOKHA EXACT")
        self.assertEqual(parsed["records_by_id"]["00123"]["name_kh"], "សុខា")
        self.assertEqual(parsed["records_by_id"]["00123"]["role"], "QC Officer")
        self.assertEqual(parsed["records_by_id"]["00123"]["unit"], "Unit A")
        self.assertEqual(parsed["records_by_id"]["00123"]["club"], "Ops")
        self.assertEqual(parsed["records_by_id"]["00123"]["supervisor_id"], "KFP1-052")

        # Guard checks: Viewer blocked, Master blocked, Report blocked
        mock_gc = MagicMock()
        with self.assertRaises(PermissionError):
            sync_account_excel_to_google_sheet(
                mock_gc, xlsx_bytes, spreadsheet_id="acc_sheet_123", role="viewer"
            )
        with self.assertRaises(PermissionError):
            sync_account_excel_to_google_sheet(
                mock_gc,
                xlsx_bytes,
                spreadsheet_id="master_999",
                role="admin",
                master_spreadsheet_id="master_999",
            )
        with self.assertRaises(PermissionError):
            sync_account_excel_to_google_sheet(
                mock_gc,
                xlsx_bytes,
                spreadsheet_id="report_999",
                role="admin",
                report_spreadsheet_id="report_999",
            )

        # Valid Admin sync writes full table to Accounting Google Sheet
        fake_ws = MagicMock()
        fake_ws.title = "Sheet1"
        fake_sh = MagicMock()
        fake_sh.worksheets.return_value = [fake_ws]
        mock_gc.open_by_key.return_value = fake_sh
        with patch(
            "src.formalize_dashboard.replace_worksheet_snapshot",
            return_value={"rows_written": 2},
        ) as mock_replace:
            sync_res = sync_account_excel_to_google_sheet(
                mock_gc,
                xlsx_bytes,
                spreadsheet_id="acc_sheet_123",
                role="admin",
                filename="EmployeeList-2026.xlsx",
                master_spreadsheet_id="master_999",
                report_spreadsheet_id="report_999",
            )
        self.assertEqual(sync_res["status"], "synced")
        self.assertEqual(sync_res["worksheet_name"], "Sheet1")
        self.assertEqual(sync_res["rows_written"], 2)
        self.assertEqual(sync_res["valid_employee_count"], 2)
        mock_replace.assert_called_once()
        written_df = mock_replace.call_args.args[2]
        self.assertEqual(list(written_df["Code"]), ["00123", "G4A-061"])
        self.assertIn("Position", written_df.columns)
        self.assertIn("Supervisor ID", written_df.columns)

    def test_extract_working_users_from_collected_relationships_vs_accounting(self):
        from src.formalize_dashboard import (
            extract_working_users_from_collected_relationships,
            update_baseline_users_from_collected,
        )

        # Combined relationships across teams:
        # - G4A-001 appears twice as employee_user_id (must be deduplicated) and is in Accounting
        # - G4A-002 appears as employee_user_id and is in Accounting
        # - G4A-999 appears as employee_user_id but is NOT in Accounting (resigned/not working)
        # - EVAL-ONLY appears ONLY as evaluator_user_id (not employee_user_id)
        df_collected = pd.DataFrame([
            {
                "employee_user_id": "G4A-001", "employee_name": "Emp One",
                "employee_club": "Ops", "employee_team": "Team A",
                "evaluator_user_id": "EVAL-ONLY", "evaluator_name": "Boss",
                "evaluator_club": "Exec", "evaluator_team": "Exec",
                "relationship_type": "Supervisor", "status": "ACTIVE", "year": "2026",
            },
            {
                "employee_user_id": "g4a-001", "employee_name": "Emp One",
                "employee_club": "Ops", "employee_team": "Team A",
                "evaluator_user_id": "G4A-002", "evaluator_name": "Emp Two",
                "evaluator_club": "IT", "evaluator_team": "Team B",
                "relationship_type": "Peer", "status": "ACTIVE", "year": "2026",
            },
            {
                "employee_user_id": "G4A-002", "employee_name": "Emp Two",
                "employee_club": "IT", "employee_team": "Team B",
                "evaluator_user_id": "G4A-001", "evaluator_name": "Emp One",
                "evaluator_club": "Ops", "evaluator_team": "Team A",
                "relationship_type": "Peer", "status": "ACTIVE", "year": "2026",
            },
            {
                "employee_user_id": "G4A-999", "employee_name": "Resigned",
                "employee_club": "IT", "employee_team": "Team B",
                "evaluator_user_id": "G4A-001", "evaluator_name": "Emp One",
                "evaluator_club": "Ops", "evaluator_team": "Team A",
                "relationship_type": "Peer", "status": "ACTIVE", "year": "2026",
            },
        ])
        acc_working_ids = {"G4A-001", "G4A-002", "EVAL-ONLY"}

        rel_res = extract_working_users_from_collected_relationships(
            df_collected, accounting_working_ids=acc_working_ids
        )
        self.assertTrue(rel_res["accounting_checked"])
        self.assertEqual(rel_res["unique_employee_ids"], {"G4A-001", "G4A-002", "G4A-999"})
        self.assertEqual(rel_res["working_ids"], {"G4A-001", "G4A-002"})
        self.assertEqual(rel_res["not_working_ids"], {"G4A-999"})

        ures = update_baseline_users_from_collected(
            None,
            df_collected,
            working_only=True,
            working_ids=rel_res["working_ids"],
            not_working_ids=rel_res["not_working_ids"],
        )
        self.assertEqual(set(ures["df_updated_users"]["user_id"]), {"G4A-001", "G4A-002"})
        self.assertEqual(ures["updated_user_count"], 2)

    def test_active_cycle_filter_excludes_historical_years_rounds_and_inactive_rows(self):
        from src.formalize_dashboard import (
            consolidate_unique_master_evaluations,
            filter_collected_active_cycle,
        )

        df_collected = pd.DataFrame([
            # Active 2026 Round 2 row -> KEEP
            {
                "employee_user_id": "G4A-001", "employee_name": "Emp One",
                "employee_club": "Ops", "employee_team": "Team A",
                "evaluator_user_id": "G4A-002", "evaluator_name": "Emp Two",
                "evaluator_club": "Ops", "evaluator_team": "Team A",
                "relationship_type": "Peer", "strength": "1", "status": "ACTIVE",
                "year": "2026", "evaluation_round": "2",
            },
            # Historical 2025 row -> EXCLUDE
            {
                "employee_user_id": "G4A-001", "employee_name": "Emp One",
                "employee_club": "Ops", "employee_team": "Team A",
                "evaluator_user_id": "G4A-003", "evaluator_name": "Emp Three",
                "evaluator_club": "Ops", "evaluator_team": "Team A",
                "relationship_type": "Peer", "strength": "1", "status": "ACTIVE",
                "year": "2025", "evaluation_round": "2",
            },
            # Round 1 2026 row -> EXCLUDE
            {
                "employee_user_id": "G4A-001", "employee_name": "Emp One",
                "employee_club": "Ops", "employee_team": "Team A",
                "evaluator_user_id": "G4A-004", "evaluator_name": "Emp Four",
                "evaluator_club": "Ops", "evaluator_team": "Team A",
                "relationship_type": "Peer", "strength": "1", "status": "ACTIVE",
                "year": "2026", "evaluation_round": "1",
            },
            # INACTIVE 2026 row -> EXCLUDE
            {
                "employee_user_id": "G4A-001", "employee_name": "Emp One",
                "employee_club": "Ops", "employee_team": "Team A",
                "evaluator_user_id": "G4A-005", "evaluator_name": "Emp Five",
                "evaluator_club": "Ops", "evaluator_team": "Team A",
                "relationship_type": "Peer", "strength": "1", "status": "INACTIVE",
                "year": "2026", "evaluation_round": "2",
            },
        ])

        f_res = filter_collected_active_cycle(
            df_collected, target_year="2026", target_round=2, exclude_inactive=True
        )
        self.assertEqual(f_res["input_rows"], 4)
        self.assertEqual(f_res["kept_rows"], 1)
        self.assertEqual(f_res["excluded_rows"], 3)
        self.assertEqual(f_res["excluded_other_year"], 1)
        self.assertEqual(f_res["excluded_other_round"], 1)
        self.assertEqual(f_res["excluded_inactive"], 1)

        c_res = consolidate_unique_master_evaluations(
            df_collected,
            default_year="2026",
            active_year_only=True,
            target_round=2,
        )
        self.assertEqual(c_res["unique_rows"], 1)
        self.assertEqual(c_res["excluded_non_cycle_rows"], 3)
        self.assertEqual(c_res["df_consolidated"].iloc[0]["evaluator_user_id"], "G4A-002")


if __name__ == "__main__":
    unittest.main()
