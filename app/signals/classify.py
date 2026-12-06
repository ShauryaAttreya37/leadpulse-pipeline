"""
Turns raw state records into scored Signals.

Most new sales tax permits are home businesses, online sellers or paperwork changes.
These rules keep the ones that mean a business is moving into a physical space.
"""
import hashlib
import re
from datetime import date, datetime
from typing import Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote_plus

from app.signals.models import Signal

SALES_TAX_SOURCE = "Texas Comptroller: Active Sales Tax Permit Holders"
TABC_SOURCE = "TABC: Pending Original License Applications"

# Longest matching NAICS prefix wins.
STOREFRONT_NAICS: Dict[str, str] = {
    "7225": "Restaurant",
    "722410": "Bar",
    "722320": "Caterer",
    "441": "Auto dealer / parts",
    "442": "Furniture store",
    "443": "Electronics store",
    "444": "Home and garden store",
    "445": "Grocery / specialty food",
    "4453": "Liquor store",
    "446": "Health and beauty store",
    "447": "Gas station",
    "448": "Retail store",
    "451": "Retail store",
    "452": "Retail store",
    "453": "Retail store",
    "449": "Furniture / electronics store",
    "455": "Retail store",
    "456": "Health and beauty store",
    "457": "Gas station",
    "458": "Retail store",
    "459": "Retail store",
    "8121": "Salon / personal care",
    "8129": "Personal services",
    "8111": "Auto repair",
    "8114": "Repair shop",
    "81291": "Pet care",
    "71394": "Fitness studio",
    "7139": "Entertainment venue",
    "7111": "Performance venue",
    "6116": "Studio / school",
    "6244": "Child care",
    "621": "Medical / health clinic",
    "721": "Hotel / lodging",
    "5321": "Rental shop",
    "311811": "Bakery",
    "3121": "Brewery / winery / distillery",
}

OFFICE_NAICS_PREFIXES = ("51", "52", "53", "54", "55", "56", "61", "62", "81")

EXCLUDED_NAICS_PREFIXES = (
    "454",     # online and other non-store retail
    "722330",  # food trucks
    "722310",  # contract food service runs kitchens inside other companies' buildings
    "7115",    # independent artists and writers
    "81293",   # parking lots and garages
    "23",      # construction trades work on site, not from a storefront
    "11",
    "21",
    "22",
)

RESIDENTIAL_PATTERN = re.compile(r"\b(APT|APARTMENT|LOT|TRLR|TRAILER)\b\.?", re.IGNORECASE)
# Market stalls and stadium event vendors are not leases.
BOOTH_PATTERN = re.compile(r"BOOTH|\bSTALL\b|\bGATE\s+\d", re.IGNORECASE)
# Street types that are almost always houses in Texas metros, unless a suite says otherwise.
RESIDENTIAL_STREET_PATTERN = re.compile(r"\b(CV|COVE|CT|COURT|CIR|CIRCLE|TRL|TRAIL|BND|BEND|PATH|HOLW|HOLLOW|GLN|GLEN|TER|TERRACE|PASS)\b", re.IGNORECASE)
APARTMENT_UNIT_PATTERN = re.compile(r"\bUNIT\s+\d{4,}\b", re.IGNORECASE)
# Private mailboxes: "PMB 2158", "# 625012", "STE 34931"
MAILBOX_PATTERN = re.compile(r"\bPMB\b|#\s*\d{4,}\b|\b(?:STE|SUITE)\s*\d{5,}\b", re.IGNORECASE)
COMMERCIAL_UNIT_PATTERN = re.compile(r"\b(STE|SUITE|BLDG|BUILDING|SHOP)\b\.?", re.IGNORECASE)
INDIVIDUAL_ORG_TYPES = {"IS", "PI"}
PLACE_NAME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z .'\-]{0,60}$")

# A first sales date this far before the permit means the business already has its premises.
STALE_FIRST_SALE_DAYS = 45
# Two unrelated companies at the exact same suite is a coworking or virtual office address.
VIRTUAL_OFFICE_MIN_TENANTS = 2
ACQUISITION_MIN_SITES = 3
SAME_DAY_ACQUISITION_MIN_SITES = 2
ACQUISITION_PENALTY = 30
EXPANSION_BONUS = 20
MIN_SCORE_FLOOR = 0
MAX_SCORE = 100

TABC_LICENSE_CATEGORIES: Dict[str, str] = {
    "MB": "Bar / restaurant (mixed beverage)",
    "BG": "Bar / restaurant (wine and beer)",
    "BE": "Bar / restaurant (beer)",
    "N": "Private club",
    "NE": "Private club",
    "BQ": "Convenience / grocery (beer and wine)",
    "BF": "Convenience / grocery (beer and wine)",
    "P": "Liquor store",
    "Q": "Liquor store",
    "BP": "Brewpub",
}
# Higher wins when one premise files several licence types.
TABC_CATEGORY_PRIORITY = ["MB", "BG", "BE", "BP", "N", "NE", "P", "Q", "BQ", "BF"]

CORPORATE_SUFFIX_PATTERN = re.compile(r",?\s+\b(LLC|L\.L\.C|INC|INCORPORATED|CORP|CORPORATION|LTD|LP|PLLC|CO)\.?$", re.IGNORECASE)
EXPANSION_REASON_PREFIX = "Existing business opening location #"
SMALL_WORDS = {"of", "and", "the", "at", "on", "in", "for"}
# Vowel-less words are usually acronyms (MB, KMD, PP&P), except these address abbreviations.
TITLE_CASE_ABBREVIATIONS = {"ST", "RD", "DR", "LN", "BLVD", "FWY", "HWY", "PKWY", "CT", "CV", "TRL", "PL", "STE",
                            "BLDG", "SQ", "MR", "MRS", "JR", "SR", "XPY", "EXPY", "PKY", "BYP", "CRK", "HLS", "MTN"}
MAX_ACRONYM_LETTERS = 5
UPPER_TOKENS = {"LLC", "LP", "PLLC", "ATX", "USA", "US", "BBQ", "II", "III", "IV", "TX", "DFW", "FM", "SW", "SE", "NW", "NE"}
ORDINAL_PATTERN = re.compile(r"^(\d+)(ST|ND|RD|TH)$", re.IGNORECASE)
# A shop whose mailing address is the same street address, with no suite, is often run from home.
HOME_BASED_PENALTY = 15


def soql_quote(value: str) -> str:
    """Quotes a city name for a SoQL filter, rejecting anything that is not a plain place name."""
    if not PLACE_NAME_PATTERN.fullmatch(value or ""):
        raise ValueError(f"Not a valid place name: {value!r}")
    return "'" + value.upper().replace("'", "''") + "'"


def classify_naics(code: Optional[str]) -> Tuple[str, str]:
    """Returns (category, tier) where tier is storefront, office or excluded."""
    code = (code or "").strip()
    if not code or code.startswith(EXCLUDED_NAICS_PREFIXES):
        return ("Other", "excluded")
    for length in range(len(code), 2, -1):
        category = STOREFRONT_NAICS.get(code[:length])
        if category:
            return (category, "storefront")
    if code.startswith(OFFICE_NAICS_PREFIXES):
        return ("Office / professional services", "office")
    return ("Other", "excluded")


def is_residential_address(address: Optional[str]) -> bool:
    if not address:
        return False
    if RESIDENTIAL_PATTERN.search(address) or APARTMENT_UNIT_PATTERN.search(address):
        return True
    return bool(RESIDENTIAL_STREET_PATTERN.search(address)) and not has_commercial_unit(address)


def has_commercial_unit(address: Optional[str]) -> bool:
    return bool(address and COMMERCIAL_UNIT_PATTERN.search(address))


def _parse_date(value: Optional[str]) -> Optional[date]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value[:10]).date()
    except ValueError:
        return None


def _is_acronym(word: str) -> bool:
    if any(ch.isdigit() for ch in word) or "'" in word:
        return False
    letters = re.sub(r"[^A-Z]", "", word.upper())
    if not letters or len(letters) > MAX_ACRONYM_LETTERS or letters in TITLE_CASE_ABBREVIATIONS:
        return False
    return len(letters) == 1 or not re.search(r"[AEIOUY]", letters)


def _title_word(word: str) -> str:
    if any(ch.isdigit() for ch in word):
        ordinal = ORDINAL_PATTERN.match(word)
        return ordinal.group(1) + ordinal.group(2).lower() if ordinal else word.upper()
    if "&" in word and all(len(part) <= 3 for part in word.split("&")):
        return word.upper()
    titled = word[:1].upper() + word[1:].lower()
    if titled.startswith("Mc") and len(titled) > 3 and titled[2].isalpha():
        titled = "Mc" + titled[2].upper() + titled[3:]
    return titled


def _title(value: str) -> str:
    words = []
    for index, word in enumerate(value.split()):
        bare = word.strip(",.").upper()
        if bare in UPPER_TOKENS or _is_acronym(bare):
            words.append(word.upper())
        elif index and word.lower() in SMALL_WORDS:
            words.append(word.lower())
        else:
            words.append(_title_word(word))
    return " ".join(words)


def display_name(raw: Optional[str]) -> str:
    """Readable name without the legal suffix, e.g. 'TIKKA HOUSE LLC' -> 'Tikka House'."""
    clean = CORPORATE_SUFFIX_PATTERN.sub("", (raw or "").strip())
    return _title(clean) if clean.isupper() or clean.islower() else clean


def _legal_name(raw: Optional[str]) -> Optional[str]:
    raw = (raw or "").strip()
    if not raw:
        return None
    return _title(raw) if raw.isupper() else raw


def _normalize_street(address: str) -> str:
    """Street line without the suite, for matching the same premise across filings."""
    street = COMMERCIAL_UNIT_PATTERN.split(address.upper())[0]
    street = re.sub(r"[^\w\s]", " ", street)
    return re.sub(r"\s+", " ", street).strip()


def _key(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


def _lookup_url(name: str, address: str, city: str) -> str:
    return "https://www.google.com/search?q=" + quote_plus(f"{name} {address} {city} TX")


def _location_number(row: dict) -> int:
    try:
        return max(1, int(row.get("outlet_number") or 1))
    except (TypeError, ValueError):
        return 1


def _clamp(score: int) -> int:
    return max(MIN_SCORE_FLOOR, min(MAX_SCORE, score))


def _score_permit(row: dict, tier: str, opens_on: Optional[date], issued: date, today: date) -> Tuple[int, List[str]]:
    reasons: List[str] = []
    score = 50 if tier == "storefront" else 30
    outlet_address = row.get("outlet_address", "")

    if has_commercial_unit(outlet_address):
        score += 15
        reasons.append("Commercial suite address")

    location_number = _location_number(row)
    if location_number > 1:
        score += EXPANSION_BONUS
        reasons.append(f"{EXPANSION_REASON_PREFIX}{location_number}")

    if opens_on and opens_on > today:
        score += 15
        reasons.append(f"Opens {opens_on.isoformat()}")
    elif opens_on and (issued - opens_on).days <= 30:
        score += 10
        reasons.append(f"Started selling {opens_on.isoformat()}")

    same_as_mailing = _normalize_street(outlet_address) == _normalize_street(row.get("taxpayer_address") or "")
    if same_as_mailing and not has_commercial_unit(outlet_address):
        score -= HOME_BASED_PENALTY
        reasons.append("Mailing address is the same as the shop: may be home-based")

    taxpayer_state = (row.get("taxpayer_state") or "").upper()
    if taxpayer_state and taxpayer_state != "TX":
        score += 10
        reasons.append(f"{taxpayer_state} company entering Texas")

    return _clamp(score), reasons


def permit_to_signal(row: dict, today: date) -> Optional[Signal]:
    """Scores one sales tax permit row. Returns None when it is not a new physical location."""
    outlet_address = (row.get("outlet_address") or "").strip()
    issued = _parse_date(row.get("outlet_permit_issue_date"))
    taxpayer_number = row.get("taxpayer_number")
    if not (outlet_address and issued and taxpayer_number and row.get("outlet_name")):
        return None

    category, tier = classify_naics(row.get("outlet_naics_code"))
    if tier == "excluded" or is_residential_address(outlet_address) or MAILBOX_PATTERN.search(outlet_address) \
            or BOOTH_PATTERN.search(outlet_address):
        return None
    if tier == "office" and not has_commercial_unit(outlet_address):
        return None
    is_individual = (row.get("taxpayer_organization_type") or "").upper() in INDIVIDUAL_ORG_TYPES
    if is_individual and _normalize_street(outlet_address) == _normalize_street(row.get("taxpayer_address") or ""):
        return None

    opens_on = _parse_date(row.get("outlet_first_sales_date"))
    if opens_on and (issued - opens_on).days > STALE_FIRST_SALE_DAYS:
        return None

    score, reasons = _score_permit(row, tier, opens_on, issued, today)
    location_number = _location_number(row)
    name = display_name(row["outlet_name"])
    city = _title(row.get("outlet_city") or "")
    return Signal(
        key=_key("permit", taxpayer_number, str(location_number)),
        signal_type="new_sales_tax_permit",
        business_name=name,
        legal_name=_legal_name(row.get("taxpayer_name")),
        category=category,
        address=_title(outlet_address),
        city=city,
        zip_code=(row.get("outlet_zip_code") or "")[:5] or None,
        signal_date=issued,
        opens_on=opens_on,
        is_expansion=location_number > 1,
        location_number=location_number,
        score=score,
        reasons=reasons,
        source=SALES_TAX_SOURCE,
        source_ref=f"Taxpayer {taxpayer_number}, outlet {location_number}, NAICS {row.get('outlet_naics_code')}",
        lookup_url=_lookup_url(name, outlet_address, city),
    )


def _group_tabc_rows(rows: Iterable[dict]) -> Dict[Tuple[str, str], List[dict]]:
    groups: Dict[Tuple[str, str], List[dict]] = {}
    for row in rows:
        license_type = (row.get("license_type") or "").upper()
        owner, address = (row.get("owner") or "").strip(), (row.get("address") or "").strip()
        if license_type not in TABC_LICENSE_CATEGORIES or not (owner and address):
            continue
        group_key = (display_name(owner).upper(), _normalize_street(address))
        groups.setdefault(group_key, []).append(row)
    return groups


def _tabc_group_to_signal(group: List[dict], today: date) -> Optional[Signal]:
    types = sorted({row["license_type"].upper() for row in group}, key=TABC_CATEGORY_PRIORITY.index)
    dates = [d for d in (_parse_date(row.get("submission_date")) for row in group) if d]
    if not dates:
        return None
    first = group[0]
    raw_address = re.split(r",\s*" + re.escape(first.get("city") or "\0") + r"\b", first["address"].strip(),
                           flags=re.IGNORECASE)[0].strip().rstrip(",")
    address = _title(raw_address) if raw_address.isupper() else raw_address
    city = _title(first.get("city") or "")
    name = display_name(first["owner"])

    score, reasons = 65, [f"Applied for TABC licence ({', '.join(types)})"]
    if has_commercial_unit(address):
        score += 10
        reasons.append("Commercial suite address")
    if types[0] in {"MB", "BG", "BE", "BP"}:
        score += 10
        reasons.append("On-premise drinking: needs a built-out venue")

    return Signal(
        key=_key("tabc", name.upper(), _normalize_street(address)),
        signal_type="liquor_license_application",
        business_name=name,
        legal_name=_legal_name(first["owner"]),
        category=TABC_LICENSE_CATEGORIES[types[0]],
        address=address,
        city=city,
        zip_code=(first.get("zip") or "")[:5] or None,
        signal_date=min(dates),
        score=_clamp(score),
        reasons=reasons,
        source=TABC_SOURCE,
        source_ref="Applications " + ", ".join(sorted({f"{row.get('application_id')} ({row['license_type'].upper()})" for row in group})),
        lookup_url=_lookup_url(name, address, city),
    )


def tabc_rows_to_signals(rows: Iterable[dict], today: date) -> List[Signal]:
    """Merges each premise's licence applications (e.g. MB + FB + LH) into one signal."""
    signals = [_tabc_group_to_signal(group, today) for group in _group_tabc_rows(rows).values()]
    return [signal for signal in signals if signal]


def _premise_key(signal: Signal) -> str:
    return signal.address.upper()


def drop_virtual_offices(signals: List[Signal]) -> List[Signal]:
    """Drops addresses shared by several unrelated businesses in one batch: mail drops and virtual offices."""
    owners_by_address: Dict[str, set] = {}
    for signal in signals:
        owners_by_address.setdefault(_premise_key(signal), set()).add(signal.legal_name or signal.business_name)
    return [s for s in signals if len(owners_by_address[_premise_key(s)]) < VIRTUAL_OFFICE_MIN_TENANTS]


def _acquisition_reason(signal: Signal, sites_by_owner: Dict[str, int], sites_by_owner_day: Dict[tuple, int]) -> Optional[str]:
    if signal.signal_type != "new_sales_tax_permit" or not signal.legal_name:
        return None
    same_day = sites_by_owner_day.get((signal.legal_name, signal.opens_on), 0)
    if signal.opens_on and same_day >= SAME_DAY_ACQUISITION_MIN_SITES:
        return f"Possible ownership change: same owner registered {same_day} sites opening the same day"
    sites = sites_by_owner.get(signal.legal_name, 0)
    if sites >= ACQUISITION_MIN_SITES:
        return f"Likely ownership change: same owner registered {sites} sites this week"
    return None


def flag_acquisitions(signals: List[Signal]) -> List[Signal]:
    """
    One owner registering several sites at once (3+ in a week, or 2+ opening the same day) is usually
    buying existing locations, such as a franchise resale, not leasing new space.
    Keeps them, but ranks them lower and says why.
    """
    sites_by_owner: Dict[str, int] = {}
    sites_by_owner_day: Dict[tuple, int] = {}
    for signal in signals:
        if signal.signal_type == "new_sales_tax_permit" and signal.legal_name:
            sites_by_owner[signal.legal_name] = sites_by_owner.get(signal.legal_name, 0) + 1
            day_key = (signal.legal_name, signal.opens_on)
            sites_by_owner_day[day_key] = sites_by_owner_day.get(day_key, 0) + 1

    flagged: List[Signal] = []
    for signal in signals:
        reason = _acquisition_reason(signal, sites_by_owner, sites_by_owner_day)
        if reason is None:
            flagged.append(signal)
            continue
        reasons = [r for r in signal.reasons if not r.startswith(EXPANSION_REASON_PREFIX)]
        bonus_removed = len(signal.reasons) - len(reasons)
        flagged.append(signal.model_copy(update={
            "is_expansion": False,
            "score": _clamp(signal.score - ACQUISITION_PENALTY - EXPANSION_BONUS * bonus_removed),
            "reasons": [reason] + reasons,
        }))
    return flagged
