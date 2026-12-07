"""Evaluation relationship builders, master combiner, and raw format reconstruction."""

import pandas as pd

from src.config import (
    DEFAULT_EVALUATION_YEAR,
    DEFAULT_RELATIONSHIP_STATUS,
    DEFAULT_RELATIONSHIP_STRENGTH,
    RAW_EXPORT_COLUMNS,
)

_BASE_REL_COLUMNS = [
    "employee_user_id",
    "peer_user_id",
    "relationship_type",
    "strength",
    "status",
    "year",
]


def build_standardized_relationship_dataframe(
    df_user_raw: pd.DataFrame,
    df_standardized_users: pd.DataFrame,
    year: str = DEFAULT_EVALUATION_YEAR,
) -> pd.DataFrame:
    """Extract and verify Peer/Supervisor/Subordinate relationships from raw logs."""
    df_raw = df_user_raw.copy()
    df_raw.columns = [str(col).strip().lower() for col in df_raw.columns]

    valid_user_ids = set(df_standardized_users["user_id"].astype(str).str.strip())

    supervisor_map: dict[str, str] = {}
    subordinate_map: dict[str, set[str]] = {}

    if "employee_id" in df_raw.columns and "id_supervisor" in df_raw.columns:
        for _, r in df_raw[["employee_id", "id_supervisor"]].drop_duplicates().iterrows():
            e_id = str(r.get("employee_id", "")).strip()
            s_id = str(r.get("id_supervisor", "")).strip()
            if e_id and s_id and e_id != "nan" and s_id != "nan":
                supervisor_map[e_id] = s_id
                subordinate_map.setdefault(s_id, set()).add(e_id)

    def _get_val(r, key: str) -> str:
        val = r.get(key, "")
        if isinstance(val, pd.Series):
            val = val.iloc[0]
        return "" if pd.isna(val) else str(val).strip()

    relationship_rows = []
    for _, row in df_raw.iterrows():
        emp_id = _get_val(row, "employee_id")
        target_id = _get_val(row, "id_peer")

        if (
            not emp_id
            or emp_id == "nan"
            or not target_id
            or target_id == "nan"
            or emp_id == target_id
        ):
            continue

        if emp_id in valid_user_ids and target_id in valid_user_ids:
            rel_type = "Peer"
            if target_id == supervisor_map.get(emp_id, ""):
                rel_type = "Supervisor"
            if target_id in subordinate_map.get(emp_id, set()):
                rel_type = "Subordinate"

            relationship_rows.append({
                "employee_user_id": emp_id,
                "peer_user_id": target_id,
                "relationship_type": rel_type,
                "strength": DEFAULT_RELATIONSHIP_STRENGTH,
                "status": DEFAULT_RELATIONSHIP_STATUS,
                "year": year,
            })

    if not relationship_rows:
        return pd.DataFrame(columns=_BASE_REL_COLUMNS)

    return (
        pd.DataFrame(relationship_rows)
        .drop_duplicates(subset=["employee_user_id", "peer_user_id"])
        .reset_index(drop=True)
    )


def _build_hierarchy_relationships(
    df_standardized_users: pd.DataFrame,
    relationship_type: str,
    year: str = DEFAULT_EVALUATION_YEAR,
) -> pd.DataFrame:
    """Build Supervisor or Subordinate relationships from user_supervisor_id."""
    df_std = df_standardized_users.copy()
    df_std.columns = df_std.columns.str.strip()

    if "user_id" not in df_std.columns or "user_supervisor_id" not in df_std.columns:
        raise ValueError(
            "Missing required columns ('user_id' or 'user_supervisor_id') "
            "in standardized users."
        )

    valid_user_ids = set(df_std["user_id"].astype(str).str.strip())
    rows = []

    for _, row in df_std.iterrows():
        emp_id = str(row.get("user_id", "")).strip()
        sup_id = str(row.get("user_supervisor_id", "")).strip()

        if (
            not emp_id
            or emp_id == "nan"
            or not sup_id
            or sup_id == "nan"
            or emp_id == sup_id
        ):
            continue

        if emp_id in valid_user_ids and sup_id in valid_user_ids:
            if relationship_type == "Subordinate":
                employee_user_id, peer_user_id = sup_id, emp_id
            else:
                employee_user_id, peer_user_id = emp_id, sup_id

            rows.append({
                "employee_user_id": employee_user_id,
                "peer_user_id": peer_user_id,
                "relationship_type": relationship_type,
                "strength": DEFAULT_RELATIONSHIP_STRENGTH,
                "status": DEFAULT_RELATIONSHIP_STATUS,
                "year": year,
            })

    if not rows:
        return pd.DataFrame(columns=_BASE_REL_COLUMNS)

    return (
        pd.DataFrame(rows)
        .drop_duplicates(subset=["employee_user_id", "peer_user_id"])
        .reset_index(drop=True)
    )


def build_standardized_subordinate_dataframe_from_standard(
    df_standardized_users: pd.DataFrame,
    year: str = DEFAULT_EVALUATION_YEAR,
) -> pd.DataFrame:
    """Extract subordinate evaluation relationships (manager -> subordinate)."""
    return _build_hierarchy_relationships(
        df_standardized_users, relationship_type="Subordinate", year=year
    )


def build_standardized_supervisor_dataframe_from_standard(
    df_standardized_users: pd.DataFrame,
    year: str = DEFAULT_EVALUATION_YEAR,
) -> pd.DataFrame:
    """Extract supervisor evaluation relationships (employee -> manager)."""
    return _build_hierarchy_relationships(
        df_standardized_users, relationship_type="Supervisor", year=year
    )


def combine_all_evaluation_relationships(
    df_peer: pd.DataFrame,
    df_supervisor: pd.DataFrame,
    df_subordinate: pd.DataFrame,
    df_standardized_users: pd.DataFrame,
) -> pd.DataFrame:
    """Combine peer, supervisor, and subordinate tables and enrich with user details."""
    df_combined = pd.concat([df_peer, df_supervisor, df_subordinate], ignore_index=True)
    df_combined = df_combined.drop_duplicates(
        subset=["employee_user_id", "peer_user_id", "relationship_type"]
    ).reset_index(drop=True)

    df_std = df_standardized_users.copy()
    df_std.columns = df_std.columns.str.strip()
    user_lookup = df_std.set_index("user_id").to_dict("index")

    enriched_rows = []
    for _, row in df_combined.iterrows():
        emp_id = row["employee_user_id"]
        eval_id = row["peer_user_id"]
        emp_info = user_lookup.get(emp_id, {})
        eval_info = user_lookup.get(eval_id, {})

        enriched_rows.append({
            "employee_user_id": emp_id,
            "employee_name": emp_info.get("user_eng_name", ""),
            "employee_club": emp_info.get("club", ""),
            "employee_team": emp_info.get("team", ""),
            "evaluator_user_id": eval_id,
            "evaluator_name": eval_info.get("user_eng_name", ""),
            "evaluator_club": eval_info.get("club", ""),
            "evaluator_team": eval_info.get("team", ""),
            "relationship_type": row["relationship_type"],
            "strength": row.get("strength", DEFAULT_RELATIONSHIP_STRENGTH),
            "status": row.get("status", DEFAULT_RELATIONSHIP_STATUS),
            "year": row.get("year", DEFAULT_EVALUATION_YEAR),
        })

    return pd.DataFrame(enriched_rows)


def reconstruct_raw_format(
    df_master_relationships: pd.DataFrame,
    df_unique_standardized: pd.DataFrame,
) -> pd.DataFrame:
    """Transform master relationships back into the 14-column raw spreadsheet format."""
    std_df = df_unique_standardized.copy()
    std_df.columns = std_df.columns.str.strip()
    user_lookup = std_df.set_index("user_id").to_dict("index")

    raw_rows = []
    for idx, row in df_master_relationships.iterrows():
        emp_id = row.get("employee_user_id", "")
        eval_id = row.get("evaluator_user_id", "")

        emp_info = user_lookup.get(emp_id, {})
        eval_info = user_lookup.get(eval_id, {})
        sup_id = emp_info.get("user_supervisor_id", "")
        sup_info = user_lookup.get(sup_id, {})

        raw_rows.append([
            idx + 1,
            emp_id,
            emp_info.get("user_eng_name", ""),
            emp_info.get("role", ""),
            emp_info.get("unit", ""),
            emp_info.get("club", ""),
            emp_info.get("team", ""),
            sup_id,
            sup_info.get("user_eng_name", ""),
            "",
            eval_id,
            eval_info.get("user_eng_name", ""),
            eval_info.get("club", ""),
            eval_info.get("team", ""),
        ])

    return pd.DataFrame(raw_rows, columns=RAW_EXPORT_COLUMNS)
