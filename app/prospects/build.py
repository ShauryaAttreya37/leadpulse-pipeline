"""End to end: TREC brokerages -> commercial filter -> website and email -> score -> first email."""
import asyncio
import csv
import re
import logging
from datetime import date
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlparse

import httpx

from app.csv_safety import csv_safe
from app.prospects import trec
from app.prospects.classify import first_name, metro_for_county, name_fit
from app.prospects.emails import EXAMPLES_PER_EMAIL, build_email, pick_examples
from app.prospects.metros import METRO_BY_NAME
from app.prospects.enrich import choose_email, find_site
from app.signals.classify import display_name
from app.signals.models import Signal

logger = logging.getLogger("LeadPulse.Prospects")

STRONG_NAME_SCORE = 50
MIN_NAME_SCORE = 15
MIN_NICKNAME_LENGTH = 3
# A weakly named firm ("Bluebonnet Properties") only counts if its own site is clearly commercial.
WEAK_NAME_MIN_EVIDENCE = 4
SITE_CONCURRENCY = 24
SMALL_FIRM_MAX_AGENTS = 30
LARGE_FIRM_MIN_AGENTS = 75
EMAIL_KIND_POINTS = {"broker": 20, "generic": 10, "person": 10}
EVIDENCE_POINTS_EACH = 4
EVIDENCE_POINTS_MAX = 20
SCORE_MAX = 100

PROSPECT_HEADERS = ["Score", "Firm", "Metro", "County", "Designated broker", "Greeting name", "Agents", "Website",
                    "Email", "Email type", "Phone", "Template", "Why", "TREC licence", "Subject", "Body"]


def _score(name_score: int, agents: int, site: Dict, email_kind: Optional[str]) -> int:
    score = name_score
    score += min(EVIDENCE_POINTS_MAX, EVIDENCE_POINTS_EACH * len(site["evidence"]))
    score += EMAIL_KIND_POINTS.get(email_kind or "", 0)
    if agents <= SMALL_FIRM_MAX_AGENTS:
        score += 10
    elif agents >= LARGE_FIRM_MIN_AGENTS:
        score -= 20
    return max(0, min(SCORE_MAX, score))


def broker_names(full_name: str) -> Tuple[Optional[str], Optional[str], Tuple[str, ...]]:
    """First name, last name and middle names of a TREC designated broker."""
    words = full_name.split()
    first = first_name(full_name)
    last = words[-1].capitalize() if words else None
    middles = tuple(w.capitalize() for w in words[1:-1] if len(w) > 1)
    return first, last, middles


def _greeting_name(broker_first: Optional[str], broker_last: Optional[str], email: Optional[str],
                   kind: Optional[str], firm_name: str = "", middle_names: Sequence[str] = ()) -> Optional[str]:
    if kind in ("broker", "generic"):
        return broker_first
    local = (email or "").split("@")[0]
    if broker_first and local.startswith(broker_first.lower()):
        return broker_first
    if broker_first and len(local) >= MIN_NICKNAME_LENGTH and local.isalpha() and broker_first.lower().startswith(local):
        return local.capitalize()  # matt@ for Matthew
    if broker_first and broker_last and local == (broker_first[0] + broker_last).lower():
        return broker_first  # jdavis@ for Jeffrey Davis
    middle = next((m for m in middle_names if local == m.lower()), None)
    if middle:
        return middle  # brokers who go by their middle name
    # first.last@ where the last name is the broker's or the firm's: greet that person
    parts = re.split(r"[._]", local)
    known_last_names = {w.lower() for w in firm_name.split()} | {(broker_last or "").lower()}
    if len(parts) == 2 and parts[0].isalpha() and len(parts[0]) > 1 and parts[1] in known_last_names:
        return parts[0].capitalize()
    return None


def candidates_from_trec(rows: Iterable[dict], exclude_names: Set[str], min_name_score: int = MIN_NAME_SCORE) -> List[dict]:
    candidates: Dict[str, dict] = {}
    for row in rows:
        name, metro = row.get("full_name") or "", metro_for_county(row.get("county"))
        score, reasons = name_fit(name)
        key = display_name(name).upper()
        if not metro or score < min_name_score or key in exclude_names or key in candidates:
            continue
        candidates[key] = {"row": row, "metro": metro, "name_score": score, "name_reasons": reasons}
    return list(candidates.values())


async def _enrich_one(http: httpx.AsyncClient, candidate: dict, agents: int, semaphore: asyncio.Semaphore,
                      site_finder: Callable) -> Optional[dict]:
    row = candidate["row"]
    if agents >= LARGE_FIRM_MIN_AGENTS:
        return None
    async with semaphore:
        try:
            site = await site_finder(http, row["full_name"])
        except Exception as e:  # isolate each firm: one bad website must not lose a 2,000-firm run
            logger.warning(f"Skipping {row['full_name']}: {type(e).__name__}: {e}")
            return None
    if site is None or site["residential"] or not site.get("texas", True) or site.get("out_of_state_phone"):
        return None
    if candidate["name_score"] < STRONG_NAME_SCORE and (
            "commercial" not in site["evidence"] or len(site["evidence"]) < WEAK_NAME_MIN_EVIDENCE):
        return None
    broker = row.get("related_license_full_name") or ""
    broker_first, broker_last, broker_middles = broker_names(broker)
    email, kind = choose_email(site["emails"], site["domain"], broker_first, broker_last)
    return {
        "score": _score(candidate["name_score"], agents, site, kind),
        "firm": display_name(row["full_name"]),
        "metro": candidate["metro"],
        "county": (row.get("county") or "").title(),
        "broker": broker.title(),
        "greeting_name": _greeting_name(broker_first, broker_last, email, kind, row["full_name"], broker_middles),
        "agents": agents,
        "website": site["url"],
        "domain": site["domain"],
        "email": email,
        "email_kind": kind,
        "phone": site.get("phone"),
        "tenant_rep": site["tenant_rep"],
        "why": "; ".join(candidate["name_reasons"] + [f"site mentions {', '.join(site['evidence'][:5])}"]),
        "licence": row.get("license_number", ""),
    }


async def build_prospects(http: httpx.AsyncClient, exclude_names: Set[str], exclude_domains: Set[str],
                          limit: Optional[int] = None, site_finder: Callable = find_site,
                          min_name_score: int = MIN_NAME_SCORE) -> List[dict]:
    rows = await trec.fetch_brokerages(http)
    candidates = candidates_from_trec(rows, exclude_names, min_name_score)
    if limit:
        candidates = sorted(candidates, key=lambda c: -c["name_score"])[:limit]
    logger.info(f"TREC: {len(rows)} active brokerages in the 5 metros -> {len(candidates)} commercial-looking")
    agents = await trec.fetch_agent_counts(http, [c["row"]["license_number"] for c in candidates])
    semaphore = asyncio.Semaphore(SITE_CONCURRENCY)
    results = await asyncio.gather(*[
        _enrich_one(http, c, agents.get(c["row"]["license_number"], 0), semaphore, site_finder) for c in candidates
    ])
    prospects = [p for p in results if p and p["domain"] not in exclude_domains]
    unique: Dict[str, dict] = {}
    for prospect in sorted(prospects, key=lambda p: -p["score"]):
        unique.setdefault(prospect["domain"], prospect)
    return drop_shared_emails(list(unique.values()))


def drop_shared_emails(prospects: List[dict]) -> List[dict]:
    """An address listed by several firms belongs to a vendor or web developer, not the broker."""
    counts: Dict[str, int] = {}
    for p in prospects:
        if p["email"]:
            counts[p["email"]] = counts.get(p["email"], 0) + 1
    return [{**p, "email": None} if p["email"] and counts[p["email"]] > 1 else p for p in prospects]


# Quiet markets get two weeks of signals so each email still has real examples to quote.
BUSY_WEEK_MIN_SIGNALS = 8
SHORT_WINDOW_DAYS = 7
LONG_WINDOW_DAYS = 14


def choose_window(weekly_count: int, weekly_usable: int) -> int:
    if weekly_count >= BUSY_WEEK_MIN_SIGNALS and weekly_usable >= EXAMPLES_PER_EMAIL:
        return SHORT_WINDOW_DAYS
    return LONG_WINDOW_DAYS


def attach_emails(prospects: List[dict], feeds: Dict[str, Tuple[List[Signal], int]], today: date) -> List[dict]:
    """Adds subject and body to each prospect with an email, using that metro's signals and window in days."""
    written = []
    for prospect in prospects:
        signals, days = feeds.get(prospect["metro"], ([], SHORT_WINDOW_DAYS))
        examples = pick_examples(signals, today, prefer_expansions=prospect["tenant_rep"])
        if not prospect["email"] or len(examples) < 2:
            written.append({**prospect, "template": "", "subject": "", "body": ""})
            continue
        email = build_email(METRO_BY_NAME[prospect["metro"]], len(signals), days, examples,
                            prospect["greeting_name"], prospect["tenant_rep"])
        written.append({**prospect, "template": "B: tenant rep" if prospect["tenant_rep"] else "A: leasing", **email})
    return written


def read_prospects_csv(path: Path) -> List[dict]:
    """Reads a list written by write_prospects_csv back into prospect dicts."""
    def plain(value: str) -> str:
        return value[1:] if value.startswith("'") else value
    with open(path, newline="", encoding="utf-8") as f:
        return [{
            "score": int(row["Score"] or 0), "firm": plain(row["Firm"]), "metro": row["Metro"], "county": row["County"],
            "broker": row["Designated broker"], "greeting_name": row["Greeting name"] or None,
            "agents": int(row["Agents"] or 0), "website": row["Website"], "email": row["Email"] or None,
            "email_kind": row["Email type"] or None, "phone": row["Phone"] or None,
            "tenant_rep": row["Template"].startswith("B"), "why": row["Why"], "licence": row["TREC licence"],
        } for row in csv.DictReader(f)]


def refresh_prospects(prospects: List[dict], exclude_names: Set[str], exclude_domains: Set[str],
                      feeds: Dict[str, Tuple[List[Signal], int]], today: date) -> List[dict]:
    """Drops excluded firms, recomputes greetings and rewrites every email from the latest signals."""
    kept = []
    for prospect in prospects:
        domain = (urlparse(prospect["website"]).hostname or "").removeprefix("www.")
        if display_name(prospect["firm"]).upper() in exclude_names or domain in exclude_domains:
            continue
        first, last, middles = broker_names(prospect["broker"])
        greeting = _greeting_name(first, last, prospect["email"], prospect["email_kind"], prospect["firm"], middles)
        kept.append({**prospect, "greeting_name": greeting})
    return attach_emails(kept, feeds, today)


def write_prospects_csv(prospects: List[dict], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(PROSPECT_HEADERS)
        for p in prospects:
            writer.writerow([csv_safe(v) for v in [
                p["score"], p["firm"], p["metro"], p["county"], p["broker"], p["greeting_name"] or "", p["agents"],
                p["website"], p["email"] or "", p["email_kind"] or "", p.get("phone") or "", p.get("template", ""), p["why"], p["licence"],
                p.get("subject", ""), p.get("body", ""),
            ]])
    return path
