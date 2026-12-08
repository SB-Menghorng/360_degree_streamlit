"""Home page: interactive visual workflow roadmap and stage status overview."""

import pandas as pd
import streamlit as st

from src.ui.components import is_admin_role, render_kpi_strip, render_section_header
from src.ui.theme import format_status_badge
from src.workflow_state import compute_workflow_stage_statuses, navigate_to_section

_ROADMAP_NODES: list[dict[str, str]] = [
    {
        "section": "Overview",
        "step": "Stage 1",
        "title": "Overview",
        "subtitle": "Team Progress & Sync Status",
    },
    {
        "section": "Collect Updates",
        "step": "Stage 2",
        "title": "Collect Updates",
        "subtitle": "Checkpoints & Team Sheets",
    },
    {
        "section": "Data Processing",
        "step": "Stage 3",
        "title": "Data Processing",
        "subtitle": "Validate, Accounting Check & Fix",
    },
    {
        "section": "Export",
        "step": "Stage 4",
        "title": "Export",
        "subtitle": "Configure Target & Publish",
    },
]


def render_home_page(snapshot: dict | None, role: str | None) -> None:
    """Render the interactive Home workflow roadmap."""
    summary = compute_workflow_stage_statuses(snapshot)
    stages = summary["stages"]
    current_stage = summary["current_stage"]
    next_action = summary["next_action"]
    overall_status = stages["Home"]["status"]

    render_section_header(
        "Workflow Home",
        subtitle="End-to-end 360° evaluation pipeline roadmap with live stage statuses and Single Source of Truth tracking.",
        badge_status=overall_status,
    )

    if not is_admin_role(role):
        st.info(
            "Read-Only Mode (Viewer): You can inspect all five sections and workflow progress. "
            "Administrative actions require Admin sign-in."
        )

    render_kpi_strip([
        {"label": "Current Stage", "value": current_stage},
        {"label": "Overview", "value": stages["Overview"]["status"]},
        {"label": "Collect Updates", "value": stages["Collect Updates"]["status"]},
        {"label": "Data Processing", "value": stages["Data Processing"]["status"]},
        {"label": "Export", "value": stages["Export"]["status"]},
    ])

    with st.container(border=True):
        act_col1, act_col2 = st.columns([3, 1], vertical_alignment="center")
        act_col1.markdown(
            f"**Current Processing Stage:** `{current_stage}`  \n"
            f"**Next Available Action:** {next_action['description']}"
        )
        if act_col2.button(
            f"{next_action['label']} →",
            key="home_next_action_btn",
            type="primary",
            width="stretch",
        ):
            navigate_to_section(next_action["section"])
            st.rerun()

    st.markdown("### Interactive Processing Roadmap")
    st.caption("Click any stage node below to jump directly to that section.")

    # Render 4 connected workflow nodes with directional arrow columns
    cols = st.columns([4, 1, 4, 1, 4, 1, 4], vertical_alignment="center")
    for idx, node in enumerate(_ROADMAP_NODES):
        node_col = cols[idx * 2]
        section_name = node["section"]
        stage_info = stages[section_name]
        is_current = section_name == current_stage

        with node_col:
            with st.container(border=True):
                active_tag = " *(Active)*" if is_current else ""
                st.markdown(f"**{node['step']}: {node['title']}**{active_tag}")
                st.caption(node["subtitle"])
                st.markdown(format_status_badge(stage_info["status"]))
                st.caption(stage_info["detail"])
                btn_key = f"home_node_{section_name.lower().replace(' ', '_')}_btn"
                if st.button(
                    f"Open {node['title']}",
                    key=btn_key,
                    type="primary" if is_current else "secondary",
                    width="stretch",
                ):
                    navigate_to_section(section_name)
                    st.rerun()

        if idx < len(_ROADMAP_NODES) - 1:
            arrow_col = cols[idx * 2 + 1]
            arrow_col.markdown(
                "<div style='text-align:center; font-size:1.5rem; font-weight:700;'>→</div>",
                unsafe_allow_html=True,
            )

    audit_meta = st.session_state.get("workflow_audit_meta") or {}
    with st.expander("Data Versioning & Audit Metadata", expanded=False):
        if audit_meta:
            df_audit = pd.DataFrame(list(audit_meta.values()))
            st.dataframe(df_audit, width="stretch", hide_index=True)
        else:
            st.caption("No stage audit events recorded in this session yet.")
