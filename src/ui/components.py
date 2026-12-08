"""Shared UI components, layout helpers, and authorization guards."""

from typing import Mapping

import pandas as pd
import streamlit as st

from src.monitoring_dashboard import verify_access_password
from src.ui.theme import format_status_badge, inject_global_styles, stage_status_icon


def is_admin_role(role: str | None) -> bool:
    """Return True only when the active session role is 'admin'."""
    return role == "admin"


def render_readonly_notice(section_name: str) -> None:
    """Display a consistent read-only banner for Viewer sessions."""
    st.info(
        f"Read-Only Mode (Viewer): You can inspect **{section_name}**, "
        "but administrative actions (collecting, editing, updating, syncing, or exporting) are disabled."
    )


def require_admin(role: str | None, operation: str = "this operation") -> None:
    """Enforce operation-level Admin authorization before sensitive UI or API actions."""
    if role != "admin":
        raise PermissionError(f"Admin authorization required for {operation}.")


def render_auth_gate(viewer_pw: str, admin_pw: str) -> str:
    """Fail-closed authentication gate returning 'viewer' or 'admin'."""
    inject_global_styles()
    if not viewer_pw and not admin_pw:
        st.title("KFP 360° Collection Monitoring")
        st.error(
            "Dashboard is locked because STREAMLIT_VIEWER_PASSWORD / "
            "STREAMLIT_ADMIN_PASSWORD are empty in .env. Please configure .env on the host PC."
        )
        st.stop()

    role = st.session_state.get("auth_role")
    if role in ("viewer", "admin"):
        return role

    _, center_col, _ = st.columns([1, 1.4, 1])
    with center_col:
        with st.container(border=True):
            st.subheader("KFP 360° Evaluation Management")
            st.caption(
                "Sign in with your **Viewer** password for read-only progress monitoring or "
                "your **Admin** password for collection, data cleaning, and export."
            )
            with st.form("login_form"):
                entered = st.text_input("Access Password", type="password", key="login_password")
                submitted = st.form_submit_button("Sign In", type="primary", width="stretch")
                if submitted:
                    matched_role = verify_access_password(entered, viewer_pw, admin_pw)
                    if matched_role:
                        st.session_state["auth_role"] = matched_role
                        st.rerun()
                    else:
                        st.error("Invalid password. Please verify your Viewer or Admin credentials.")
    st.stop()


def render_pipeline_stepper(
    stages: Mapping[str, Mapping[str, str]],
    active_section: str,
) -> None:
    """Render a compact 4-stage pipeline progress bar across workflow sections."""
    ordered = [
        ("1", "Overview"),
        ("2", "Collect Updates"),
        ("3", "Data Processing"),
        ("4", "Export"),
    ]
    items_html: list[str] = []
    for num, sec in ordered:
        st_raw = str((stages.get(sec) or {}).get("status", "Pending")).strip()
        st_low = st_raw.lower().replace("_", "-")
        badge_cls = (
            "kfp-badge-completed"
            if st_low == "completed"
            else (
                "kfp-badge-in-progress"
                if st_low == "in-progress" or st_low == "in progress"
                else ("kfp-badge-failed" if st_low == "failed" else "kfp-badge-pending")
            )
        )
        state_cls = (
            "is-active"
            if sec == active_section
            else ("is-failed" if st_low == "failed" else ("is-done" if st_low == "completed" else ""))
        )
        icon = stage_status_icon(st_raw)
        items_html.append(
            f"<div class='kfp-step-item {state_cls}'>"
            f"<span class='kfp-step-title'>{num}. {sec}</span>"
            f"<span class='kfp-step-badge {badge_cls}'>{icon} {st_raw}</span>"
            f"</div>"
        )
    st.markdown(f"<div class='kfp-stepper'>{''.join(items_html)}</div>", unsafe_allow_html=True)


def render_section_header(
    title: str,
    subtitle: str = "",
    badge_status: str | None = None,
) -> None:
    """Render a consistent section header with optional subtitle and right-aligned status badge."""
    if badge_status:
        col_title, col_badge = st.columns([0.84, 0.16], vertical_alignment="center")
        with col_title:
            st.subheader(title)
            if subtitle:
                st.caption(subtitle)
        with col_badge:
            st.markdown(
                f"<div style='text-align:right;'></div>",
                unsafe_allow_html=True,
            )
            st.markdown(format_status_badge(badge_status))
    else:
        st.subheader(title)
        if subtitle:
            st.caption(subtitle)


def render_kpi_strip(items: list[dict]) -> None:
    """Render bordered metric cards evenly across a single horizontal row with uniform height."""
    if not items:
        return
    inject_global_styles()
    cols = st.columns(len(items))
    for col, item in zip(cols, items):
        kwargs = {
            "label": item["label"],
            "value": item["value"],
            "border": True,
        }
        if item.get("delta") is not None:
            kwargs["delta"] = item["delta"]
        if item.get("delta_color") is not None:
            kwargs["delta_color"] = item["delta_color"]
        if item.get("help") is not None:
            kwargs["help"] = item["help"]
        col.metric(**kwargs)


def render_csv_download(
    label: str,
    df: pd.DataFrame,
    file_name: str,
    key: str,
) -> None:
    """Render a consistent UTF-8-SIG CSV download button."""
    st.download_button(
        label,
        data=df.to_csv(index=False).encode("utf-8-sig"),
        file_name=file_name,
        mime="text/csv",
        key=key,
    )
