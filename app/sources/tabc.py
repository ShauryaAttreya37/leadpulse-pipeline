"""
TABC new-openings feed.

Every Texas business that will sell alcohol applies to the Texas Alcoholic Beverage Commission
(TABC) before it opens. TABC publishes the new-license applications it has received but not yet
decided ("Received" / "In Review") as open data, refreshed daily. That makes it an early list of
restaurants, bars and stores about to open, which is what retail and restaurant brokers prospect.

This module:
1. Loads the filings from the Socrata API (or a CSV exported from the portal).
2. Maps the dataset's columns by name, so a renamed column fails loudly instead of silently.
3. Merges the several filings TABC records for one location (a primary license plus
   subordinate permits, re-filed applications) into one row per location.
4. Counts how many other locations the same owner, or the same trade name, has pending in Texas.
   Operators opening several locations at once are the chains looking for sites.
5. Filters to a broker's counties, a recent filing window and, optionally, restaurants or stores.

Run `python scripts/tabc_feed.py --inspect` first to see the live columns and coverage.
"""
from __future__ import annotations

import csv
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set
from urllib.parse import quote_plus

import httpx

from app.csv_safety import csv_safe
from app.deduper import LeadDeduper

SOCRATA_DOMAIN = "data.texas.gov"
# "Pending Original New Primary and Subordinate License Application(s)"
PENDING_DATASET_ID = "mxm5-tdpj"
PAGE_SIZE = 10_000
MAX_ROWS = 200_000

# Our field name -> normalized column names that may hold it, in order of preference.
# Normalized = lowercase letters and digits only, so "Trade Name" and "trade_name" both match.
FIELD_CANDIDATES: Dict[str, Sequence[str]] = {
    "trade_name": ("tradename", "dba", "businessname", "establishmentname"),
    "owner": ("owner", "ownername", "legalname", "licensee", "applicantname", "applicant"),
    "address": ("address", "address1", "streetaddress", "locationaddress", "premisesaddress"),
    "address_2": ("address2", "addressline2"),
    "city": ("city",),
    "zip": ("zip", "zipcode", "postalcode"),
    "county": ("county", "countyname"),
    "license_type": ("licensetype", "licensetypecode", "permittype"),
    "submitted": ("submissiondate", "submitteddate", "datesubmitted", "applicationdate", "receiveddate"),
    "application_id": ("applicationid", "appid"),
    "phone": ("phone", "phonenumber", "businessphone"),
}

# Plain-English names for the license codes a broker will see most. Other codes are shown as-is.
LICENSE_LABELS = {
    "MB": "Mixed Beverage",
    "LB": "Mixed Beverage Late Hours",
    "BG": "Wine and Beer Retailer",
    "BQ": "Wine and Beer Retailer Off-Premise",
    "P": "Package Store",
    "FB": "Food and Beverage Certificate",
}
ON_PREMISE_CODES = {"MB", "LB", "BG", "BE", "FB", "N"}
OFF_PREMISE_CODES = {"BQ", "BF", "P", "Q"}
VENUE_RESTAURANT = "Restaurant / bar"
VENUE_STORE = "Store (off-premise)"

# County presets by metro area. Pass several --area flags to combine them.
AREA_PRESETS: Dict[str, List[str]] = {
    "dfw": ["Dallas", "Tarrant", "Collin", "Denton", "Rockwall", "Ellis", "Kaufman", "Johnson", "Parker", "Hunt", "Wise"],
    "austin": ["Travis", "Williamson", "Hays", "Bastrop", "Caldwell"],
    "san-antonio": ["Bexar", "Comal", "Guadalupe", "Kendall", "Medina", "Wilson", "Atascosa", "Bandera"],
    "central-texas": ["Bell", "McLennan", "Coryell", "Burnet", "Brazos"],
    "south-texas": ["Nueces", "San Patricio", "Hidalgo", "Cameron", "Starr", "Willacy", "Webb"],
    "houston": ["Harris", "Fort Bend", "Montgomery", "Brazoria", "Galveston", "Liberty", "Waller", "Chambers"],
}

OUTPUT_COLUMNS = [
    "Trade Name",
    "Owner (legal entity)",
    "Venue Type",
    "Address",
    "City",
    "County",
    "ZIP",
    "License Types",
    "First Filed",
    "Other Pending TX Locations (same owner)",
    "Other Pending TX Locations (same name)",
    "Website",
    "Phone",
    "Email",
    "Map Link",
    "TABC Application IDs",
    "Filings Merged",
    "New Since Last Run",
    "Location Key",
]

_CORP_SUFFIXES = re.compile(
    r"\b(L ?L ?C|L ?L ?P|P ?L ?L ?C|INC|INCORPORATED|CORP|CORPORATION|CO|COMPANY|L ?P|LTD|LIMITED|PC|DBA|THE)\b"
)
_STORE_NUMBER = re.compile(r"#\s*\d+|\b(?:NO|NUM|NUMBER|STORE|UNIT|LOCATION|LOC)\.?\s*\d+\b")
_STREET_WORDS = {
    "STREET": "ST", "AVENUE": "AVE", "ROAD": "RD", "BOULEVARD": "BLVD", "DRIVE": "DR",
    "PARKWAY": "PKWY", "HIGHWAY": "HWY", "FREEWAY": "FWY", "EXPRESSWAY": "EXPY", "LANE": "LN",
    "COURT": "CT", "PLACE": "PL", "TRAIL": "TRL", "CIRCLE": "CIR", "SUITE": "STE",
    "NORTH": "N", "SOUTH": "S", "EAST": "E", "WEST": "W",
}
_SUITE_TAIL = re.compile(r"\b(STE|UNIT|BLDG|BUILDING|APT|SPACE|SP|RM|ROOM)\b.*$")


class TabcFeedError(RuntimeError):
    """The data could not be loaded or does not have the columns this feed needs."""


def _norm_column(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def _text(value: Any) -> str:
    """Socrata can return dicts for location columns; only plain values are kept."""
    if value is None or isinstance(value, (dict, list)):
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def canon(value: str) -> str:
    """Uppercase, apostrophes dropped (CHUY'S -> CHUYS), other punctuation to spaces."""
    text = value.upper().replace("&", " AND ")
    text = re.sub(r"['’`]", "", text)
    text = re.sub(r"[^A-Z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def owner_key(owner: str) -> str:
    key = _CORP_SUFFIXES.sub(" ", canon(owner))
    key = re.sub(r"\s+", " ", key).strip()
    return key if len(key) >= 3 else ""


def brand_key(trade_name: str) -> str:
    """Trade name without store numbers or a ' - Location' tail, so a chain's sites share one key."""
    name = re.split(r"\s[-–|]\s", trade_name.upper(), maxsplit=1)[0]
    name = _STORE_NUMBER.sub(" ", name)
    key = _CORP_SUFFIXES.sub(" ", canon(name))
    key = re.sub(r"\s\d+$", "", re.sub(r"\s+", " ", key).strip())
    return key if len(key) >= 4 else ""


def address_key(address: str) -> str:
    """Street address with suite/unit dropped and street words abbreviated."""
    text = canon(address.replace("#", " STE "))
    text = " ".join(_STREET_WORDS.get(token, token) for token in text.split())
    return _SUITE_TAIL.sub("", text).strip()


def normalize_county(county: str) -> str:
    return re.sub(r"\s+COUNTY$", "", canon(county))


def parse_date(value: str) -> Optional[date]:
    value = value.strip()
    if not value:
        return None
    iso = re.match(r"(\d{4})-(\d{2})-(\d{2})", value)
    if iso:
        try:
            return date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
        except ValueError:
            return None
    for fmt in ("%m/%d/%Y", "%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %H:%M", "%Y%m%d"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def license_code(raw: str) -> str:
    return raw.strip().upper()


def venue_type(codes: Iterable[str]) -> str:
    codes = [c.upper() for c in codes]
    if any(c in ON_PREMISE_CODES for c in codes):
        return VENUE_RESTAURANT
    if any(c in OFF_PREMISE_CODES for c in codes):
        return VENUE_STORE
    text = " ".join(codes)
    if "OFF-PREMISE" in text or "OFF PREMISE" in text or "PACKAGE" in text:
        return VENUE_STORE
    if any(word in text for word in ("MIXED BEVERAGE", "ON-PREMISE", "ON PREMISE", "FOOD AND BEVERAGE", "RETAILER")):
        return VENUE_RESTAURANT
    return ""


def describe_license(code: str) -> str:
    label = LICENSE_LABELS.get(code)
    return f"{code} ({label})" if label else code


@dataclass
class Filing:
    trade_name: str
    owner: str
    address: str
    address_2: str
    city: str
    zip: str
    county: str
    license_type: str
    submitted: Optional[date]
    application_id: str
    phone: str


@dataclass
class Location:
    key: str
    trade_name: str
    owner: str
    address: str
    city: str
    county: str
    zip: str
    license_types: List[str]
    application_ids: List[str]
    first_filed: Optional[date]
    phone: str
    filings: int
    owner_key: str
    brand_key: str
    other_same_owner: int = 0
    other_same_name: int = 0
    website: str = ""
    email: str = ""
    is_new: bool = True

    @property
    def venue(self) -> str:
        return venue_type(self.license_types)

    @property
    def related(self) -> int:
        return max(self.other_same_owner, self.other_same_name)

    def map_link(self) -> str:
        query = " ".join(p for p in (self.trade_name, self.address, self.city, "TX") if p)
        return f"https://www.google.com/maps/search/?api=1&query={quote_plus(query)}"

    def to_row(self) -> List[Any]:
        return [
            self.trade_name,
            self.owner,
            self.venue,
            self.address,
            self.city,
            self.county,
            self.zip,
            ", ".join(describe_license(c) for c in self.license_types),
            self.first_filed.isoformat() if self.first_filed else "",
            self.other_same_owner,
            self.other_same_name,
            self.website,
            self.phone,
            self.email,
            self.map_link(),
            ", ".join(self.application_ids),
            self.filings,
            "Yes" if self.is_new else "No",
            self.key,
        ]


@dataclass
class FeedResult:
    total_filings: int
    total_locations: int
    selected: List[Location]
    fields: Dict[str, str]
    warnings: List[str] = field(default_factory=list)


# ------------------------------------------------------------------ loading

def fetch_rows(
    client: httpx.Client,
    dataset_id: str = PENDING_DATASET_ID,
    domain: str = SOCRATA_DOMAIN,
    app_token: Optional[str] = None,
    page_size: int = PAGE_SIZE,
    max_rows: int = MAX_ROWS,
) -> List[Dict[str, Any]]:
    """Pages through a Socrata dataset's JSON API. An app token only raises the rate limit."""
    url = f"https://{domain}/resource/{dataset_id}.json"
    headers = {"X-App-Token": app_token} if app_token else {}
    rows: List[Dict[str, Any]] = []
    offset = 0
    while offset < max_rows:
        params = {"$limit": str(page_size), "$offset": str(offset), "$order": ":id"}
        try:
            resp = client.get(url, params=params, headers=headers)
            resp.raise_for_status()
            page = resp.json()
        except (httpx.HTTPError, ValueError) as e:
            raise TabcFeedError(f"Could not load {url}: {e}") from e
        if not isinstance(page, list):
            raise TabcFeedError(f"Unexpected response from {url}: {str(page)[:200]}")
        rows.extend(page)
        if len(page) < page_size:
            break
        offset += page_size
    return rows


def load_csv(path: Path) -> List[Dict[str, Any]]:
    """Reads a CSV exported from the open data portal ('Export' -> CSV)."""
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def all_columns(rows: Sequence[Dict[str, Any]]) -> List[str]:
    """Socrata JSON leaves out empty cells, so the column set is the union of every row's keys."""
    seen: Dict[str, None] = {}
    for row in rows:
        for key in row:
            if not str(key).startswith(":"):
                seen.setdefault(key, None)
    return list(seen)


def resolve_fields(columns: Sequence[str]) -> Dict[str, str]:
    """Maps our field names to the dataset's columns. Raises if a required one is missing."""
    by_norm = {}
    for column in columns:
        by_norm.setdefault(_norm_column(column), column)
    fields = {}
    for name, candidates in FIELD_CANDIDATES.items():
        for candidate in candidates:
            if candidate in by_norm:
                fields[name] = by_norm[candidate]
                break
    missing = []
    if "trade_name" not in fields and "owner" not in fields:
        missing.append("a trade name or owner column")
    if "address" not in fields:
        missing.append("an address column")
    if "county" not in fields and "city" not in fields:
        missing.append("a county or city column")
    if missing:
        raise TabcFeedError(
            f"The data is missing {', '.join(missing)}. Columns found: {', '.join(columns) or 'none'}. "
            "Add the right column name to FIELD_CANDIDATES in app/sources/tabc.py."
        )
    return fields


def to_filings(rows: Sequence[Dict[str, Any]], fields: Dict[str, str]) -> List[Filing]:
    def get(row: Dict[str, Any], name: str) -> str:
        column = fields.get(name)
        return _text(row.get(column)) if column else ""

    filings = []
    for row in rows:
        trade_name, owner = get(row, "trade_name"), get(row, "owner")
        if not trade_name and not owner:
            continue
        filings.append(Filing(
            trade_name=trade_name or owner,
            owner=owner,
            address=get(row, "address"),
            address_2=get(row, "address_2"),
            city=get(row, "city").title(),
            zip=re.sub(r"\D", "", get(row, "zip"))[:5],
            county=get(row, "county").title(),
            license_type=license_code(get(row, "license_type")),
            submitted=parse_date(get(row, "submitted")),
            application_id=get(row, "application_id"),
            phone=get(row, "phone"),
        ))
    return filings


# ------------------------------------------------------------------ merging

def location_key(filing: Filing) -> str:
    who = brand_key(filing.trade_name) or owner_key(filing.owner) or canon(filing.trade_name)
    street = address_key(filing.address)
    if street:
        return f"{street}|{filing.zip}|{who}"
    return f"{who}|{canon(filing.city)}"


def merge_locations(filings: Sequence[Filing]) -> List[Location]:
    """One row per location: the primary license, its subordinate permits and re-filings collapse."""
    groups: Dict[str, List[Filing]] = {}
    for filing in filings:
        groups.setdefault(location_key(filing), []).append(filing)

    locations = []
    for key, group in groups.items():
        first = group[0]
        names = Counter(f.trade_name for f in group if f.trade_name)
        trade_name = names.most_common(1)[0][0] if names else first.owner
        owner = next((f.owner for f in group if f.owner), "")
        address = first.address + (f", {first.address_2}" if first.address_2 else "")
        dates = [f.submitted for f in group if f.submitted]
        phone = next((f.phone for f in group if f.phone), "")
        locations.append(Location(
            key=key,
            trade_name=trade_name,
            owner=owner,
            address=address,
            city=first.city,
            county=next((f.county for f in group if f.county), ""),
            zip=first.zip,
            license_types=sorted({f.license_type for f in group if f.license_type}),
            application_ids=sorted({f.application_id for f in group if f.application_id}),
            first_filed=min(dates) if dates else None,
            phone=LeadDeduper.normalize_phone(phone) or "",
            filings=len(group),
            owner_key=owner_key(owner),
            brand_key=brand_key(trade_name),
        ))
    count_related(locations)
    return locations


def count_related(locations: Sequence[Location]) -> None:
    """Fills in how many other pending Texas locations share each location's owner or trade name."""
    by_owner = Counter(loc.owner_key for loc in locations if loc.owner_key)
    by_name = Counter(loc.brand_key for loc in locations if loc.brand_key)
    for loc in locations:
        loc.other_same_owner = by_owner[loc.owner_key] - 1 if loc.owner_key else 0
        loc.other_same_name = by_name[loc.brand_key] - 1 if loc.brand_key else 0


# ------------------------------------------------------------------ selecting

def counties_for(areas: Iterable[str], extra_counties: Iterable[str] = ()) -> Set[str]:
    counties: Set[str] = set()
    for area in areas:
        if area not in AREA_PRESETS:
            raise TabcFeedError(f"Unknown area '{area}'. Choose from: {', '.join(sorted(AREA_PRESETS))}")
        counties.update(normalize_county(c) for c in AREA_PRESETS[area])
    counties.update(normalize_county(c) for c in extra_counties if c.strip())
    return counties


def select_locations(
    locations: Sequence[Location],
    counties: Optional[Set[str]] = None,
    cities: Optional[Set[str]] = None,
    since: Optional[date] = None,
    venue: str = "all",
    license_types: Optional[Set[str]] = None,
) -> List[Location]:
    """Keeps a broker's area and window, then puts multi-location operators and recent filings first."""
    city_keys = {canon(c) for c in cities} if cities else None
    chosen = []
    for loc in locations:
        if counties is not None or city_keys is not None:
            in_county = counties is not None and normalize_county(loc.county) in counties
            in_city = city_keys is not None and canon(loc.city) in city_keys
            if not (in_county or in_city):
                continue
        if since is not None and (loc.first_filed is None or loc.first_filed < since):
            continue
        if venue == "restaurants" and loc.venue != VENUE_RESTAURANT:
            continue
        if venue == "stores" and loc.venue != VENUE_STORE:
            continue
        if license_types and not (set(loc.license_types) & license_types):
            continue
        chosen.append(loc)
    chosen.sort(key=lambda loc: (
        -loc.related,
        -(loc.first_filed.toordinal() if loc.first_filed else 0),
        loc.trade_name.upper(),
    ))
    return chosen


def build_feed(
    rows: Sequence[Dict[str, Any]],
    counties: Optional[Set[str]] = None,
    cities: Optional[Set[str]] = None,
    since: Optional[date] = None,
    venue: str = "all",
    license_types: Optional[Set[str]] = None,
) -> FeedResult:
    """Rows from the API or a CSV in, ranked locations for one broker's area out."""
    fields = resolve_fields(all_columns(rows))
    filings = to_filings(rows, fields)
    warnings = []
    if since is not None and "submitted" not in fields:
        warnings.append("No submission date column found, so the --days window was not applied.")
        since = None
    if counties is not None and "county" not in fields:
        warnings.append("No county column found; filtering on --city only.")
        counties = None
        if cities is None:
            raise TabcFeedError("This data has no county column. Use --city instead of --area/--county.")
    # Related-location counts use every pending filing in Texas, not just the broker's area.
    locations = merge_locations(filings)
    selected = select_locations(locations, counties, cities, since, venue, license_types)
    if venue != "all" and locations:
        unknown = sum(1 for loc in locations if not loc.venue)
        if unknown > len(locations) / 2:
            warnings.append(
                f"{unknown} of {len(locations)} locations have license types this feed does not recognise, "
                "so --venue may hide real openings. Check the license types with --inspect."
            )
    return FeedResult(
        total_filings=len(filings),
        total_locations=len(locations),
        selected=selected,
        fields=fields,
        warnings=warnings,
    )


def inspect_rows(rows: Sequence[Dict[str, Any]], samples: int = 3) -> str:
    """A plain-text report of the live columns, coverage and value ranges."""
    columns = all_columns(rows)
    lines = [f"{len(rows)} filings, {len(columns)} columns", "", "Columns (filled in how many filings):"]
    for column in columns:
        filled = sum(1 for r in rows if _text(r.get(column)))
        lines.append(f"  {column}: {filled}")
    try:
        fields = resolve_fields(columns)
    except TabcFeedError as e:
        lines += ["", f"PROBLEM: {e}"]
        return "\n".join(lines)
    lines += ["", "Columns this feed will use:"]
    lines += [f"  {name} <- {column}" for name, column in fields.items()]
    unused = [name for name in FIELD_CANDIDATES if name not in fields]
    if unused:
        lines.append(f"  (not found: {', '.join(unused)})")

    filings = to_filings(rows, fields)
    if "county" in fields:
        counties = Counter(f.county or "(blank)" for f in filings)
        lines += ["", "Top counties:"] + [f"  {c}: {n}" for c, n in counties.most_common(15)]
        lines.append(f"  ... {len(counties)} counties in total")
    if "license_type" in fields:
        types = Counter(f.license_type or "(blank)" for f in filings)
        lines += ["", "License types:"] + [f"  {describe_license(t)}: {n}" for t, n in types.most_common(25)]
    dates = sorted(f.submitted for f in filings if f.submitted)
    if dates:
        lines += ["", f"Filed between {dates[0]} and {dates[-1]}"]
    locations = merge_locations(filings)
    lines += ["", f"{len(locations)} locations after merging duplicate filings"]
    lines += ["", "Sample filings:"]
    for row in rows[:samples]:
        lines.append("  " + "; ".join(f"{fields[n]}={_text(row.get(fields[n]))}" for n in fields))
    return "\n".join(lines)


# ------------------------------------------------------------------ delivery

class SeenStore:
    """Remembers which locations each broker has already been sent, so weekly runs show only new ones."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS feed_seen (
                    feed TEXT NOT NULL,
                    label TEXT NOT NULL,
                    location_key TEXT NOT NULL,
                    first_sent_at TEXT NOT NULL,
                    PRIMARY KEY (feed, label, location_key)
                )
            """)

    def seen_keys(self, feed: str, label: str) -> Set[str]:
        with sqlite3.connect(self.db_path) as conn:
            rows = conn.execute(
                "SELECT location_key FROM feed_seen WHERE feed = ? AND label = ?", (feed, label)
            ).fetchall()
        return {r[0] for r in rows}

    def remember(self, feed: str, label: str, keys: Iterable[str]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with sqlite3.connect(self.db_path) as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO feed_seen (feed, label, location_key, first_sent_at) VALUES (?, ?, ?, ?)",
                [(feed, label, key, now) for key in keys],
            )


def mark_new(locations: Sequence[Location], seen: Set[str]) -> None:
    for loc in locations:
        loc.is_new = loc.key not in seen


def sheet_rows(locations: Sequence[Location]) -> List[List[Any]]:
    return [OUTPUT_COLUMNS] + [loc.to_row() for loc in locations]


def write_csv(path: Path, locations: Sequence[Location]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows([[csv_safe(cell) for cell in row] for row in sheet_rows(locations)])
    return path


def write_sheet_tab(spreadsheet: Any, title: str, locations: Sequence[Location]) -> int:
    """
    Replaces one tab of a Google Sheet with the feed. Creates the tab if needed, and refuses to
    overwrite a tab that holds other data. RAW input keeps scraped text from running as formulas.
    """
    import gspread

    rows = sheet_rows(locations)
    try:
        worksheet = spreadsheet.worksheet(title)
    except gspread.exceptions.WorksheetNotFound:
        worksheet = spreadsheet.add_worksheet(title=title, rows=max(100, len(rows) + 10), cols=len(OUTPUT_COLUMNS))
    else:
        header = worksheet.row_values(1)
        if header and header != OUTPUT_COLUMNS:
            raise TabcFeedError(
                f"Tab '{title}' already holds other data. Use a different --label or delete that tab."
            )
    worksheet.clear()
    if worksheet.row_count < len(rows) or worksheet.col_count < len(OUTPUT_COLUMNS):
        worksheet.resize(rows=max(worksheet.row_count, len(rows) + 10), cols=max(worksheet.col_count, len(OUTPUT_COLUMNS)))
    worksheet.update(range_name="A1", values=rows, value_input_option="RAW")
    worksheet.freeze(rows=1)
    return len(rows) - 1
