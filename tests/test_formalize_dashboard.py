"""Offline unit tests for Phase 3 Task 3A (src/formalize_dashboard.py)."""

from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import pandas as pd

from src.config import EVALUATION_COLUMNS, FINAL_MASTER_EXPORT_COLUMNS
from src.formalize_dashboard import (
    assert_admin_role,
    capture_destination_state,
    collect_teams_with_progress,
    execute_protected_master_sync,
    get_or_create_batch_run_context,
    load_checkpoints_from_local,
    load_checkpoints_from_uploads,
    prepare_master_export_preview,
    retry_execution_reports,
    run_formalize_validation_and_reconciliation,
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
        written_rows = [list(FINAL_MASTER_EXPORT_COLUMNS)] + df_export.fillna("").astype(str).values.tolist()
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


if __name__ == "__main__":
    unittest.main()
