import asyncio
import csv
import logging
import os
import tempfile
from pathlib import Path
from typing import List, Dict, Any
from app.config import settings
from app.models import LeadRecord
from app.csv_safety import csv_safe

logger = logging.getLogger("LeadPulse.GoogleSheets")

HEADERS = [
    "Lead ID",
    "Business Name",
    "Category",
    "Canonical Domain",
    "Phone",
    "Email",
    "Street Address",
    "City",
    "State",
    "Zip Code",
    "Star Rating",
    "Reviews",
    "Website URL",
    "LinkedIn Profile",
    "Discovered At (UTC)",
    "Times Seen",
    "Last Seen At (UTC)",
    "Dedupe Key",
]

# Rows are matched on this column so repeat runs update rows in place instead of appending copies.
KEY_HEADER = "Dedupe Key"
KEY_COLUMN_INDEX = HEADERS.index(KEY_HEADER)


def _column_letter(index: int) -> str:
    """Converts a 1-based column index to its A1 letter (1 -> A, 27 -> AA)."""
    letters = ""
    while index > 0:
        index, remainder = divmod(index - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


LAST_COLUMN_LETTER = _column_letter(len(HEADERS))


def _dedupe_by_key(leads: List[LeadRecord]) -> List[LeadRecord]:
    """Keeps the last occurrence of each dedupe key, preserving first-seen order."""
    latest: Dict[str, LeadRecord] = {}
    for lead in leads:
        latest[lead.dedupe_key] = lead
    return list(latest.values())


def _plan_upsert(existing_keys: List[str], rows: List[List[Any]], key_index: int = KEY_COLUMN_INDEX) -> Dict[str, Any]:
    """
    Splits rows into in-place updates and appends.
    existing_keys[i] is the key stored in sheet row i + 1 (row 1 is the header).
    Returns {"updates": [(row_number, row)], "appends": [row]}.
    """
    row_number_by_key: Dict[str, int] = {}
    for row_number, key in enumerate(existing_keys[1:], start=2):
        if key and key not in row_number_by_key:
            row_number_by_key[key] = row_number

    updates = []
    appends = []
    for row in rows:
        row_number = row_number_by_key.get(row[key_index])
        if row_number is None:
            appends.append(row)
        else:
            updates.append((row_number, row))
    return {"updates": updates, "appends": appends}


class SheetLayoutError(RuntimeError):
    """Raised when the target worksheet holds data that was not written with HEADERS."""


class GoogleSheetsClient:
    """
    Google Sheets API integration for clean, deduplicated B2B leads.
    Upserts rows keyed on the lead's dedupe key, so re-running a scrape refreshes
    existing rows (times seen, enriched contacts) rather than appending duplicates.
    A local CSV mirror is kept with the same upsert semantics as an audit copy.
    """

    def __init__(self):
        self.creds_file = settings.GOOGLE_SERVICE_ACCOUNT_FILE
        self.sheet_id = settings.GOOGLE_SHEET_ID
        self.sheet_title = settings.GOOGLE_SHEET_TITLE
        self.mirror_csv_path = settings.DATA_DIR / "google_sheets_live_mirror.csv"
        self._client = None
        self._worksheet = None
        self._lock = asyncio.Lock()

    @property
    def is_configured(self) -> bool:
        return bool(self.creds_file) and Path(self.creds_file).is_file()

    @property
    def destination(self) -> str:
        return f"Google Sheets ({self.sheet_id or self.sheet_title})"

    def _get_gspread_worksheet(self):
        """Authenticates with Google Sheets and returns the first worksheet. Raises on failure."""
        if self._worksheet is not None:
            return self._worksheet

        import gspread
        self._client = gspread.service_account(filename=self.creds_file)

        if self.sheet_id:
            spreadsheet = self._client.open_by_key(self.sheet_id)
        else:
            try:
                spreadsheet = self._client.open(self.sheet_title)
            except gspread.SpreadsheetNotFound:
                logger.info(f"Creating new Google Spreadsheet: '{self.sheet_title}'")
                spreadsheet = self._client.create(self.sheet_title)

        worksheet = spreadsheet.sheet1
        if worksheet.row_values(1) != HEADERS:
            if len(worksheet.col_values(1)) > 1:
                raise SheetLayoutError(
                    "Worksheet already has data in a different column layout. Point GOOGLE_SHEET_ID at an "
                    f"empty sheet (expected header ends with '{KEY_HEADER}') so rows can be upserted."
                )
            logger.info("Writing header row in Google Sheet...")
            worksheet.update(
                range_name=f"A1:{LAST_COLUMN_LETTER}1",
                values=[HEADERS],
                value_input_option="RAW"
            )
            worksheet.freeze(rows=1)

        self._worksheet = worksheet
        return worksheet

    def _lead_to_row(self, lead: LeadRecord) -> List[Any]:
        return [
            lead.id,
            lead.name,
            lead.category,
            lead.domain or "",
            lead.phone or "",
            lead.email or "",
            lead.address or "",
            lead.city or "",
            lead.state or "",
            lead.zip_code or "",
            lead.rating if lead.rating is not None else "",
            lead.review_count or 0,
            lead.website or "",
            lead.social_linkedin or "",
            lead.first_seen_at,
            lead.times_seen,
            lead.last_seen_at,
            lead.dedupe_key,
        ]

    def _upsert_remote(self, rows: List[List[Any]]) -> Dict[str, int]:
        """Blocking gspread upsert. RAW input stops scraped text like '=IMPORTXML(...)' running as a formula."""
        worksheet = self._get_gspread_worksheet()
        existing_keys = worksheet.col_values(KEY_COLUMN_INDEX + 1)
        plan = _plan_upsert(existing_keys, rows)

        if plan["updates"]:
            worksheet.batch_update(
                [
                    {"range": f"A{row_number}:{LAST_COLUMN_LETTER}{row_number}", "values": [row]}
                    for row_number, row in plan["updates"]
                ],
                value_input_option="RAW"
            )
        if plan["appends"]:
            worksheet.append_rows(plan["appends"], value_input_option="RAW", table_range="A1")

        return {"updated": len(plan["updates"]), "appended": len(plan["appends"])}

    def _upsert_mirror(self, rows: List[List[Any]]) -> None:
        """Upserts rows into the local CSV mirror, rewriting it atomically."""
        existing: List[List[str]] = []
        if self.mirror_csv_path.exists():
            with open(self.mirror_csv_path, newline="", encoding="utf-8") as f:
                existing = list(csv.reader(f))
            if existing and existing[0] != HEADERS:
                legacy_path = self.mirror_csv_path.with_suffix(".legacy.csv")
                self.mirror_csv_path.replace(legacy_path)
                logger.info(f"Mirror CSV had an older column layout; moved to {legacy_path.name}")
                existing = []
        if not existing:
            existing = [HEADERS]

        keys = [r[KEY_COLUMN_INDEX] if len(r) > KEY_COLUMN_INDEX else "" for r in existing]
        plan = _plan_upsert(keys, rows)
        merged = [list(r) for r in existing]
        for row_number, row in plan["updates"]:
            merged[row_number - 1] = row
        merged.extend(plan["appends"])

        fd, tmp_path = tempfile.mkstemp(dir=self.mirror_csv_path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerows([[csv_safe(cell) for cell in row] for row in merged])
            os.replace(tmp_path, self.mirror_csv_path)
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

    async def push_leads(self, leads: List[LeadRecord]) -> Dict[str, Any]:
        """
        Upserts leads into Google Sheets (and the local mirror).
        Status is one of:
        - "synced": Google Sheets accepted the write
        - "failed": Sheets is configured but the write failed (see "error")
        - "not_configured": no service account; only the local mirror was written
        - "skipped": nothing to push
        """
        leads = _dedupe_by_key(leads)
        result: Dict[str, Any] = {"count": len(leads), "updated": 0, "appended": 0, "error": None}
        if not leads:
            return {**result, "status": "skipped", "destination": "none"}

        rows = [self._lead_to_row(lead) for lead in leads]

        async with self._lock:
            try:
                await asyncio.to_thread(self._upsert_mirror, rows)
            except Exception as e:  # the mirror is an audit copy; it must never block the Sheets write
                logger.error(f"Error writing local CSV mirror: {e}")

            if not self.is_configured:
                logger.info(
                    f"Google Sheets not configured; {len(rows)} leads written to '{self.mirror_csv_path.name}' only. "
                    "Set GOOGLE_SERVICE_ACCOUNT_FILE in .env to sync to Google Sheets."
                )
                return {
                    **result,
                    "status": "not_configured",
                    "destination": f"Local mirror only ({self.mirror_csv_path.name})",
                }

            try:
                counts = await asyncio.to_thread(self._upsert_remote, rows)
            except Exception as e:  # gspread/google-auth raise many unrelated exception types
                self._worksheet = None
                logger.error(f"Google Sheets upsert FAILED: {e}")
                return {
                    **result,
                    "status": "failed",
                    "destination": self.destination,
                    "error": f"{type(e).__name__}: {e}",
                }

        logger.info(f"Google Sheets upsert: {counts['appended']} appended, {counts['updated']} updated ({self.destination})")
        return {**result, **counts, "status": "synced", "destination": self.destination}
