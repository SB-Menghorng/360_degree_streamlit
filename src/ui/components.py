"""Shared UI components, layout helpers, and authorization guards."""

import pandas as pd
import streamlit as st

from src.monitoring_dashboard import verify_access_password
from src.ui.theme import format_status_badge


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

    st.title("KFP 360° Collection Monitoring")
    st.caption("Sign in with your Viewer or Admin password to view evaluation progress.")
    with st.form("login_form"):
        entered = st.text_input("Access Password", type="password", key="login_password")
        submitted = st.form_submit_button("Sign In")
        if submitted:
            matched_role = verify_access_password(entered, viewer_pw, admin_pw)
            if matched_role:
                st.session_state["auth_role"] = matched_role
                st.rerun()
            else:
                st.error("Invalid password.")
    st.stop()


def render_section_header(
    title: str,
    subtitle: str = "",
    badge_status: str | None = None,
) -> None:
    """Render a consistent section header with optional subtitle and status badge."""
    if badge_status:
        col_title, col_badge = st.columns([0.82, 0.18])
        with col_title:
            st.subheader(title)
            if subtitle:
                st.caption(subtitle)
        with col_badge:
            st.markdown(format_status_badge(badge_status))
    else:
        st.subheader(title)
        if subtitle:
            st.caption(subtitle)


def render_kpi_strip(items: list[dict]) -> None:
    """Render bordered metric cards evenly across a single horizontal row."""
    if not items:
        return
    cols = st.columns(len(items))
    for col, item in zip(cols, items):
        kwargs = {
            "label": item["label"],
            "value": item["value"],
            "border": True,
        }
        if item.get("delta") is not None:
            kwargs["delta"] = item["delta"]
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
