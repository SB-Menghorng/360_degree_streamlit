"""Tab 1: Configure New Evaluation Process (Admin-only shell; full wizard in Phase 4)."""

import streamlit as st

from src.ui.components import render_section_header, require_admin


def render_configure_tab(role: str | None) -> None:
    """Render Admin-only cycle configuration and team distribution workspace."""
    require_admin(role, "Configure New Evaluation Process")
    st.session_state.setdefault("tab1_step", 1)

    render_section_header(
        "Configure New Evaluation Process",
        subtitle="Admin lifecycle workflow for cycle setup, roster cleaning, assignment review, and guarded team distribution.",
        badge_status="NEEDS REVIEW",
    )

    with st.container(border=True):
        st.info(
            "Phase 1 shell is active. The interactive 4-step wizard "
            "(1. Cycle & Sources → 2. Roster & Rules → 3. Review Teams → 4. Dry-Run & Distribute) "
            "will be enabled in Phase 4, reusing src/data_cleaning.py, src/relationships.py, and src/team_distribution.py."
        )
        st.caption(f"Draft wizard state initialized: step {st.session_state['tab1_step']}")
