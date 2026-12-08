"""End-to-end AppTest covering Home -> Overview -> Collect Updates -> Data Processing -> Export."""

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


class TestEndToEndWorkflowUi(unittest.TestCase):
    def test_admin_can_navigate_all_five_sections_without_exceptions(self):
        st.cache_data.clear()
        with tempfile.TemporaryDirectory() as tmpdir:
            rdir = Path(tmpdir)
            with (
                patch("src.config.MONITORING_REPORTS_DIR", rdir),
                patch("src.monitoring_dashboard.MONITORING_REPORTS_DIR", rdir),
                patch("src.monitoring_dashboard.read_dashboard_passwords", return_value=("view-pass", "admin-pass")),
                patch("src.monitoring_dashboard.get_dashboard_setting", return_value=""),
            ):
                app_path = str(PROJECT_ROOT / "app.py")
                at = AppTest.from_file(app_path, default_timeout=10).run()
                at.text_input(key="login_password").set_value("admin-pass")
                at.button[0].click().run()
                self.assertEqual(at.exception, [])
                self.assertEqual(at.session_state["nav_active_section"], "Home")

                for btn_key, expected_section in [
                    ("nav_btn_overview", "Overview"),
                    ("nav_btn_collect_updates", "Collect Updates"),
                    ("nav_btn_data_processing", "Data Processing"),
                    ("nav_btn_export", "Export"),
                    ("nav_btn_home", "Home"),
                ]:
                    at.sidebar.button(key=btn_key).click().run()
                    self.assertEqual(at.exception, [])
                    self.assertEqual(at.session_state["nav_active_section"], expected_section)


if __name__ == "__main__":
    unittest.main()
