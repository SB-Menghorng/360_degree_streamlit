"""Theme constants, tab labels, and semantic status badge helpers."""

TAB_MONITOR = "Refresh & Validate Team Progress"
TAB_CONFIGURE = "Configure New Evaluation Process"
TAB_FORMALIZE = "Formalize Outputs & Master Sheet"

STATUS_BADGE_MAP: dict[str, str] = {
    "COMPLETED": "green",
    "PASS": "green",
    "N/A (PASS)": "green",
    "SCHEMA VERIFIED": "green",
    "IN_PROGRESS": "blue",
    "IN PROGRESS": "blue",
    "READY_TO_ADD": "blue",
    "UNRESOLVED": "orange",
    "SUPERVISOR_CONFLICT": "orange",
    "REVIEW_REQUIRED": "orange",
    "NEEDS REVIEW": "orange",
    "INSPECTION_FAILED": "red",
    "FAIL": "red",
    "FAILED": "red",
    "INVALID_HEADER": "red",
    "INACCESSIBLE": "red",
    "INACCESSIBLE_SPREADSHEET": "red",
    "NOT_STARTED": "gray",
    "PENDING": "gray",
    "NOT_WORKING": "gray",
    "NOT_APPLICABLE": "gray",
}


def format_status_badge(status: str) -> str:
    """Return a Streamlit native markdown color badge string for a status token."""
    raw = str(status or "").strip()
    if not raw:
        return ":gray-badge[UNKNOWN]"
    color = STATUS_BADGE_MAP.get(raw.upper(), "gray")
    return f":{color}-badge[{raw}]"
