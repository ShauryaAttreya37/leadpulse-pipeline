"""Delivers a feed as a CSV file, a Google Sheet tab and a Slack digest."""
import asyncio
import csv
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

from app.config import settings
from app.csv_safety import csv_safe
from app.integrations.google_sheets import _column_letter, _plan_upsert
from app.signals.models import Signal

logger = logging.getLogger("LeadPulse.Signals.Delivery")

SIGNAL_HEADERS = [
    "Score", "Business", "Category", "Address", "City", "ZIP", "Why it matters",
    "Opens", "Filed", "Expansion", "Legal entity", "Look up", "Source", "Source record",
    "First seen (UTC)", "Key",
]
SIGNAL_KEY_INDEX = SIGNAL_HEADERS.index("Key")
SHEET_TAB_TITLE = "Signals"
DIGEST_TOP_N = 10
SLACK_TIMEOUT_SECONDS = 10.0


def signal_to_row(signal: Signal) -> List[Any]:
    return [
        signal.score,
        signal.business_name,
        signal.category,
        signal.address,
        signal.city,
        signal.zip_code or "",
        "; ".join(signal.reasons),
        signal.opens_on.isoformat() if signal.opens_on else "",
        signal.signal_date.isoformat(),
        "Yes" if signal.is_expansion else "",
        signal.legal_name or "",
        signal.lookup_url,
        signal.source,
        signal.source_ref,
        signal.first_seen_at or "",
        signal.key,
    ]


def write_csv(signals: List[Signal], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(SIGNAL_HEADERS)
        writer.writerows([[csv_safe(cell) for cell in signal_to_row(signal)] for signal in signals])
    return path


def _upsert_sheet(sheet_id: str, rows: List[List[Any]]) -> Dict[str, int]:
    """Blocking gspread upsert into the 'Signals' tab, keyed on the Key column."""
    import gspread

    client = gspread.service_account(filename=settings.GOOGLE_SERVICE_ACCOUNT_FILE)
    spreadsheet = client.open_by_key(sheet_id)
    try:
        worksheet = spreadsheet.worksheet(SHEET_TAB_TITLE)
    except gspread.WorksheetNotFound:
        worksheet = spreadsheet.add_worksheet(title=SHEET_TAB_TITLE, rows=1000, cols=len(SIGNAL_HEADERS))
    last_column = _column_letter(len(SIGNAL_HEADERS))
    if worksheet.row_values(1) != SIGNAL_HEADERS:
        worksheet.update(range_name=f"A1:{last_column}1", values=[SIGNAL_HEADERS], value_input_option="RAW")
        worksheet.freeze(rows=1)

    plan = _plan_upsert(worksheet.col_values(SIGNAL_KEY_INDEX + 1), rows, key_index=SIGNAL_KEY_INDEX)
    if plan["updates"]:
        worksheet.batch_update(
            [{"range": f"A{n}:{last_column}{n}", "values": [row]} for n, row in plan["updates"]],
            value_input_option="RAW",
        )
    if plan["appends"]:
        worksheet.append_rows(plan["appends"], value_input_option="RAW", table_range="A1")
    return {"updated": len(plan["updates"]), "appended": len(plan["appends"])}


async def push_to_sheet(sheet_id: Optional[str], signals: List[Signal]) -> Dict[str, Any]:
    """Returns status synced, failed, not_configured or skipped."""
    creds = settings.GOOGLE_SERVICE_ACCOUNT_FILE
    if not sheet_id or not creds or not Path(creds).is_file():
        return {"status": "not_configured"}
    if not signals:
        return {"status": "skipped"}
    try:
        counts = await asyncio.to_thread(_upsert_sheet, sheet_id, [signal_to_row(s) for s in signals])
    except Exception as e:  # gspread/google-auth raise many unrelated exception types
        logger.error(f"Signals sheet upsert failed for {sheet_id}: {e}")
        return {"status": "failed", "error": f"{type(e).__name__}: {e}"}
    return {"status": "synced", **counts}


def _escape_mrkdwn(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def build_slack_digest(client_name: str, signals: List[Signal], sheet_url: Optional[str] = None) -> Dict[str, Any]:
    lines = []
    for s in signals[:DIGEST_TOP_N]:
        why = "; ".join(s.reasons[:2])
        lines.append(f"• *{_escape_mrkdwn(s.business_name)}* ({_escape_mrkdwn(s.category)}), "
                     f"{_escape_mrkdwn(s.address)}, {_escape_mrkdwn(s.city)} | score {s.score} | {_escape_mrkdwn(why)}")
    more = len(signals) - min(len(signals), DIGEST_TOP_N)
    full_list = f"<{sheet_url}|full sheet>" if sheet_url else "this week's CSV"
    footer = f"+{more} more in the {full_list}." if more else f"All signals are also in the {full_list}."
    title = f"{len(signals)} new businesses opening or expanding in your market"
    return {
        "text": f"{_escape_mrkdwn(client_name)}: {title}",
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": title[:150]}},
            {"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(lines) or "_No new signals this week._"}},
            {"type": "context", "elements": [{"type": "mrkdwn", "text": footer}]},
        ],
    }


async def send_slack_digest(http: httpx.AsyncClient, webhook_url: Optional[str], payload: Dict[str, Any]) -> Dict[str, Any]:
    if not webhook_url:
        return {"status": "not_configured"}
    try:
        response = await http.post(webhook_url, json=payload, timeout=SLACK_TIMEOUT_SECONDS)
        response.raise_for_status()
    except httpx.HTTPStatusError as e:
        error = f"Slack returned HTTP {e.response.status_code}"
        logger.error(f"Slack digest failed: {error}")
        return {"status": "failed", "error": error}
    except httpx.HTTPError as e:
        # str(e) can include the webhook URL, which is a secret
        logger.error(f"Slack digest failed: {type(e).__name__}")
        return {"status": "failed", "error": f"Slack request failed: {type(e).__name__}"}
    return {"status": "delivered"}
