"""Pure rules: which brokerages look commercial, which metro they are in, and what their website might be."""
import re
from typing import List, Optional, Tuple

from app.prospects.metros import METROS

METRO_COUNTIES = {metro.name: list(metro.counties) for metro in METROS}
COUNTY_TO_METRO = {county: metro for metro, counties in METRO_COUNTIES.items() for county in counties}

STRONG_TERMS = {
    "COMMERCIAL": "commercial", "CRE": "CRE", "RETAIL": "retail", "TENANT": "tenant rep",
    "INDUSTRIAL": "industrial", "OFFICE": "office", "LEASING": "leasing", "NNN": "net lease",
}
WEAK_TERMS = {
    "INVESTMENT": "investment", "INVESTMENTS": "investment", "CAPITAL": "capital", "ADVISORS": "advisors",
    "ADVISORY": "advisors", "PROPERTIES": "properties", "LAND": "land", "DEVELOPMENT": "development",
}
STRONG_SCORE = 50
WEAK_SCORE = 15

# Residential brands and words: the signals feed is the wrong product for them.
RESIDENTIAL_TERMS = ("HOME", "HOMES", "RESIDENTIAL", "LUXURY", "FAMILY", "MOVE", "NEST", "DREAM", "HOUSE",
                     "HUNTING", "RANCH", "RANCHES", "FARM", "FARMS", "REFERRAL")
FRANCHISE_TERMS = ("KELLER WILLIAMS", "RE/MAX", "REMAX", "COLDWELL", "CENTURY 21", "EXP REALTY", "COMPASS RE",
                   "REDFIN", "BERKSHIRE HATHAWAY", "SOTHEBY", "EXIT REALTY", "UNITED REAL ESTATE", "FATHOM",
                   "REAL BROKER", "JPAR", "EBBY HALLIDAY", "WILLIAM DAVIS", "ALLIE BETH", "DAVE PERRY")
# Large firms with research teams of their own; they will not buy a $250 list.
NATIONAL_FIRMS = ("CBRE", "JONES LANG", "JLL", "CUSHMAN", "COLLIERS", "MARCUS & MILLICHAP", "NEWMARK",
                  "AVISON YOUNG", "TRANSWESTERN", "NAI ", "STREAM REALTY", "WEITZMAN", "SAVILLS", "LEE & ASSOCIATES",
                  "HFF", "BERKADIA", "INSTITUTIONAL PROPERTY ADVISORS", "SVN", "KIDDER MATHEWS", "PARTNERS REAL ESTATE",
                  "HOLLIDAY FENOGLIO", "WALKER & DUNLOP", "KW COMMERCIAL", "COLDWELL BANKER COMMERCIAL",
                  "LINCOLN PROPERTY", "FRANKLIN STREET", "GRANITE PROPERTIES", "HINES ", "TRAMMELL CROW")

LEGAL_SUFFIXES = {"LLC", "INC", "INCORPORATED", "CORP", "CORPORATION", "LTD", "LP", "LLP", "PLLC", "CO", "COMPANY", "THE"}
ABBREVIATIONS = [("COMMERCIALREALESTATE", "CRE"), ("REALESTATE", "RE")]
MAX_DOMAIN_CANDIDATES = 8


def metro_for_county(county: Optional[str]) -> Optional[str]:
    return COUNTY_TO_METRO.get((county or "").strip().upper())


LLC_PATTERN = re.compile(r"\bL\.\s?L\.\s?C\.?|\bL\.\s?P\.", re.IGNORECASE)


def _words(name: str) -> List[str]:
    clean = LLC_PATTERN.sub(" LLC ", name)
    return re.findall(r"[A-Z0-9]+", clean.upper().replace("&", " AND "))


def name_fit(name: str) -> Tuple[int, List[str]]:
    """Scores how commercial a brokerage name looks. 0 means exclude."""
    upper = f" {name.upper()} "
    if any(term in upper for term in NATIONAL_FIRMS + FRANCHISE_TERMS):
        return 0, []
    words = set(_words(name))
    if words & set(RESIDENTIAL_TERMS):
        return 0, []
    reasons = [label for term, label in STRONG_TERMS.items() if term in words]
    score = STRONG_SCORE if reasons else 0
    weak = [label for term, label in WEAK_TERMS.items() if term in words and label not in reasons]
    score += WEAK_SCORE * min(len(weak), 2)
    return min(score, 100), reasons + weak


def first_name(full_name: Optional[str]) -> Optional[str]:
    """'KALISHA MONIQUE REED' -> 'Kalisha'; skips initials like 'J.'."""
    for part in (full_name or "").split():
        clean = part.strip(".,")
        if len(clean) > 1 and clean.isalpha():
            return clean.capitalize()
    return None


def exact_domains(name: str) -> set:
    """Domains spelled from the whole firm name; anything shorter needs the name confirmed on the page."""
    words = [w for w in _words(name) if w not in LEGAL_SUFFIXES and w != "AND"]
    joined = "".join(words)
    exact = {joined.lower() + ".com"} if joined else set()
    exact |= {joined.replace(long, short).lower() + ".com" for long, short in ABBREVIATIONS if long in joined}
    return exact


def domain_candidates(name: str) -> List[str]:
    """Likely .com domains for a firm name, most likely first."""
    words = [w for w in _words(name) if w not in LEGAL_SUFFIXES and w != "AND"]
    if not words:
        return []
    joined = "".join(words)
    candidates = [joined]
    for long, short in ABBREVIATIONS:
        if long in joined:
            candidates.append(joined.replace(long, short))
    core = [w for w in words if w not in {"REAL", "ESTATE", "REALTY", "GROUP", "PARTNERS", "SERVICES", "LLC"}]
    if core:
        candidates.append("".join(core))
    if len(words) >= 2:
        candidates.append("".join(words[:2]))
        candidates.append(words[0] + "cre")
    candidates.append(joined + "tx")
    seen: List[str] = []
    for candidate in candidates:
        domain = candidate.lower() + ".com"
        if len(candidate) >= 4 and domain not in seen:
            seen.append(domain)
    return seen[:MAX_DOMAIN_CANDIDATES]
