"""AppTest integration tests for 5-section sidebar navigation, Home roadmap, and Viewer read-only access."""

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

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

    def test_viewer_sees_all_five_sections_readonly_and_home_node_navigation(self):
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

                # All 5 sidebar navigation buttons are visible to Viewer
                for btn_key in (
                    "nav_btn_home",
                    "nav_btn_overview",
                    "nav_btn_collect_updates",
                    "nav_btn_data_processing",
                    "nav_btn_export",
                ):
                    self.assertTrue(any(b.key == btn_key for b in at.sidebar.button), msg=f"Missing {btn_key}")

                # Clicking a Home roadmap node navigates directly to that section
                at.button(key="home_node_collect_updates_btn").click().run()
                self.assertEqual(at.exception, [])
                self.assertEqual(at.session_state["nav_active_section"], "Collect Updates")
                # Viewer sees read-only notice and NO Admin action buttons
                self.assertTrue(any("Read-Only Mode" in info.value for info in at.info))
                self.assertEqual([b for b in at.button if b.key == "tab2_collect_teams_btn"], [])

                # Navigate to Export via sidebar -> still read-only for Viewer
                at.sidebar.button(key="nav_btn_export").click().run()
                self.assertEqual(at.exception, [])
                self.assertEqual(at.session_state["nav_active_section"], "Export")
                self.assertTrue(any("Read-Only Mode" in info.value for info in at.info))
                self.assertEqual([b for b in at.button if b.key == "tab2_open_sync_dialog_btn"], [])

    def test_admin_roadmap_node_navigation_aligns_legacy_wizard_steps(self):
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

                # Click Home node -> Data Processing (aligns step 2)
                at.button(key="home_node_data_processing_btn").click().run()
                self.assertEqual(at.exception, [])
                self.assertEqual(at.session_state["nav_active_section"], "Data Processing")
                self.assertEqual(at.session_state["tab2_step"], 2)

                # Click Sidebar -> Overview
                at.sidebar.button(key="nav_btn_overview").click().run()
                self.assertEqual(at.exception, [])
                self.assertEqual(at.session_state["nav_active_section"], "Overview")


if __name__ == "__main__":
    unittest.main()
