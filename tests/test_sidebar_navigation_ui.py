"""AppTest integration tests for 5-section sidebar navigation, Home roadmap, and Viewer read-only access."""

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd
import streamlit as st
from streamlit.testing.v1 import AppTest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


class TestSidebarNavigationAndHomeUi(unittest.TestCase):
    def _login(self, password: str, reports_dir: Path) -> AppTest:
        app_path = str(PROJECT_ROOT / "app.py")
        at = AppTest.from_file(app_path, default_timeout=10).run()
        at.text_input(key="login_password").set_value(password)
        at.button[0].click().run()
        return at

    def test_viewer_sees_two_sections_readonly_and_home_node_navigation(self):
        st.cache_data.clear()
        with tempfile.TemporaryDirectory() as tmpdir:
            rdir = Path(tmpdir)
            with (
                patch("src.config.MONITORING_REPORTS_DIR", rdir),
                patch("src.monitoring_dashboard.MONITORING_REPORTS_DIR", rdir),
                patch("src.monitoring_dashboard.read_dashboard_passwords", return_value=("view-pass", "admin-pass")),
                patch("src.monitoring_dashboard.get_dashboard_setting", return_value=""),
            ):
                at = self._login("view-pass", rdir)
                self.assertEqual(at.exception, [])
                self.assertEqual(at.session_state["nav_active_section"], "Home")

                # Only 3 sidebar navigation buttons are visible to Viewer
                nav_keys = [b.key for b in at.sidebar.button if b.key and b.key.startswith("nav_btn_")]
                self.assertEqual(nav_keys, ["nav_btn_home", "nav_btn_overview", "nav_btn_account_employees"])

                # Clicking Home Overview card navigates directly to Overview
                at.button(key="home_node_overview_btn").click().run()
                self.assertEqual(at.exception, [])
                self.assertEqual(at.session_state["nav_active_section"], "Overview")
                # Viewer sees read-only notice and NO Admin Collect/Export button
                self.assertTrue(any("Read-Only Mode" in info.value for info in at.info))
                self.assertEqual([b for b in at.button if b.key == "overview_ce_collect_btn"], [])

    def test_admin_roadmap_node_navigation_to_overview_and_home(self):
        st.cache_data.clear()
        with tempfile.TemporaryDirectory() as tmpdir:
            rdir = Path(tmpdir)
            with (
                patch("src.config.MONITORING_REPORTS_DIR", rdir),
                patch("src.monitoring_dashboard.MONITORING_REPORTS_DIR", rdir),
                patch("src.monitoring_dashboard.read_dashboard_passwords", return_value=("view-pass", "admin-pass")),
                patch("src.monitoring_dashboard.get_dashboard_setting", return_value=""),
            ):
                at = self._login("admin-pass", rdir)
                self.assertEqual(at.exception, [])
                self.assertEqual(at.session_state["nav_active_section"], "Home")

                # Click Home node -> Overview
                at.button(key="home_node_overview_btn").click().run()
                self.assertEqual(at.exception, [])
                self.assertEqual(at.session_state["nav_active_section"], "Overview")
                self.assertTrue(any(b.key == "overview_ce_collect_btn" for b in at.button))

                # Click Sidebar -> Home
                at.sidebar.button(key="nav_btn_home").click().run()
                self.assertEqual(at.exception, [])
                self.assertEqual(at.session_state["nav_active_section"], "Home")

    def test_home_page_hides_peer_chart_when_empty_and_renders_when_peer_data_loaded(self):
        st.cache_data.clear()
        with tempfile.TemporaryDirectory() as tmpdir:
            rdir = Path(tmpdir)
            with (
                patch("src.config.MONITORING_REPORTS_DIR", rdir),
                patch("src.monitoring_dashboard.MONITORING_REPORTS_DIR", rdir),
                patch("src.monitoring_dashboard.read_dashboard_passwords", return_value=("view-pass", "admin-pass")),
                patch("src.monitoring_dashboard.get_dashboard_setting", return_value=""),
            ):
                at = self._login("admin-pass", rdir)
                self.assertEqual(at.exception, [])
                # Empty dataset: Most Selected Peer Evaluators section is hidden cleanly
                self.assertFalse(any("Most Selected Peer Evaluators" in s.value for s in at.subheader))

                # Stage valid Peer relationships + working users -> chart & KPIs render on Home
                at.session_state["tab2_df_users"] = pd.DataFrame([
                    {"user_id": "G4A-101", "user_eng_name": "Alice Peer", "team": "IT", "club": "Tech", "status": "working"},
                    {"user_id": "G4A-102", "user_eng_name": "Bob Peer", "team": "Finance", "club": "Corp", "status": "working"},
                    {"user_id": "G4A-201", "user_eng_name": "Emp One", "team": "IT", "club": "Tech", "status": "working"},
                    {"user_id": "G4A-202", "user_eng_name": "Emp Two", "team": "Finance", "club": "Corp", "status": "working"},
                ])
                at.session_state["tab2_df_collected"] = pd.DataFrame([
                    {"employee_user_id": "G4A-201", "evaluator_user_id": "G4A-101", "evaluator_name": "Alice Peer", "relationship_type": "Peer", "status": "ACTIVE", "year": "2026"},
                    {"employee_user_id": "G4A-202", "evaluator_user_id": "G4A-101", "evaluator_name": "Alice Peer", "relationship_type": "Peer", "status": "ACTIVE", "year": "2026"},
                    {"employee_user_id": "G4A-201", "evaluator_user_id": "G4A-102", "evaluator_name": "Bob Peer", "relationship_type": "Peer", "status": "ACTIVE", "year": "2026"},
                ])
                at.run()
                self.assertEqual(at.exception, [])
                self.assertTrue(any("Most Selected Peer Evaluators" in s.value for s in at.subheader))
                self.assertTrue(any(m.label == "Most Selected Peer" and m.value == "Alice Peer" for m in at.metric))

                # Filter by Finance team -> top peer updates to Bob Peer without error
                at.selectbox(key="home_peer_team_filter").set_value("Finance").run()
                self.assertEqual(at.exception, [])
                self.assertTrue(any(m.label == "Most Selected Peer" and m.value == "Bob Peer" for m in at.metric))

                # Reset to All Teams and search by name ("Bob") -> preserves Bob's true Rank #2 of 2
                at.selectbox(key="home_peer_team_filter").set_value("All Teams").run()
                at.text_input(key="home_peer_name_search").set_value("Bob").run()
                self.assertEqual(at.exception, [])
                self.assertTrue(
                    any(m.label == "Matched Peer Rank" and m.value == "Bob Peer" and "Rank #2 of 2" in (m.delta or "") for m in at.metric)
                )

                # Filter by User Name multiselect (G4A-102 -> Bob Peer)
                at.text_input(key="home_peer_name_search").set_value("").run()
                at.multiselect(key="home_peer_user_filter").select("G4A-102").run()
                self.assertEqual(at.exception, [])
                self.assertTrue(
                    any(m.label == "Matched Peer Rank" and m.value == "Bob Peer" and "Rank #2 of 2" in (m.delta or "") for m in at.metric)
                )

                # Clear multiselect and filter directly inside the full ranking table by user name
                at.multiselect(key="home_peer_user_filter").set_value([]).run()
                at.text_input(key="home_peer_table_name_filter").set_value("Alice").run()
                self.assertEqual(at.exception, [])
                self.assertEqual(len(at.dataframe[0].value), 1)
                self.assertEqual(at.dataframe[0].value.iloc[0]["Peer Name"], "Alice Peer")
                at.text_input(key="home_peer_table_name_filter").set_value("").run()

                # Switch visualization view to "By Team" -> renders Most Selected Team KPI & chart
                at.radio(key="home_peer_view_mode").set_value("By Team").run()
                self.assertEqual(at.exception, [])
                self.assertTrue(any(m.label == "Most Selected Team" and m.value == "IT" for m in at.metric))


if __name__ == "__main__":
    unittest.main()
