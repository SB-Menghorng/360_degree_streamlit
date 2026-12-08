"""Offline tests for Phase 3 Task 3B (src/ui/tab_formalize.py)."""

import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import pandas as pd
import streamlit as st
from streamlit.testing.v1 import AppTest

from src.formalize_dashboard import run_formalize_validation_and_reconciliation
from src.ui.tab_formalize import (
    REVIEW_CATEGORIES,
    build_added_updated_table,
    build_validation_issues_table,
    check_local_checkpoints_availability,
    filter_review_dataframe,
    get_review_category_dataframe,
    render_formalize_tab,
    split_validation_errors_and_warnings,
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
        },
        {
            "employee_user_id": "00456",
            "employee_name": "User Two",
            "employee_club": "Club A",
            "employee_team": "TeamA",
            "evaluator_user_id": "00999",
            "evaluator_name": "Sup One",
            "evaluator_club": "Club A",
            "evaluator_team": "TeamA",
            "relationship_type": "Supervisor",
            "strength": "1",
            "status": "ACTIVE",
            "year": "2026",
        },
    ])


def _sample_collected_mixed_df() -> pd.DataFrame:
    return pd.DataFrame([
        # Updated status on baseline record (00123 <- 00456)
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
            "strength": "2",
            "status": "ACTIVE",
            "year": "2026",
            "_source_team": "TeamA",
            "_source_spreadsheet_id": "sid_a",
            "_source_row_number": "2",
        },
        # Added clean record (00123 <- 00999)
        {
            "employee_user_id": "00123",
            "employee_name": "User One",
            "employee_club": "Club A",
            "employee_team": "TeamA",
            "evaluator_user_id": "00999",
            "evaluator_name": "Sup One",
            "evaluator_club": "Club A",
            "evaluator_team": "TeamA",
            "relationship_type": "Supervisor",
            "strength": "1",
            "status": "ACTIVE",
            "year": "2026",
            "_source_team": "TeamA",
            "_source_spreadsheet_id": "sid_a",
            "_source_row_number": "3",
        },
        # Conflicting pair (00999 <- 00123)
        {
            "employee_user_id": "00999",
            "employee_name": "Sup One",
            "employee_club": "Club A",
            "employee_team": "TeamA",
            "evaluator_user_id": "00123",
            "evaluator_name": "User One",
            "evaluator_club": "Club A",
            "evaluator_team": "TeamA",
            "relationship_type": "Subordinate",
            "strength": "1",
            "status": "ACTIVE",
            "year": "2026",
            "_source_team": "TeamA",
            "_source_spreadsheet_id": "sid_a",
            "_source_row_number": "4",
        },
        {
            "employee_user_id": "00999",
            "employee_name": "Sup One",
            "employee_club": "Club A",
            "employee_team": "TeamA",
            "evaluator_user_id": "00123",
            "evaluator_name": "User One",
            "evaluator_club": "Club A",
            "evaluator_team": "TeamA",
            "relationship_type": "Peer",
            "strength": "1",
            "status": "ACTIVE",
            "year": "2026",
            "_source_team": "TeamA",
            "_source_spreadsheet_id": "sid_a",
            "_source_row_number": "5",
        },
        # Rejected unknown user ID
        {
            "employee_user_id": "NOPE1",
            "employee_name": "Ghost",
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
            "_source_team": "TeamB",
            "_source_spreadsheet_id": "sid_b",
            "_source_row_number": "2",
        },
    ])


def _make_named_upload(name: str, content: bytes) -> io.BytesIO:
    buf = io.BytesIO(content)
    buf.name = name
    return buf


class TestFormalizeUiHelpers(unittest.TestCase):
    def test_viewer_authorization_blocked(self):
        with self.assertRaises(PermissionError):
            render_formalize_tab("viewer")
        with self.assertRaises(PermissionError):
            render_formalize_tab(None)

    def test_validation_reconciliation_review_categories_search_and_csv(self):
        val_rec = run_formalize_validation_and_reconciliation(
            df_collected=_sample_collected_mixed_df(),
            df_master_baseline=_sample_baseline_df(),
            df_standardized_users=_sample_users_df(),
        )
        r_sum = val_rec["reconciliation"]["summary"]
        self.assertEqual(r_sum["collected_records"], 5)
        self.assertEqual(r_sum["updated_records"], 1)
        self.assertEqual(r_sum["added_records"], 1)
        self.assertEqual(r_sum["unchanged_records"], 0)
        self.assertEqual(r_sum["conflict_rows"], 2)
        self.assertEqual(r_sum["rejected_rows"], 1)
        self.assertEqual(r_sum["excluded_unreturned_records"], 1)

        errors, warnings = split_validation_errors_and_warnings(val_rec)
        self.assertTrue(any("Unknown or invalid user IDs" in e for e in errors))
        self.assertTrue(any("Reconciliation conflicts" in e for e in errors))
        self.assertTrue(any("Rejected collected rows" in e for e in errors))
        self.assertTrue(any("Excluded unreturned baseline records" in w for w in warnings))

        for category in REVIEW_CATEGORIES:
            df_cat, note = get_review_category_dataframe(val_rec, category)
            self.assertFalse(df_cat.empty, f"Expected non-empty table for {category}")
            self.assertTrue(bool(note))

        df_issues = build_validation_issues_table(val_rec["validation"])
        self.assertIn("BLOCKING", set(df_issues["severity"]))
        self.assertIn("NOPE1", set(df_issues["employee_user_id"]))

        df_added_updated = build_added_updated_table(val_rec["reconciliation"])
        self.assertEqual(set(df_added_updated["_reconcile_status"]), {"added", "updated"})

        filtered = filter_review_dataframe(df_added_updated, "added")
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered.iloc[0]["employee_user_id"], "00123")

        csv_text = filtered.to_csv(index=False).encode("utf-8-sig").decode("utf-8-sig")
        self.assertIn("00123", csv_text)
        self.assertIn("added", csv_text)


class TestFormalizeUiAppFlow(unittest.TestCase):
    def test_viewer_cannot_see_formalize_tab(self):
        st.cache_data.clear()
        with tempfile.TemporaryDirectory() as tmpdir:
            rdir = Path(tmpdir)
            with (
                patch("src.config.MONITORING_REPORTS_DIR", rdir),
                patch("src.monitoring_dashboard.MONITORING_REPORTS_DIR", rdir),
                patch("src.monitoring_dashboard.read_dashboard_passwords", return_value=("view-pass", "admin-pass")),
                patch("src.monitoring_dashboard.get_dashboard_setting", return_value=""),
            ):
                app_path = str(Path(__file__).resolve().parent.parent / "app.py")
                at = AppTest.from_file(app_path, default_timeout=10).run()
                at.text_input(key="login_password").set_value("view-pass")
                at.button[0].click().run()
                self.assertEqual(at.exception, [])
                self.assertEqual([b for b in at.button if b.key == "tab2_nav_step_1"], [])

    def test_admin_wizard_steps_1_to_3_state_persistence_collection_and_review(self):
        st.cache_data.clear()
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            rdir = root / "reports"
            rdir.mkdir()
            cp_dir = root / "checkpoints"
            cp_dir.mkdir()
            _sample_users_df().to_csv(cp_dir / "standardized_users.csv", index=False, encoding="utf-8-sig")
            _sample_baseline_df().to_csv(cp_dir / "master_relationships.csv", index=False, encoding="utf-8-sig")

            avail = check_local_checkpoints_availability(cp_dir)
            self.assertTrue(avail["available"])

            def fake_collect(gc, registry, progress_callback=None, **kwargs):
                if progress_callback:
                    progress_callback(1, 2, "TeamA")
                    progress_callback(2, 2, "TeamB")
                return _sample_collected_mixed_df(), [
                    {"team_name": "TeamB", "spreadsheet_id": "sid_b", "error": "403 Forbidden"}
                ]

            with (
                patch("src.config.MONITORING_REPORTS_DIR", rdir),
                patch("src.monitoring_dashboard.MONITORING_REPORTS_DIR", rdir),
                patch("src.monitoring_dashboard.read_dashboard_passwords", return_value=("view-pass", "admin-pass")),
                patch("src.monitoring_dashboard.get_dashboard_setting", return_value=""),
                patch("src.ui.tab_formalize.CHECKPOINTS_DIR", cp_dir),
                patch("src.ui.tab_formalize.load_spreadsheet_registry", return_value={"TeamA": {"spreadsheet_id": "sid_a"}, "TeamB": {"spreadsheet_id": "sid_b"}}),
                patch("src.ui.tab_formalize.get_authenticated_gspread_client", return_value=MagicMock()),
                patch("src.ui.tab_formalize.collect_teams_with_progress", side_effect=fake_collect),
            ):
                app_path = str(Path(__file__).resolve().parent.parent / "app.py")
                at = AppTest.from_file(app_path, default_timeout=10).run()
                at.text_input(key="login_password").set_value("admin-pass")
                at.button[0].click().run()
                self.assertEqual(at.exception, [])
                self.assertEqual(at.session_state["tab2_step"], 1)

                # Step 1A: Load local checkpoints
                at.button(key="tab2_load_local_cp_btn").click().run()
                self.assertEqual(at.exception, [])
                self.assertIsNotNone(at.session_state["tab2_df_users"])

                # Step 1B: Collect team updates with progress + collection errors
                at.button(key="tab2_collect_teams_btn").click().run()
                self.assertEqual(at.exception, [])
                self.assertEqual(len(at.session_state["tab2_df_collected"]), 5)
                self.assertEqual(len(at.session_state["tab2_collection_errors"]), 1)
                self.assertTrue(any("TeamB" in str(df_w.value) for df_w in at.dataframe))

                # Navigate to Step 2 and run validation & reconciliation
                at.button(key="tab2_step1_next_btn").click().run()
                self.assertEqual(at.session_state["tab2_step"], 2)
                at.button(key="tab2_run_reconcile_btn").click().run()
                self.assertEqual(at.exception, [])
                self.assertFalse(at.session_state["tab2_include_unreturned"])
                self.assertFalse(at.session_state["tab2_include_conflicted_baseline"])

                metric_labels = [m.label for m in at.metric]
                for expected in [
                    "Collected Records",
                    "Updated Records",
                    "Added Records",
                    "Unchanged Records",
                    "Conflicts",
                    "Rejected Records",
                    "Excluded Unreturned",
                ]:
                    self.assertIn(expected, metric_labels)

                # Navigate to Step 3 and verify category filtering, search, and back-navigation persistence
                at.button(key="tab2_step2_next_btn").click().run()
                self.assertEqual(at.session_state["tab2_step"], 3)

                at.selectbox(key="tab2_review_category").set_value("Added / Updated").run()
                at.text_input(key="tab2_review_search").set_value("added").run()
                self.assertEqual(at.exception, [])
                self.assertEqual(len(at.dataframe[-1].value), 1)
                self.assertEqual(at.dataframe[-1].value.iloc[0]["_reconcile_status"], "added")

                # Navigate back to Step 2 -> state preserved
                at.button(key="tab2_step3_back_btn").click().run()
                self.assertEqual(at.session_state["tab2_step"], 2)
                self.assertIsNotNone(at.session_state["tab2_validation_reconcile"])

    def test_uploaded_checkpoint_validation_errors_and_success(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            missing_cp_dir = Path(tmpdir) / "empty_cp"
            missing_cp_dir.mkdir()

            def _run_step1():
                from src.ui.tab_formalize import render_formalize_tab
                render_formalize_tab("admin")

            bad_users = _make_named_upload("standardized_users.csv", b"wrong_col\n00123\n")
            good_master = _make_named_upload(
                "master_relationships.csv",
                _sample_baseline_df().to_csv(index=False).encode("utf-8"),
            )
            with (
                patch("src.ui.tab_formalize.CHECKPOINTS_DIR", missing_cp_dir),
                patch("src.ui.tab_formalize.CHECKPOINT_SPREADSHEET_ID", ""),
                patch("src.ui.tab_formalize.TARGET_SPREADSHEET_ID", ""),
                patch("src.ui.tab_formalize.get_dashboard_setting", return_value=""),
                patch("src.ui.tab_formalize.load_spreadsheet_registry", return_value={"TeamA": {"spreadsheet_id": "sid_a"}}),
                patch(
                    "streamlit.file_uploader",
                    side_effect=lambda *args, **kwargs: (
                        bad_users if kwargs.get("key") == "tab2_upload_users" else good_master
                    ),
                ),
            ):
                at = AppTest.from_function(_run_step1, default_timeout=10).run()
                self.assertTrue(any("standardized_users.csv, master_relationships.csv" in w.value for w in at.warning))
                at.button(key="tab2_load_upload_cp_btn").click().run()
                self.assertEqual(at.exception, [])
                self.assertIsNone(at.session_state["tab2_df_users"])
                self.assertIn("standardized_users", at.session_state["tab2_checkpoint_error"])
                self.assertTrue(at.button(key="tab2_collect_teams_btn").disabled)

            good_users = _make_named_upload(
                "standardized_users.csv",
                _sample_users_df().to_csv(index=False).encode("utf-8"),
            )
            good_master_ok = _make_named_upload(
                "master_relationships.csv",
                _sample_baseline_df().to_csv(index=False).encode("utf-8"),
            )
            with (
                patch("src.ui.tab_formalize.CHECKPOINTS_DIR", missing_cp_dir),
                patch("src.ui.tab_formalize.CHECKPOINT_SPREADSHEET_ID", ""),
                patch("src.ui.tab_formalize.TARGET_SPREADSHEET_ID", ""),
                patch("src.ui.tab_formalize.get_dashboard_setting", return_value=""),
                patch("src.ui.tab_formalize.load_spreadsheet_registry", return_value={"TeamA": {"spreadsheet_id": "sid_a"}}),
                patch(
                    "streamlit.file_uploader",
                    side_effect=lambda *args, **kwargs: (
                        good_users if kwargs.get("key") == "tab2_upload_users" else good_master_ok
                    ),
                ),
            ):
                at = AppTest.from_function(_run_step1, default_timeout=10).run()
                at.button(key="tab2_load_upload_cp_btn").click().run()
                self.assertEqual(at.exception, [])
                self.assertIsNotNone(at.session_state["tab2_df_users"])
                self.assertEqual(at.session_state["tab2_checkpoint_error"], "")
                self.assertFalse(at.button(key="tab2_collect_teams_btn").disabled)

    def test_state_invalidation_on_checkpoint_collection_reconcile_errors_and_options(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cp_dir = Path(tmpdir) / "checkpoints"
            cp_dir.mkdir()
            _sample_users_df().to_csv(cp_dir / "standardized_users.csv", index=False, encoding="utf-8-sig")
            _sample_baseline_df().to_csv(cp_dir / "master_relationships.csv", index=False, encoding="utf-8-sig")

            def _run_formalize():
                from src.ui.tab_formalize import render_formalize_tab
                render_formalize_tab("admin")

            with (
                patch("src.ui.tab_formalize.CHECKPOINTS_DIR", cp_dir),
                patch("src.ui.tab_formalize.load_spreadsheet_registry", return_value={"TeamA": {"spreadsheet_id": "sid_a"}}),
                patch("src.ui.tab_formalize.get_authenticated_gspread_client", return_value=MagicMock()),
                patch(
                    "src.ui.tab_formalize.collect_teams_with_progress",
                    return_value=(_sample_collected_mixed_df(), []),
                ),
            ):
                at = AppTest.from_function(_run_formalize, default_timeout=10).run()
                # Auto-loaded local checkpoints; run collection -> step 2 -> reconcile
                at.button(key="tab2_collect_teams_btn").click().run()
                at.session_state["tab2_export_preview"] = {"dummy": True}
                at.session_state["tab2_previous_batch"] = {"run_id": "R1"}
                at.button(key="tab2_step1_next_btn").click().run()
                at.button(key="tab2_run_reconcile_btn").click().run()
                self.assertIsNotNone(at.session_state["tab2_validation_reconcile"])
                self.assertIsNone(at.session_state["tab2_export_preview"])

                # 1. Option change invalidates previous reconciliation & preview
                at.session_state["tab2_export_preview"] = {"dummy": True}
                at.checkbox(key="tab2_widget_include_unreturned").set_value(True).run()
                self.assertIsNone(at.session_state["tab2_validation_reconcile"])
                self.assertIsNone(at.session_state["tab2_export_preview"])

                # Re-run reconciliation cleanly
                at.button(key="tab2_run_reconcile_btn").click().run()
                self.assertIsNotNone(at.session_state["tab2_validation_reconcile"])

                # 2. Reconciliation failure clears old reconciliation but keeps upstream collection intact
                with patch(
                    "src.ui.tab_formalize.run_formalize_validation_and_reconciliation",
                    side_effect=RuntimeError("reconcile boom"),
                ):
                    at.button(key="tab2_run_reconcile_btn").click().run()
                self.assertEqual(at.exception, [])
                self.assertIsNone(at.session_state["tab2_validation_reconcile"])
                self.assertIn("reconcile boom", at.session_state["tab2_reconcile_error"])
                self.assertIsNotNone(at.session_state["tab2_df_collected"])
                self.assertIsNotNone(at.session_state["tab2_df_users"])

                # 3. Reloading local checkpoints invalidates collected data & downstream state
                at.button(key="tab2_step2_back_btn").click().run()
                at.button(key="tab2_load_local_cp_btn").click().run()
                self.assertIsNone(at.session_state["tab2_df_collected"])
                self.assertEqual(at.session_state["tab2_collection_errors"], [])
                self.assertIsNone(at.session_state["tab2_validation_reconcile"])

                # 4. Collection failure clears prior collected data & disables Step 2 navigation
                at.button(key="tab2_collect_teams_btn").click().run()
                self.assertIsNotNone(at.session_state["tab2_df_collected"])
                with patch(
                    "src.ui.tab_formalize.collect_teams_with_progress",
                    side_effect=RuntimeError("network down"),
                ):
                    at.button(key="tab2_collect_teams_btn").click().run()
                self.assertEqual(at.exception, [])
                self.assertIsNone(at.session_state["tab2_df_collected"])
                self.assertTrue(at.button(key="tab2_step1_next_btn").disabled)

                # 5. Checkpoint failure clears loaded checkpoints and all downstream state
                at.button(key="tab2_collect_teams_btn").click().run()
                self.assertIsNotNone(at.session_state["tab2_df_collected"])
                with patch(
                    "src.ui.tab_formalize.load_checkpoints_from_local",
                    side_effect=ValueError("corrupt checkpoint"),
                ):
                    at.button(key="tab2_load_local_cp_btn").click().run()
                self.assertEqual(at.exception, [])
                self.assertIsNone(at.session_state["tab2_df_users"])
                self.assertIsNone(at.session_state["tab2_df_master_baseline"])
                self.assertIsNone(at.session_state["tab2_df_collected"])
                self.assertIn("corrupt checkpoint", at.session_state["tab2_checkpoint_error"])


class TestFormalizeStep4SyncUi(unittest.TestCase):
    def _clean_collected_df(self) -> pd.DataFrame:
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
                "strength": "2",
                "status": "ACTIVE",
                "year": "2026",
                "_source_team": "TeamA",
                "_source_spreadsheet_id": "sid_a",
                "_source_row_number": "2",
            }
        ])

    def test_step4_prerequisites_direct_nav_blocking_errors_and_acknowledgments(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cp_dir = Path(tmpdir) / "checkpoints"
            cp_dir.mkdir()
            _sample_users_df().to_csv(cp_dir / "standardized_users.csv", index=False, encoding="utf-8-sig")
            _sample_baseline_df().to_csv(cp_dir / "master_relationships.csv", index=False, encoding="utf-8-sig")

            def _run_formalize():
                from src.ui.tab_formalize import render_formalize_tab
                render_formalize_tab("admin")

            # 1. Direct navigation to Step 4 without collection/reconciliation -> blocked
            with (
                patch("src.ui.tab_formalize.CHECKPOINTS_DIR", cp_dir),
                patch("src.ui.tab_formalize.load_spreadsheet_registry", return_value={"TeamA": {"spreadsheet_id": "sid_a"}}),
            ):
                at = AppTest.from_function(_run_formalize, default_timeout=10).run()
                at.button(key="tab2_nav_step_4").click().run()
                self.assertEqual(at.session_state["tab2_step"], 4)
                self.assertTrue(any("Step 4 Blocked" in e.value for e in at.error))
                self.assertEqual([b for b in at.button if b.key == "tab2_open_sync_dialog_btn"], [])

            # 2. Blocking validation errors (unknown_user_ids in mixed df) -> Step 4 blocked
            with (
                patch("src.ui.tab_formalize.CHECKPOINTS_DIR", cp_dir),
                patch("src.ui.tab_formalize.load_spreadsheet_registry", return_value={"TeamA": {"spreadsheet_id": "sid_a"}}),
                patch("src.ui.tab_formalize.get_authenticated_gspread_client", return_value=MagicMock()),
                patch(
                    "src.ui.tab_formalize.collect_teams_with_progress",
                    return_value=(
                        _sample_collected_mixed_df(),
                        [{"team_name": "TeamB", "spreadsheet_id": "sid_b", "error": "403 Forbidden"}],
                    ),
                ),
            ):
                at = AppTest.from_function(_run_formalize, default_timeout=10).run()
                at.button(key="tab2_collect_teams_btn").click().run()
                at.button(key="tab2_step1_next_btn").click().run()
                at.button(key="tab2_run_reconcile_btn").click().run()
                at.button(key="tab2_nav_step_4").click().run()
                self.assertTrue(any("Blocking validation errors remain" in e.value for e in at.error))

            # 3. Clean validation + conflicts + rejected + partial collection -> requires all 3 acknowledgments
            df_valid_coll_with_conflict = pd.DataFrame([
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
                    "_source_team": "TeamA",
                    "_source_spreadsheet_id": "sid_a",
                    "_source_row_number": "2",
                },
                {
                    "employee_user_id": "00123",
                    "employee_name": "User One",
                    "employee_club": "Club A",
                    "employee_team": "TeamA",
                    "evaluator_user_id": "00456",
                    "evaluator_name": "User Two",
                    "evaluator_club": "Club A",
                    "evaluator_team": "TeamA",
                    "relationship_type": "Supervisor",
                    "strength": "1",
                    "status": "ACTIVE",
                    "year": "2026",
                    "_source_team": "TeamA",
                    "_source_spreadsheet_id": "sid_a",
                    "_source_row_number": "3",
                },
            ])
            # Add a self-eval? No, self-eval triggers validation blocking error. Let's test rejected row via missing relationship_type on new pair (without incomplete_eval? No, incomplete_eval is WARNING only, not blocking!).
            df_conflict_and_rejected = pd.concat([
                df_valid_coll_with_conflict,
                pd.DataFrame([{
                    "employee_user_id": "00999",
                    "employee_name": "Sup One",
                    "employee_club": "Club A",
                    "employee_team": "TeamA",
                    "evaluator_user_id": "00123",
                    "evaluator_name": "User One",
                    "evaluator_club": "Club A",
                    "evaluator_team": "TeamA",
                    "relationship_type": "",
                    "strength": "1",
                    "status": "ACTIVE",
                    "year": "2026",
                    "_source_team": "TeamA",
                    "_source_spreadsheet_id": "sid_a",
                    "_source_row_number": "4",
                }]),
            ], ignore_index=True)

            with (
                patch("src.ui.tab_formalize.CHECKPOINTS_DIR", cp_dir),
                patch(
                    "src.ui.tab_formalize.load_spreadsheet_registry",
                    return_value={"TeamA": {"spreadsheet_id": "sid_a"}, "TeamB": {"spreadsheet_id": "sid_b"}},
                ),
                patch("src.ui.tab_formalize.get_authenticated_gspread_client", return_value=MagicMock()),
                patch(
                    "src.ui.tab_formalize.collect_teams_with_progress",
                    return_value=(
                        df_conflict_and_rejected,
                        [{"team_name": "TeamB", "spreadsheet_id": "sid_b", "error": "403 Forbidden"}],
                    ),
                ),
            ):
                at = AppTest.from_function(_run_formalize, default_timeout=10).run()
                at.button(key="tab2_collect_teams_btn").click().run()
                at.button(key="tab2_step1_next_btn").click().run()
                at.button(key="tab2_run_reconcile_btn").click().run()
                at.button(key="tab2_nav_step_4").click().run()

                self.assertTrue(at.button(key="tab2_generate_preview_btn").disabled)
                self.assertTrue(at.button(key="tab2_open_sync_dialog_btn").disabled)

                at.checkbox(key="tab2_ack_partial_collection").set_value(True).run()
                self.assertTrue(at.button(key="tab2_generate_preview_btn").disabled)
                at.checkbox(key="tab2_ack_conflicts").set_value(True).run()
                self.assertTrue(at.button(key="tab2_generate_preview_btn").disabled)
                at.checkbox(key="tab2_ack_rejected").set_value(True).run()
                self.assertFalse(at.button(key="tab2_generate_preview_btn").disabled)

    def test_step4_preview_invalidation_sync_dialog_partial_failure_and_report_retry(self):
        from src.config import FINAL_MASTER_EXPORT_COLUMNS

        with tempfile.TemporaryDirectory() as tmpdir:
            cp_dir = Path(tmpdir) / "checkpoints"
            cp_dir.mkdir()
            _sample_users_df().to_csv(cp_dir / "standardized_users.csv", index=False, encoding="utf-8-sig")
            _sample_baseline_df().to_csv(cp_dir / "master_relationships.csv", index=False, encoding="utf-8-sig")

            def _run_formalize():
                from src.ui.tab_formalize import render_formalize_tab
                render_formalize_tab("admin")

            fake_preview = {
                "df_export": pd.DataFrame([["", "00123"] + [""] * 12], columns=list(FINAL_MASTER_EXPORT_COLUMNS)),
                "destination_snapshot": {
                    "spreadsheet_title": "Master 360",
                    "worksheet_title": "list Name 360-Degree",
                    "worksheet_gid": 1255188154,
                    "row_count": 100,
                    "col_count": 26,
                    "headers_a_to_n": list(FINAL_MASTER_EXPORT_COLUMNS),
                    "headers_o_plus": ["Formula_O"],
                    "populated_body_rows": 1,
                    "body_rows_a_to_n": [],
                    "content_hash": "dest_hash_1",
                },
                "schema_match": True,
                "batch_info": {
                    "batch_hash": "batch_hash_1",
                    "run_context": {
                        "timestamp_slug": "2026-12-07_234000",
                        "execution_timestamp": "2026-12-07T23:40:00",
                        "run_id": "RUN_20261207_234000_ABC123",
                    },
                    "reused": False,
                },
            }

            partial_res = {
                "status": "PARTIAL_FAILURE",
                "run_id": "RUN_20261207_234000_ABC123",
                "batch_hash": "batch_hash_1",
                "backup_path": Path(tmpdir) / "backup.csv",
                "verification": {"passed": True, "headers_match": True, "o_to_z_intact": True, "values_match": True, "expected_rows": 1, "actual_rows": 1},
                "report_result": {"summary": {"sheets_reporting_status": "FAILED"}},
                "report_error": "Sheets audit timeout",
                "retry_context": {"run_id": "RUN_20261207_234000_ABC123", "verification": {"passed": True}},
            }
            retry_ok_res = {
                **partial_res,
                "status": "SUCCESS",
                "report_result": {"summary": {"sheets_reporting_status": "SUCCESS"}},
                "report_error": None,
                "retry_context": None,
            }

            with (
                patch("src.ui.tab_formalize.CHECKPOINTS_DIR", cp_dir),
                patch("src.ui.tab_formalize.load_spreadsheet_registry", return_value={"TeamA": {"spreadsheet_id": "sid_a"}}),
                patch("src.ui.tab_formalize.get_authenticated_gspread_client", return_value=MagicMock()),
                patch("src.ui.tab_formalize.get_dashboard_setting", return_value="report_sid"),
                patch("src.ui.tab_formalize.collect_teams_with_progress", return_value=(self._clean_collected_df(), [])),
                patch("src.ui.tab_formalize.prepare_master_export_preview", return_value=fake_preview),
                patch("src.ui.tab_formalize.execute_protected_master_sync", return_value=partial_res) as mock_sync,
                patch("src.ui.tab_formalize.retry_execution_reports", return_value=retry_ok_res) as mock_retry,
            ):
                at = AppTest.from_function(_run_formalize, default_timeout=10).run()
                at.button(key="tab2_collect_teams_btn").click().run()
                at.button(key="tab2_step1_next_btn").click().run()
                at.button(key="tab2_run_reconcile_btn").click().run()
                at.button(key="tab2_nav_step_4").click().run()

                # Generate preview -> enables sync dialog button
                at.button(key="tab2_generate_preview_btn").click().run()
                self.assertEqual(at.exception, [])
                self.assertIsNotNone(at.session_state["tab2_export_preview"])
                self.assertFalse(at.button(key="tab2_open_sync_dialog_btn").disabled)

                # Changing Step 2 options invalidates preview
                at.button(key="tab2_nav_step_2").click().run()
                at.checkbox(key="tab2_widget_include_unreturned").set_value(True).run()
                self.assertIsNone(at.session_state["tab2_export_preview"])
                at.button(key="tab2_run_reconcile_btn").click().run()
                at.button(key="tab2_nav_step_4").click().run()
                at.button(key="tab2_generate_preview_btn").click().run()

                # Open confirmation dialog, confirm checkbox, and execute sync -> PARTIAL_FAILURE
                at.button(key="tab2_open_sync_dialog_btn").click().run()
                self.assertTrue(at.button(key="tab2_confirm_sync_btn").disabled)
                at.checkbox(key="tab2_dialog_confirm_sync").set_value(True).run()
                self.assertFalse(at.button(key="tab2_confirm_sync_btn").disabled)
                at.button(key="tab2_confirm_sync_btn").click().run()

                mock_sync.assert_called_once()
                self.assertEqual(at.session_state["tab2_sync_result"]["status"], "PARTIAL_FAILURE")
                self.assertTrue(any("Master Google Sheet A:N Update Succeeded & Verified" in w.value for w in at.warning))

                # Report-only retry -> SUCCESS without calling execute_protected_master_sync again
                at.button(key="tab2_retry_reports_btn").click().run()
                mock_retry.assert_called_once()
                self.assertEqual(mock_sync.call_count, 1)
                self.assertEqual(at.session_state["tab2_sync_result"]["status"], "SUCCESS")
                self.assertTrue(any("Master Synchronization & Verification Succeeded" in s.value for s in at.success))

    def test_server_mode_auto_loads_checkpoints_from_google_sheet_and_allows_override(self):
        def _run_formalize():
            from src.ui.tab_formalize import render_formalize_tab

            render_formalize_tab("admin")

        with tempfile.TemporaryDirectory() as tmpdir:
            missing_cp_dir = Path(tmpdir) / "checkpoints"
            with (
                patch("src.ui.tab_formalize.CHECKPOINTS_DIR", missing_cp_dir),
                patch("src.ui.tab_formalize.CHECKPOINT_SPREADSHEET_ID", "sheet_default_123"),
                patch("src.ui.tab_formalize.CHECKPOINT_USERS_TAB", "user"),
                patch("src.ui.tab_formalize.CHECKPOINT_MASTER_TAB", "master_evaluations"),
                patch(
                    "src.ui.tab_formalize.get_dashboard_setting",
                    side_effect=lambda k, d="": d,
                ),
                patch("src.ui.tab_formalize.load_spreadsheet_registry", return_value={"TeamA": {"spreadsheet_id": "sid_a"}}),
                patch(
                    "src.ui.tab_formalize.load_checkpoints_from_sheets",
                    return_value=(_sample_users_df(), _sample_baseline_df()),
                ) as mock_sheet_cp,
            ):
                at = AppTest.from_function(_run_formalize, default_timeout=15).run()
                mock_sheet_cp.assert_called_once_with(
                    spreadsheet_id="sheet_default_123",
                    users_tab="user",
                    master_tab="master_evaluations",
                )
                self.assertEqual(at.exception, [])
                self.assertIn("Google Sheet (sheet_default_123", at.session_state["tab2_checkpoint_source"])
                self.assertFalse(at.button(key="tab2_collect_teams_btn").disabled)

                # Admin overrides Spreadsheet ID and reloads from Google Sheet
                at.text_input(key="tab2_cp_sheet_id").set_value("sheet_custom_999").run()
                at.button(key="tab2_load_sheet_cp_btn").click().run()
                self.assertEqual(mock_sheet_cp.call_count, 2)
                self.assertIn("sheet_custom_999", at.session_state["tab2_checkpoint_source"])

    def test_step1b_auto_loads_cached_collection_and_respects_recollect_toggle(self):
        def _run_formalize():
            from src.ui.tab_formalize import render_formalize_tab

            render_formalize_tab("admin")

        df_cached = _sample_baseline_df().copy()
        df_cached["_source_team"] = "TeamA"
        df_cached["_source_spreadsheet_id"] = "sid_a"
        df_cached["_source_row_number"] = "2"

        with tempfile.TemporaryDirectory() as tmpdir:
            cp_dir = Path(tmpdir) / "checkpoints"
            cp_dir.mkdir()
            _sample_users_df().to_csv(cp_dir / "standardized_users.csv", index=False, encoding="utf-8-sig")
            _sample_baseline_df().to_csv(cp_dir / "master_relationships.csv", index=False, encoding="utf-8-sig")

            with (
                patch("src.ui.tab_formalize.CHECKPOINTS_DIR", cp_dir),
                patch("src.ui.tab_formalize.COLLECTED_CACHE_SPREADSHEET_ID", "target_sid"),
                patch("src.ui.tab_formalize.COLLECTED_CACHE_WORKSHEET_NAME", "collected_team_updates"),
                patch("src.ui.tab_formalize.get_dashboard_setting", side_effect=lambda k, d="": d),
                patch("src.ui.tab_formalize.load_spreadsheet_registry", return_value={"TeamA": {"spreadsheet_id": "sid_a"}}),
                patch("src.ui.tab_formalize.load_collected_teams_from_sheet", return_value=df_cached) as mock_load_cache,
            ):
                at = AppTest.from_function(_run_formalize, default_timeout=15).run()
                mock_load_cache.assert_called_once()
                self.assertIsNotNone(at.session_state["tab2_df_collected"])
                self.assertEqual(at.session_state["tab2_last_collected_at"], "Google Sheet (collected_team_updates)")
                self.assertFalse(at.button(key="tab2_step1_next_btn").disabled)

            # When re-collect mode is enabled and auto-save is on, collecting saves to the cache sheet
            with (
                patch("src.ui.tab_formalize.CHECKPOINTS_DIR", cp_dir),
                patch("src.ui.tab_formalize.COLLECTED_CACHE_SPREADSHEET_ID", "target_sid"),
                patch("src.ui.tab_formalize.COLLECTED_CACHE_WORKSHEET_NAME", "collected_team_updates"),
                patch("src.ui.tab_formalize.get_dashboard_setting", side_effect=lambda k, d="": d),
                patch("src.ui.tab_formalize.load_spreadsheet_registry", return_value={"TeamA": {"spreadsheet_id": "sid_a"}}),
                patch("src.ui.tab_formalize.load_collected_teams_from_sheet", return_value=None) as mock_load_none,
                patch("src.ui.tab_formalize.get_authenticated_gspread_client", return_value=MagicMock()),
                patch("src.ui.tab_formalize.collect_teams_with_progress", return_value=(df_cached, [])),
                patch("src.ui.tab_formalize.save_collected_teams_to_sheet", return_value={"status": "saved", "rows_written": len(df_cached)}) as mock_save,
            ):
                at2 = AppTest.from_function(_run_formalize, default_timeout=15).run()
                at2.checkbox(key="tab2_coll_recollect_mode").set_value(True).run()
                at2.button(key="tab2_collect_teams_btn").click().run()
                mock_load_none.assert_called_once()
                mock_save.assert_called_once()

    def test_step3_hybrid_resolution_quick_actions_and_revalidation(self):
        def _run_formalize():
            from src.ui.tab_formalize import render_formalize_tab

            render_formalize_tab("admin")

        df_coll = pd.DataFrame([
            {
                "employee_user_id": "00123", "employee_name": "User One", "employee_club": "Club A", "employee_team": "TeamA",
                "evaluator_user_id": "00999", "evaluator_name": "Sup One", "evaluator_club": "Club A", "evaluator_team": "TeamA",
                "relationship_type": "Supervisor", "strength": "1", "status": "ACTIVE", "year": "2026",
                "_source_team": "TeamA", "_source_spreadsheet_id": "sid_a", "_source_row_number": "2",
            },
            {
                "employee_user_id": "00123", "employee_name": "User One", "employee_club": "Club A", "employee_team": "TeamA",
                "evaluator_user_id": "00999", "evaluator_name": "Sup One", "evaluator_club": "Club A", "evaluator_team": "TeamA",
                "relationship_type": "Supervisor", "strength": "1", "status": "ACTIVE", "year": "2026",
                "_source_team": "TeamA", "_source_spreadsheet_id": "sid_a", "_source_row_number": "3",
            },
            {
                "employee_user_id": "00456", "employee_name": "User Two", "employee_club": "Club A", "employee_team": "TeamA",
                "evaluator_user_id": "", "evaluator_name": "", "evaluator_club": "", "evaluator_team": "",
                "relationship_type": "Peer", "strength": "1", "status": "ACTIVE", "year": "2026",
                "_source_team": "TeamA", "_source_spreadsheet_id": "sid_a", "_source_row_number": "4",
            },
        ])

        with tempfile.TemporaryDirectory() as tmpdir:
            cp_dir = Path(tmpdir) / "checkpoints"
            cp_dir.mkdir()
            _sample_users_df().to_csv(cp_dir / "standardized_users.csv", index=False, encoding="utf-8-sig")
            _sample_baseline_df().to_csv(cp_dir / "master_relationships.csv", index=False, encoding="utf-8-sig")

            with (
                patch("src.ui.tab_formalize.CHECKPOINTS_DIR", cp_dir),
                patch("src.ui.tab_formalize.COLLECTED_CACHE_SPREADSHEET_ID", ""),
                patch("src.ui.tab_formalize.TARGET_SPREADSHEET_ID", ""),
                patch("src.ui.tab_formalize.get_dashboard_setting", return_value=""),
                patch("src.ui.tab_formalize.load_spreadsheet_registry", return_value={"TeamA": {"spreadsheet_id": "sid_a"}}),
                patch("src.ui.tab_formalize.get_authenticated_gspread_client", return_value=MagicMock()),
                patch("src.ui.tab_formalize.collect_teams_with_progress", return_value=(df_coll, [])),
            ):
                at = AppTest.from_function(_run_formalize, default_timeout=15).run()
                at.button(key="tab2_collect_teams_btn").click().run()
                at.button(key="tab2_step1_next_btn").click().run()
                at.button(key="tab2_run_reconcile_btn").click().run()
                at.button(key="tab2_step2_next_btn").click().run()

                # 1. Deduplicate button disabled until confirmed
                self.assertTrue(at.button(key="tab2_dedup_apply_btn").disabled)
                at.checkbox(key="tab2_dedup_confirm").set_value(True).run()
                self.assertFalse(at.button(key="tab2_dedup_apply_btn").disabled)
                at.button(key="tab2_dedup_apply_btn").click().run()

                self.assertEqual(len(at.session_state["tab2_df_collected"]), 2)
                self.assertEqual(len(at.session_state["tab2_staging_audit_log"]), 1)

                # 2. Bulk delete missing_evaluator_id -> 0 blocking errors left
                self.assertTrue(at.button(key="tab2_cat_del_apply_btn").disabled)
                at.checkbox(key="tab2_cat_del_confirm").set_value(True).run()
                at.button(key="tab2_cat_del_apply_btn").click().run()

                self.assertEqual(len(at.session_state["tab2_df_collected"]), 1)
                self.assertEqual(len(at.session_state["tab2_staging_audit_log"]), 2)
                self.assertTrue(any("Blocking errors remaining: 0" in s.value for s in at.success))
