"""Theme constants, tab labels, global CSS tokens, and semantic status badge helpers."""

import streamlit as st

TAB_MONITOR = "Refresh & Validate Team Progress"
TAB_CONFIGURE = "Configure New Evaluation Process"
TAB_FORMALIZE = "Formalize Outputs & Master Sheet"

STATUS_BADGE_MAP: dict[str, str] = {
    "COMPLETED": "green",
    "CONFIRMED": "green",
    "VALIDATED": "green",
    "READY": "green",
    "COLLECTED": "green",
    "MATCHED": "green",
    "PASS": "green",
    "N/A (PASS)": "green",
    "SCHEMA VERIFIED": "green",
    "IN_PROGRESS": "blue",
    "IN PROGRESS": "blue",
    "READY_TO_ADD": "blue",
    "PARTIAL": "orange",
    "UNRESOLVED": "orange",
    "SUPERVISOR_CONFLICT": "orange",
    "REVIEW_REQUIRED": "orange",
    "NEEDS REVIEW": "orange",
    "POTENTIALLY_RESIGNED": "orange",
    "INCONSISTENT": "orange",
    "WARNING": "orange",
    "INSPECTION_FAILED": "red",
    "BLOCKING": "red",
    "BLOCKING ERRORS": "red",
    "OFFICIALLY_RESIGNED": "red",
    "FAIL": "red",
    "FAILED": "red",
    "INVALID_HEADER": "red",
    "INACCESSIBLE": "red",
    "INACCESSIBLE_SPREADSHEET": "red",
    "NOT_STARTED": "gray",
    "NOT COLLECTED": "gray",
    "PENDING": "gray",
    "PENDING / STALE": "gray",
    "NOT_WORKING": "gray",
    "NOT_APPLICABLE": "gray",
}

STAGE_ICON_MAP: dict[str, str] = {
    "COMPLETED": "✓",
    "IN PROGRESS": "●",
    "IN_PROGRESS": "●",
    "FAILED": "✕",
    "PENDING": "○",
}


def format_status_badge(status: str) -> str:
    """Return a Streamlit native markdown color badge string for a status token."""
    raw = str(status or "").strip()
    if not raw:
        return ":gray-badge[UNKNOWN]"
    color = STATUS_BADGE_MAP.get(raw.upper(), "gray")
    return f":{color}-badge[{raw}]"


def stage_status_icon(status: str) -> str:
    """Return a concise Unicode status glyph for navigation buttons and steppers."""
    return STAGE_ICON_MAP.get(str(status or "").strip().upper(), "○")


GLOBAL_UI_CSS = """
<style>
/* Layout & Page Rhythm */
.block-container {
    padding-top: 1.5rem !important;
    padding-bottom: 3rem !important;
    max-width: 1440px !important;
}

/* Typography & Tabular Numerals */
h1, h2, h3, h4 {
    letter-spacing: -0.015em;
    color: #0F172A;
}
div[data-testid="stMetricValue"],
div[data-testid="stDataFrame"] {
    font-variant-numeric: tabular-nums;
}

/* Uniform Metric Cards */
div[data-testid="stHorizontalBlock"] > div[data-testid="stColumn"] > div[data-testid="stVerticalBlock"],
div[data-testid="stHorizontalBlock"] div[data-testid="stMetric"] {
    height: 100%;
}
div[data-testid="stMetric"] {
    min-height: 106px;
    display: flex;
    flex-direction: column;
    justify-content: space-between;
    background: #FFFFFF;
    border: 1px solid #E2E8F0 !important;
    border-radius: 12px !important;
    padding: 0.85rem 1rem !important;
    box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03);
    transition: border-color 0.15s ease, box-shadow 0.15s ease;
}
div[data-testid="stMetric"]:hover {
    border-color: #CBD5E1 !important;
    box-shadow: 0 3px 8px rgba(15, 23, 42, 0.05);
}
div[data-testid="stMetricLabel"] p {
    font-size: 0.78rem !important;
    font-weight: 600 !important;
    text-transform: uppercase;
    letter-spacing: 0.03em;
    color: #475569 !important;
}
div[data-testid="stMetricValue"] {
    font-size: 1.65rem !important;
    font-weight: 700 !important;
    color: #0F172A !important;
    line-height: 1.2 !important;
}

/* Bordered Card Containers */
div[data-testid="stVerticalBlockBorderWrapper"] {
    background: #FFFFFF;
    border: 1px solid #E2E8F0 !important;
    border-radius: 12px !important;
    box-shadow: 0 1px 3px rgba(15, 23, 42, 0.03);
}

/* Buttons & Interactive Controls */
div.stButton > button,
div.stDownloadButton > button,
div.stLinkButton > a {
    border-radius: 9px !important;
    font-weight: 600 !important;
    transition: all 0.15s ease !important;
}
div.stButton > button[kind="primary"] {
    box-shadow: 0 1px 2px rgba(37, 99, 235, 0.2);
}
div.stButton > button[kind="secondary"] {
    border-color: #CBD5E1 !important;
    background-color: #FFFFFF !important;
}
div.stButton > button[kind="secondary"]:hover:not(:disabled) {
    border-color: #94A3B8 !important;
    background-color: #F8FAFC !important;
}

/* Expanders & Tabs */
details[data-testid="stExpander"] {
    border-radius: 10px !important;
    border-color: #E2E8F0 !important;
    background: #FFFFFF;
}
button[data-baseweb="tab"] {
    font-weight: 600 !important;
    padding-left: 1rem !important;
    padding-right: 1rem !important;
}

/* Sidebar Refinement */
section[data-testid="stSidebar"] {
    background-color: #FFFFFF !important;
    border-right: 1px solid #E2E8F0 !important;
}
section[data-testid="stSidebar"] .block-container {
    padding-top: 1.25rem !important;
}
section[data-testid="stSidebar"] div.stButton > button {
    justify-content: flex-start !important;
    text-align: left !important;
}

/* Custom Pipeline Stepper & Triage Pills */
.kfp-stepper {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 0.6rem;
    margin: 0.25rem 0 1rem 0;
}
.kfp-step-item {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 0.55rem 0.85rem;
    border-radius: 10px;
    border: 1px solid #E2E8F0;
    background: #FFFFFF;
    font-size: 0.83rem;
}
.kfp-step-item.is-active {
    border-color: #2563EB;
    background: #EFF6FF;
    box-shadow: 0 0 0 1px rgba(37, 99, 235, 0.15);
}
.kfp-step-item.is-done {
    border-color: #BBF7D0;
    background: #F0FDF4;
}
.kfp-step-item.is-failed {
    border-color: #FECACA;
    background: #FEF2F2;
}
.kfp-step-title {
    font-weight: 600;
    color: #0F172A;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
}
.kfp-step-badge {
    font-size: 0.72rem;
    font-weight: 700;
    padding: 0.12rem 0.48rem;
    border-radius: 999px;
    text-transform: uppercase;
    letter-spacing: 0.03em;
}
.kfp-badge-completed { background: #DCFCE7; color: #166534; }
.kfp-badge-in-progress { background: #DBEAFE; color: #1E40AF; }
.kfp-badge-failed { background: #FEE2E2; color: #991B1B; }
.kfp-badge-pending { background: #F1F5F9; color: #475569; }

.kfp-role-banner {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 0.55rem 0.75rem;
    border-radius: 10px;
    font-size: 0.82rem;
    font-weight: 600;
    margin-bottom: 0.5rem;
}
.kfp-role-admin {
    background: #ECFDF5;
    border: 1px solid #A7F3D0;
    color: #065F46;
}
.kfp-role-viewer {
    background: #EFF6FF;
    border: 1px solid #BFDBFE;
    color: #1E40AF;
}
@media (max-width: 900px) {
    .kfp-stepper {
        grid-template-columns: repeat(2, minmax(0, 1fr));
    }
}
</style>
"""


def inject_global_styles() -> None:
    """Inject consistent enterprise design tokens and layout styles into the current page."""
    st.markdown(GLOBAL_UI_CSS, unsafe_allow_html=True)
