import logging
import re
import threading
from urllib.parse import quote

import google.auth
from google.auth.transport.requests import AuthorizedSession

import config

logger = logging.getLogger(__name__)

SHEETS_READONLY_SCOPES = ["https://www.googleapis.com/auth/spreadsheets.readonly"]
SHEETS_API_BASE = "https://sheets.googleapis.com/v4/spreadsheets"

_credentials_lock = threading.Lock()
_cached_credentials = None


def _cell_text(row: list, index: int) -> str:
    """Safely extracts and strips a cell value from a spreadsheet row."""
    if index < 0 or index >= len(row) or row[index] is None:
        return ""
    return str(row[index]).strip()


def parse_sku_rows(rows: list[list]) -> dict[str, str]:
    """Parses live SKU spreadsheet rows into an ordered {bag: full_sku} mapping."""
    bag_col = 1
    num_col = 2
    sku_col = 3
    bag_map: dict[str, str] = {}

    for row in rows:
        if not row:
            continue

        normalized = [str(cell).strip().lower() if cell is not None else "" for cell in row]
        if "bag" in normalized:
            bag_col = normalized.index("bag")
            num_col = normalized.index("number") if "number" in normalized else bag_col + 1
            sku_col = num_col + 1
            continue

        bag = _cell_text(row, bag_col)
        if not bag or bag.lower() == "bag":
            continue

        number = _cell_text(row, num_col)
        full_sku = _cell_text(row, sku_col)
        if not full_sku and number:
            full_sku = f"{bag}-{number}"

        if not full_sku:
            logger.warning(f"Skipping SKU row for bag '{bag}' because both Number and full SKU are empty.")
            continue

        bag_map[bag] = full_sku

    return bag_map


def _get_credentials():
    """Lazily loads and caches default GCP credentials under a lock."""
    global _cached_credentials
    with _credentials_lock:
        if _cached_credentials is None:
            _cached_credentials, _ = google.auth.default(scopes=SHEETS_READONLY_SCOPES)
        return _cached_credentials


def _get_authorized_session() -> AuthorizedSession:
    """Builds a fresh AuthorizedSession backed by cached GCP credentials."""
    return AuthorizedSession(_get_credentials())


def _format_a1_range(sheet_name: str, cell_range: str = "A:D") -> str:
    """Formats an A1 range, quoting sheet names containing spaces or special characters."""
    if re.fullmatch(r"[A-Za-z0-9_]+", sheet_name):
        return f"{sheet_name}!{cell_range}"
    escaped = sheet_name.replace("'", "''")
    return f"'{escaped}'!{cell_range}"


def fetch_sku_bag_map(
    spreadsheet_id: str | None = None,
    sheet_name: str | None = None,
    timeout: int = 15,
) -> dict[str, str]:
    """Fetches live SKU bag mappings from the configured Google Sheet."""
    resolved_spreadsheet_id = spreadsheet_id or config.SKU_SPREADSHEET_ID
    if not resolved_spreadsheet_id:
        raise ValueError("SKU_SPREADSHEET_ID is not configured.")

    resolved_sheet_name = sheet_name or config.SKU_SHEET_NAME or "Sheet1"
    range_str = _format_a1_range(resolved_sheet_name, "A:D")
    encoded_range = quote(range_str, safe="")
    url = f"{SHEETS_API_BASE}/{resolved_spreadsheet_id}/values/{encoded_range}"

    session = _get_authorized_session()
    response = session.get(url, timeout=timeout)
    response.raise_for_status()
    rows = response.json().get("values", [])
    return parse_sku_rows(rows)
