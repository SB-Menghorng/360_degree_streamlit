"""Home page: interactive visual workflow roadmap, stage status overview, and peer-selection insights."""

import sys
from typing import Any, Mapping

import altair as alt
import pandas as pd
import streamlit as st

from src.config import CHECKPOINTS_DIR, DEFAULT_EVALUATION_ROUND, DEFAULT_EVALUATION_YEAR
from src.formalize_dashboard import (
    compute_most_selected_peers,
    compute_peer_selections_by_team,
    load_checkpoints_from_local,
)
from src.ui.components import (
    is_admin_role,
    render_csv_download,
    render_kpi_strip,
    render_section_header,
)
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


@st.cache_data(ttl=300)
def _cached_local_checkpoint_fallback() -> tuple[pd.DataFrame | None, pd.DataFrame | None]:
    """Read local standardized_users and master_relationships checkpoints if present on disk."""
    users_csv = CHECKPOINTS_DIR / "standardized_users.csv"
    master_csv = CHECKPOINTS_DIR / "master_relationships.csv"
    if not (users_csv.exists() and master_csv.exists()):
        return None, None
    try:
        return load_checkpoints_from_local(CHECKPOINTS_DIR)
    except Exception:
        return None, None


def _resolve_home_peer_datasets(
    workflow_summary: Mapping[str, Any],
) -> tuple[pd.DataFrame | None, pd.DataFrame | None, str]:
    """Select the highest-fidelity available evaluation and user datasets without duplicating storage."""
    df_users = st.session_state.get("tab2_df_users")
    val_rec = st.session_state.get("tab2_validation_reconcile") or st.session_state.get("tab2_val_rec")
    if bool(workflow_summary.get("reconcile_fresh")) and isinstance(val_rec, dict):
        df_upd = (val_rec.get("reconciliation") or {}).get("df_updated_master")
        if isinstance(df_upd, pd.DataFrame) and not df_upd.empty:
            return df_upd, df_users, "Validated Master Dataset"

    df_coll = st.session_state.get("tab2_df_collected")
    if isinstance(df_coll, pd.DataFrame) and not df_coll.empty:
        return df_coll, df_users, "Staged Team Collection"

    df_master = (
        st.session_state.get("tab2_df_master_baseline")
        if st.session_state.get("tab2_df_master_baseline") is not None
        else st.session_state.get("tab2_df_master")
    )
    if isinstance(df_master, pd.DataFrame) and not df_master.empty:
        return df_master, df_users, "Baseline Master Checkpoint"

    if "unittest" not in sys.modules:
        local_users, local_master = _cached_local_checkpoint_fallback()
        if isinstance(local_master, pd.DataFrame) and not local_master.empty:
            return (
                local_master,
                df_users if (isinstance(df_users, pd.DataFrame) and not df_users.empty) else local_users,
                "Local Baseline Checkpoint",
            )

    return None, df_users, ""


def _build_most_selected_peers_chart(df_ranked: pd.DataFrame) -> alt.LayerChart:
    """Build a horizontal Altair bar chart highlighting top-selected peer evaluators in exact rank order."""
    df_plot = df_ranked.copy()
    max_val = int(df_plot["selection_count"].max()) if not df_plot.empty else 10
    x_domain_max = max(int(max_val * 1.22), max_val + 3)
    ordered_labels = df_plot["rank_label"].tolist()
    df_plot["value_label"] = df_plot.apply(
        lambda r: f"{int(r['selection_count']):,} ({float(r.get('share_pct', 0.0)):.1f}%)",
        axis=1,
    )
    bar_height = 28 if len(df_plot) <= 4 else 22
    show_legend = df_plot["highlight_tier"].nunique() > 1 if "highlight_tier" in df_plot.columns else False

    bars = (
        alt.Chart(df_plot)
        .mark_bar(cornerRadiusTopRight=6, cornerRadiusBottomRight=6, height=bar_height)
        .encode(
            y=alt.Y(
                "rank_label:N",
                sort=ordered_labels,
                title=None,
                axis=alt.Axis(
                    labelLimit=320,
                    labelFontSize=12,
                    labelFontWeight=600,
                    labelColor="#0F172A",
                    ticks=False,
                    domain=False,
                    labelPadding=10,
                ),
            ),
            x=alt.X(
                "selection_count:Q",
                title="Unique Peer Selections",
                scale=alt.Scale(domain=[0, x_domain_max]),
                axis=alt.Axis(
                    grid=True,
                    gridColor="#F1F5F9",
                    tickMinStep=1,
                    labelColor="#475569",
                    titleColor="#475569",
                    titleFontSize=12,
                    titleFontWeight=600,
                ),
            ),
            color=alt.Color(
                "highlight_tier:N",
                title="Selection Tier",
                scale=alt.Scale(
                    domain=["Top 3", "Top 4–10", "Rank 11+"],
                    range=["#1D4ED8", "#3B82F6", "#93C5FD"],
                ),
                legend=alt.Legend(orient="top", titleFontSize=11, labelFontSize=11) if show_legend else None,
            ),
            tooltip=[
                alt.Tooltip("rank:Q", title="Rank"),
                alt.Tooltip("evaluator_name:N", title="Peer Evaluator"),
                alt.Tooltip("evaluator_user_id:N", title="Employee ID"),
                alt.Tooltip("team:N", title="Team"),
                alt.Tooltip("club:N", title="Club"),
                alt.Tooltip("selection_count:Q", title="Times Selected as Peer", format=",d"),
                alt.Tooltip("share_pct:Q", title="Share of Peer Selections (%)", format=".2f"),
            ],
        )
    )

    value_labels = (
        alt.Chart(df_plot)
        .mark_text(
            align="left",
            baseline="middle",
            dx=6,
            fontSize=12,
            fontWeight=700,
            color="#0F172A",
        )
        .encode(
            y=alt.Y("rank_label:N", sort=ordered_labels),
            x=alt.X("selection_count:Q"),
            text=alt.Text("value_label:N"),
        )
    )

    layers: list[alt.Chart] = [bars, value_labels]
    if len(df_plot) >= 2:
        avg_val = float(df_plot["selection_count"].mean())
        df_avg = pd.DataFrame([{"avg_val": avg_val, "avg_label": f"Avg: {avg_val:.1f}"}])
        avg_rule = (
            alt.Chart(df_avg)
            .mark_rule(strokeDash=[4, 4], color="#64748B", strokeWidth=1.5)
            .encode(x=alt.X("avg_val:Q"), tooltip=[alt.Tooltip("avg_label:N", title="Displayed Avg")])
        )
        layers.insert(0, avg_rule)

    row_step = 42 if len(df_plot) <= 4 else 34
    chart_height = max(84, len(df_plot) * row_step + 44)
    return alt.layer(*layers).properties(height=chart_height).configure_view(strokeWidth=0)


def _build_team_peer_selections_chart(df_teams: pd.DataFrame) -> alt.LayerChart:
    """Build a horizontal Altair bar chart comparing total peer selections across teams."""
    df_plot = df_teams.copy()
    max_val = int(df_plot["total_selections"].max()) if not df_plot.empty else 10
    x_domain_max = max(int(max_val * 1.22), max_val + 3)
    ordered_labels = df_plot["rank_label"].tolist()
    df_plot["value_label"] = df_plot.apply(
        lambda r: f"{int(r['total_selections']):,} ({float(r.get('share_pct', 0.0)):.1f}%)",
        axis=1,
    )
    bar_height = 28 if len(df_plot) <= 4 else 22
    show_legend = df_plot["highlight_tier"].nunique() > 1 if "highlight_tier" in df_plot.columns else False

    bars = (
        alt.Chart(df_plot)
        .mark_bar(cornerRadiusTopRight=6, cornerRadiusBottomRight=6, height=bar_height)
        .encode(
            y=alt.Y(
                "rank_label:N",
                sort=ordered_labels,
                title=None,
                axis=alt.Axis(
                    labelLimit=320,
                    labelFontSize=12,
                    labelFontWeight=600,
                    labelColor="#0F172A",
                    ticks=False,
                    domain=False,
                    labelPadding=10,
                ),
            ),
            x=alt.X(
                "total_selections:Q",
                title="Total Unique Peer Selections in Team",
                scale=alt.Scale(domain=[0, x_domain_max]),
                axis=alt.Axis(
                    grid=True,
                    gridColor="#F1F5F9",
                    tickMinStep=1,
                    labelColor="#475569",
                    titleColor="#475569",
                    titleFontSize=12,
                    titleFontWeight=600,
                ),
            ),
            color=alt.Color(
                "highlight_tier:N",
                title="Team Rank Tier",
                scale=alt.Scale(
                    domain=["Top 3", "Top 4–10", "Rank 11+"],
                    range=["#1D4ED8", "#3B82F6", "#93C5FD"],
                ),
                legend=alt.Legend(orient="top", titleFontSize=11, labelFontSize=11) if show_legend else None,
            ),
            tooltip=[
                alt.Tooltip("rank:Q", title="Team Rank"),
                alt.Tooltip("team:N", title="Team"),
                alt.Tooltip("total_selections:Q", title="Total Peer Selections", format=",d"),
                alt.Tooltip("peers_selected_count:Q", title="Peers Selected in Team", format=",d"),
                alt.Tooltip("avg_selections_per_peer:Q", title="Avg Selections / Peer", format=".1f"),
                alt.Tooltip("top_peer_name:N", title="Top Peer in Team"),
                alt.Tooltip("top_peer_count:Q", title="Top Peer Selections", format=",d"),
                alt.Tooltip("share_pct:Q", title="Share of Total (%)", format=".2f"),
            ],
        )
    )

    value_labels = (
        alt.Chart(df_plot)
        .mark_text(
            align="left",
            baseline="middle",
            dx=6,
            fontSize=12,
            fontWeight=700,
            color="#0F172A",
        )
        .encode(
            y=alt.Y("rank_label:N", sort=ordered_labels),
            x=alt.X("total_selections:Q"),
            text=alt.Text("value_label:N"),
        )
    )

    layers: list[alt.Chart] = [bars, value_labels]
    if len(df_plot) >= 2:
        avg_val = float(df_plot["total_selections"].mean())
        df_avg = pd.DataFrame([{"avg_val": avg_val, "avg_label": f"Avg: {avg_val:.1f}"}])
        avg_rule = (
            alt.Chart(df_avg)
            .mark_rule(strokeDash=[4, 4], color="#64748B", strokeWidth=1.5)
            .encode(x=alt.X("avg_val:Q"), tooltip=[alt.Tooltip("avg_label:N", title="Displayed Avg")])
        )
        layers.insert(0, avg_rule)

    row_step = 42 if len(df_plot) <= 4 else 34
    chart_height = max(84, len(df_plot) * row_step + 44)
    return alt.layer(*layers).properties(height=chart_height).configure_view(strokeWidth=0)


def _render_most_selected_peers_section(
    snapshot: dict | None,
    workflow_summary: Mapping[str, Any],
) -> None:
    """Render the Most Selected Peers visualization card only when valid peer data exists."""
    df_eval, df_users, source_label = _resolve_home_peer_datasets(workflow_summary)
    if df_eval is None or df_eval.empty:
        return

    active_year = str(
        (snapshot or {}).get("evaluation_year")
        if isinstance(snapshot, dict) and snapshot.get("evaluation_year")
        else DEFAULT_EVALUATION_YEAR
    ).strip()
    active_round = (
        (snapshot or {}).get("evaluation_round")
        if isinstance(snapshot, dict) and snapshot.get("evaluation_round")
        else DEFAULT_EVALUATION_ROUND
    )

    baseline_peer_stats = compute_most_selected_peers(
        df_evaluations=df_eval,
        df_users=df_users,
        evaluation_year=active_year,
        evaluation_round=active_round,
        top_n=None,
    )
    if not baseline_peer_stats["has_data"]:
        return

    with st.container(border=True):
        base_sum = baseline_peer_stats["summary"]
        st.subheader("Most Selected Peer Evaluators")
        st.caption(
            f"Year `{active_year}` • Source: `{source_label}` • "
            f"`{base_sum['total_unique_peer_selections']:,}` unique active Peer relationships across "
            f"`{base_sum['unique_peers_selected']:,}` peer evaluator(s)."
        )

        mode_col, search_col, top_col = st.columns([1.3, 1.8, 0.9])
        view_mode = mode_col.radio(
            "Visualization View",
            options=["By Individual Peer", "By Team"],
            horizontal=True,
            key="home_peer_view_mode",
        )
        name_query = str(
            search_col.text_input(
                "Find Rank by Name or ID" if view_mode == "By Individual Peer" else "Find Team or Top Peer",
                placeholder=(
                    "Type employee name or ID (e.g., Sarat, KFP1-046)..."
                    if view_mode == "By Individual Peer"
                    else "Type team name or top peer..."
                ),
                key="home_peer_name_search",
            )
            or ""
        ).strip()
        top_n_choice = int(
            top_col.selectbox(
                "Top Displayed",
                options=[10, 15, 20, 30, 50],
                index=1,
                key="home_peer_top_n",
            )
        )

        if view_mode == "By Team":
            df_all_teams = compute_peer_selections_by_team(
                baseline_peer_stats["df_all_ranked"],
                top_n=None,
                search_query="",
            )
            df_teams_shown = compute_peer_selections_by_team(
                baseline_peer_stats["df_all_ranked"],
                top_n=top_n_choice,
                search_query=name_query,
            )
            if df_all_teams.empty or df_teams_shown.empty:
                st.caption("No teams match the current search query.")
                return

            lead_team = df_teams_shown.iloc[0]
            render_kpi_strip([
                {
                    "label": "Most Selected Team",
                    "value": str(lead_team["team"]),
                    "delta": f"Rank #{int(lead_team['rank'])} • {int(lead_team['total_selections']):,} selections",
                    "delta_color": "off",
                },
                {"label": "Teams with Peer Selections", "value": f"{len(df_all_teams):,}"},
                {"label": "Unique Peer Selections", "value": f"{base_sum['total_unique_peer_selections']:,}"},
                {
                    "label": "Top Peer in Leading Team",
                    "value": str(lead_team["top_peer_name"]),
                    "delta": f"{int(lead_team['top_peer_count']):,} selections ({lead_team['top_peer_id']})",
                    "delta_color": "off",
                },
            ])
            if name_query:
                st.success(
                    f"Found **{len(df_teams_shown):,}** matching team(s) out of **{len(df_all_teams):,}** — "
                    f"Top match: **#{int(lead_team['rank'])} {lead_team['team']}** "
                    f"(`{int(lead_team['total_selections']):,}` peer selections across `{int(lead_team['peers_selected_count'])}` peer(s))."
                )

            st.altair_chart(_build_team_peer_selections_chart(df_teams_shown), width="stretch")

            with st.expander(
                f"View Full Team Peer Selection Table ({len(df_all_teams):,} team(s))",
                expanded=False,
            ):
                df_t_table = df_all_teams[
                    [
                        "rank",
                        "team",
                        "total_selections",
                        "peers_selected_count",
                        "avg_selections_per_peer",
                        "top_peer_name",
                        "top_peer_id",
                        "top_peer_count",
                        "share_pct",
                    ]
                ].rename(
                    columns={
                        "rank": "Rank",
                        "team": "Team",
                        "total_selections": "Total Selections",
                        "peers_selected_count": "Peers Selected",
                        "avg_selections_per_peer": "Avg / Peer",
                        "top_peer_name": "Top Peer",
                        "top_peer_id": "Top Peer ID",
                        "top_peer_count": "Top Peer Selections",
                        "share_pct": "Share (%)",
                    }
                )
                st.dataframe(
                    df_t_table,
                    width="stretch",
                    hide_index=True,
                    column_config={
                        "Rank": st.column_config.NumberColumn("Rank", format="#%d"),
                        "Total Selections": st.column_config.NumberColumn("Total Selections", format="%d"),
                        "Peers Selected": st.column_config.NumberColumn("Peers Selected", format="%d"),
                        "Avg / Peer": st.column_config.NumberColumn("Avg / Peer", format="%.1f"),
                        "Share (%)": st.column_config.NumberColumn("Share (%)", format="%.2f%%"),
                    },
                )
                render_csv_download(
                    "Download Team Peer Selection CSV",
                    df_t_table,
                    file_name=f"team_peer_selections_{active_year}.csv",
                    key="home_download_team_peer_csv_btn",
                )
            return

        # Individual Peer view: Filter by Team + User Name + Selection Count Range + Name/ID Rank Lookup
        flt_c1, flt_c2, flt_c3 = st.columns([1.2, 1.4, 1.1])
        team_options = ["All Teams", *baseline_peer_stats["available_teams"]]
        if st.session_state.get("home_peer_team_filter") not in team_options:
            st.session_state["home_peer_team_filter"] = "All Teams"
        selected_team = flt_c1.selectbox(
            "Filter by Peer Evaluator Team",
            options=team_options,
            key="home_peer_team_filter",
        )

        peer_stats = compute_most_selected_peers(
            df_evaluations=df_eval,
            df_users=df_users,
            evaluation_year=active_year,
            evaluation_round=active_round,
            team_filter=None if selected_team == "All Teams" else selected_team,
            top_n=None,
        )
        if not peer_stats["has_data"]:
            st.caption("No valid peer selections match the selected team filter.")
            return

        p_sum = peer_stats["summary"]
        df_all_ranked = peer_stats["df_all_ranked"]

        user_label_by_id: dict[str, str] = {}
        for _, urow in df_all_ranked.iterrows():
            uid = str(urow.get("evaluator_user_id", "") or "").strip()
            uname = str(urow.get("evaluator_name", "") or "").strip()
            if uid and uid not in user_label_by_id:
                user_label_by_id[uid] = f"{uname} ({uid})" if uname else uid
        user_id_options = sorted(
            user_label_by_id.keys(),
            key=lambda u: (user_label_by_id[u].lower(), u),
        )
        prev_sel_users = st.session_state.get("home_peer_user_filter")
        if isinstance(prev_sel_users, list):
            st.session_state["home_peer_user_filter"] = [
                u for u in prev_sel_users if u in user_label_by_id
            ]
        selected_user_ids = flt_c2.multiselect(
            "Filter by User Name",
            options=user_id_options,
            format_func=lambda uid: user_label_by_id.get(uid, uid),
            placeholder="Select or type user name...",
            key="home_peer_user_filter",
        )

        min_cnt = int(df_all_ranked["selection_count"].min())
        max_cnt = int(df_all_ranked["selection_count"].max())
        if max_cnt > min_cnt:
            sel_min, sel_max = flt_c3.slider(
                "Filter by Selection Count Range",
                min_value=min_cnt,
                max_value=max_cnt,
                value=(min_cnt, max_cnt),
                key=f"home_peer_count_range_{selected_team}",
            )
        else:
            sel_min, sel_max = min_cnt, max_cnt

        df_filtered = df_all_ranked[
            (df_all_ranked["selection_count"] >= sel_min)
            & (df_all_ranked["selection_count"] <= sel_max)
        ].copy()

        if selected_user_ids:
            sel_user_set = set(selected_user_ids)
            df_filtered = df_filtered[
                df_filtered["evaluator_user_id"].astype(str).str.strip().isin(sel_user_set)
            ].copy()

        q_low = name_query.lower()
        if q_low:
            name_mask = (
                df_filtered["evaluator_name"].astype(str).str.lower().str.contains(q_low, regex=False)
                | df_filtered["evaluator_user_id"].astype(str).str.lower().str.contains(q_low, regex=False)
            )
            df_filtered = df_filtered[name_mask].copy()

        if df_filtered.empty:
            st.warning(
                f"No peer evaluator found matching `{name_query}` within `{selected_team}` "
                f"(count range `{sel_min}–{sel_max}`)."
            )
            return

        df_ranked = df_filtered.head(top_n_choice).copy()
        focus_peer = df_ranked.iloc[0]

        has_user_filter = bool(q_low or selected_user_ids)
        render_kpi_strip([
            {
                "label": "Matched Peer Rank" if has_user_filter else "Most Selected Peer",
                "value": str(focus_peer["evaluator_name"]),
                "delta": (
                    f"Rank #{int(focus_peer['rank'])} of {len(df_all_ranked):,} • "
                    f"{int(focus_peer['selection_count']):,} selections ({focus_peer['evaluator_user_id']})"
                ),
                "delta_color": "off",
            },
            {"label": "Unique Peer Selections", "value": f"{p_sum['total_unique_peer_selections']:,}"},
            {"label": "Peers Selected", "value": f"{p_sum['unique_peers_selected']:,}"},
            {"label": "Avg Selections / Peer", "value": f"{p_sum['avg_selections']:,.1f}"},
        ])

        if has_user_filter:
            scope_note = f"in **{selected_team}**" if selected_team != "All Teams" else "across **All Teams**"
            st.success(
                f"Found **{len(df_filtered):,}** matching peer(s) {scope_note} — "
                f"Best rank: **#{int(focus_peer['rank'])} of {len(df_all_ranked):,}** • "
                f"**{focus_peer['evaluator_name']}** (`{focus_peer['evaluator_user_id']}`, Team: `{focus_peer['team']}`) "
                f"selected **`{int(focus_peer['selection_count']):,}`** time(s)."
            )

        st.altair_chart(_build_most_selected_peers_chart(df_ranked), width="stretch")

        with st.expander(
            f"View Full Peer Selection Ranking Table ({len(df_filtered):,} matching of {len(df_all_ranked):,} peer evaluator(s))",
            expanded=has_user_filter,
        ):
            table_query = str(
                st.text_input(
                    "Filter Table by User Name or ID",
                    placeholder="Type user name or ID to filter rows...",
                    key="home_peer_table_name_filter",
                )
                or ""
            ).strip()
            df_table_src = df_filtered
            if table_query:
                tq_low = table_query.lower()
                t_mask = (
                    df_table_src["evaluator_name"].astype(str).str.lower().str.contains(tq_low, regex=False)
                    | df_table_src["evaluator_user_id"].astype(str).str.lower().str.contains(tq_low, regex=False)
                )
                df_table_src = df_table_src[t_mask].copy()

            df_table = df_table_src[
                [
                    "rank",
                    "evaluator_name",
                    "evaluator_user_id",
                    "team",
                    "club",
                    "selection_count",
                    "share_pct",
                ]
            ].rename(
                columns={
                    "rank": "Rank",
                    "evaluator_name": "Peer Name",
                    "evaluator_user_id": "Employee ID",
                    "team": "Team",
                    "club": "Club",
                    "selection_count": "Times Selected",
                    "share_pct": "Share (%)",
                }
            )
            st.dataframe(
                df_table,
                width="stretch",
                hide_index=True,
                column_config={
                    "Rank": st.column_config.NumberColumn("Rank", format="#%d"),
                    "Times Selected": st.column_config.NumberColumn("Times Selected", format="%d"),
                    "Share (%)": st.column_config.NumberColumn("Share (%)", format="%.2f%%"),
                },
            )
            render_csv_download(
                "Download Peer Selection Ranking CSV",
                df_table,
                file_name=f"most_selected_peers_{active_year}.csv",
                key="home_download_peer_ranking_csv_btn",
            )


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

    df_users = st.session_state.get("tab2_df_users")
    df_collected = st.session_state.get("tab2_df_collected")
    snap_sum = (snapshot.get("summary") or {}) if isinstance(snapshot, dict) else {}
    teams_str = (
        f"{snap_sum.get('Teams Completed', 0)} / {snap_sum.get('Total Discovered Teams', 0)}"
        if snap_sum
        else "Not Scanned"
    )
    render_kpi_strip([
        {"label": "Active Stage", "value": current_stage},
        {"label": "Teams Completed (4A)", "value": teams_str},
        {"label": "Working Baseline Users", "value": f"{len(df_users):,}" if df_users is not None else "0"},
        {"label": "Staged Master Rows", "value": f"{len(df_collected):,}" if df_collected is not None else "0"},
        {"label": "Pipeline Status", "value": overall_status},
    ])

    with st.container(border=True):
        act_col1, act_col2 = st.columns([3.2, 1.1], vertical_alignment="center")
        act_col1.markdown(
            f"**Recommended Next Step — `{current_stage}`**  \n"
            f"{next_action['description']}"
        )
        if act_col2.button(
            f"{next_action['label']} →",
            key="home_next_action_btn",
            type="primary",
            width="stretch",
        ):
            navigate_to_section(next_action["section"])
            st.rerun()

    st.markdown("### End-to-End Single-Pipeline Roadmap")
    st.caption("Select any stage card below to open its workspace directly.")

    cols = st.columns([4, 0.6, 4, 0.6, 4, 0.6, 4], vertical_alignment="center")
    for idx, node in enumerate(_ROADMAP_NODES):
        node_col = cols[idx * 2]
        section_name = node["section"]
        stage_info = stages[section_name]
        is_current = section_name == current_stage

        with node_col:
            with st.container(border=True):
                active_tag = " • **Active**" if is_current else ""
                st.caption(f"{node['step']}{active_tag}")
                st.markdown(f"**{node['title']}**")
                st.markdown(format_status_badge(stage_info["status"]))
                st.caption(f"{node['subtitle']} — {stage_info['detail']}")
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
                "<div style='display:flex; align-items:center; justify-content:center; height:100%; "
                "padding-top:3.2rem; color:#64748B; font-size:1.35rem; font-weight:700;'>→</div>",
                unsafe_allow_html=True,
            )

    _render_most_selected_peers_section(snapshot, summary)

    audit_meta = st.session_state.get("workflow_audit_meta") or {}
    with st.expander("Data Versioning & Audit Metadata", expanded=False):
        if audit_meta:
            df_audit = pd.DataFrame(list(audit_meta.values()))
            st.dataframe(df_audit, width="stretch", hide_index=True)
        else:
            st.caption("No stage audit events recorded in this session yet.")
