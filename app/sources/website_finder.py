"""
Finds an operator's own website from its trade name, without a search engine.

Chains, which are the leads brokers care most about, nearly always own brandname.com. For each
trade name we try a few likely .com domains, fetch only the home page, and accept a domain when
the page itself names the brand and is not a parked "domain for sale" page. Phone and email are
then read from that home page (tel:/mailto: links first, then page text).

A miss leaves the fields blank; every row still carries a map link the broker can click.
"""
from __future__ import annotations

import asyncio
import html as html_lib
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence

import httpx

from app.deduper import LeadDeduper
from app.sources.tabc import Location, brand_key

USER_AGENT = "Mozilla/5.0 (compatible; LeadFeedBot/1.0)"
TIMEOUT_SECONDS = 8.0
MAX_PAGE_CHARS = 300_000

# Words too common to identify a business on their own.
GENERIC_TOKENS = {
    "AND", "BAR", "GRILL", "KITCHEN", "RESTAURANT", "CAFE", "FOOD", "FOODS", "MART", "STORE", "SHOP",
    "LOUNGE", "CLUB", "TX", "TEXAS", "OF", "PUB", "MARKET", "EXPRESS", "STATION", "GAS", "FUEL",
    "LIQUOR", "LIQUORS", "WINE", "WINES", "BEER", "TACOS", "TAQUERIA", "PIZZA", "BBQ", "CANTINA",
}
PARKED_MARKERS = (
    "domain is for sale", "buy this domain", "domain may be for sale", "this domain is parked",
    "parked free", "hugedomains", "sedo.com", "dan.com", "afternic", "domain name is for sale",
)
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_TAGS = re.compile(r"<script.*?</script>|<style.*?</style>|<[^>]+>", re.IGNORECASE | re.DOTALL)
_TEL = re.compile(r"href=[\"']tel:([^\"']+)", re.IGNORECASE)
_MAILTO = re.compile(r"href=[\"']mailto:([^\"'?]+)", re.IGNORECASE)
_EMAIL = re.compile(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+")
_PHONE = re.compile(r"\(?\b\d{3}\)?[\s.-]?\d{3}[\s.-]\d{4}\b")
_TEXAS = re.compile(r"\bTEXAS\b|\bTX\b")
_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif", ".css", ".js")


@dataclass
class SiteMatch:
    url: str
    phone: str = ""
    email: str = ""


def _squash(text: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", re.sub(r"['’`]", "", text.upper()))


def candidate_domains(trade_name: str) -> List[str]:
    """Likely .com domains for a trade name; empty when the name is too generic to guess."""
    tokens = brand_key(trade_name).split()
    significant = [t for t in tokens if t not in GENERIC_TOKENS and len(t) >= 3]
    if not significant:
        return []
    candidates = ["".join(tokens), "".join(significant), "".join(tokens) + "tx"]
    if len(tokens) > 2:
        candidates.append("".join(tokens[:2]))
    domains = []
    for name in candidates:
        domain = f"{name.lower()}.com"
        if 4 <= len(name) <= 63 and domain not in domains:
            domains.append(domain)
    return domains[:4]


def page_names_brand(page_html: str, trade_name: str) -> bool:
    lowered = page_html.lower()
    if any(marker in lowered for marker in PARKED_MARKERS):
        return False
    tokens = brand_key(trade_name).split()
    significant = [t for t in tokens if t not in GENERIC_TOKENS and len(t) >= 3]
    if not significant:
        return False
    title_match = _TITLE.search(page_html)
    title = _squash(html_lib.unescape(title_match.group(1))) if title_match else ""
    text = html_lib.unescape(_TAGS.sub(" ", page_html))
    if len(tokens) == 1 and not _TEXAS.search(text.upper()):
        # A one-word name like "Rustic" is too easy to match by accident on someone else's site.
        return False
    body = _squash(text)
    if "".join(tokens) in body:
        return True
    return bool(title) and all(token in title for token in significant)


def extract_contacts(page_html: str, domain: str) -> SiteMatch:
    match = SiteMatch(url="")
    tel = _TEL.search(page_html)
    raw_phone = tel.group(1) if tel else ""
    text = html_lib.unescape(_TAGS.sub(" ", page_html))
    if not raw_phone:
        found = _PHONE.search(text)
        raw_phone = found.group(0) if found else ""
    match.phone = LeadDeduper.normalize_phone(raw_phone) or ""

    emails = [m.strip() for m in _MAILTO.findall(page_html)] + _EMAIL.findall(text)
    emails = [e for e in emails if "@" in e and not e.lower().endswith(_IMAGE_SUFFIXES)]
    own = [e for e in emails if e.lower().split("@")[-1].endswith(domain)]
    match.email = (own or emails or [""])[0].lower()
    return match


async def find_website(client: httpx.AsyncClient, trade_name: str) -> Optional[SiteMatch]:
    for domain in candidate_domains(trade_name):
        try:
            resp = await client.get(f"https://{domain}/")
        except httpx.HTTPError:
            continue
        if resp.status_code != 200 or "html" not in resp.headers.get("content-type", "html"):
            continue
        page = resp.text[:MAX_PAGE_CHARS]
        if not page_names_brand(page, trade_name):
            continue
        final_host = (resp.url.host or domain).removeprefix("www.")
        contacts = extract_contacts(page, final_host)
        contacts.url = f"https://{final_host}/"
        return contacts
    return None


async def enrich_locations(
    locations: Sequence[Location],
    client: Optional[httpx.AsyncClient] = None,
    concurrency: int = 5,
) -> int:
    """Looks each distinct trade name up once and fills website, phone (if blank) and email."""
    own_client = client is None
    if own_client:
        client = httpx.AsyncClient(
            timeout=TIMEOUT_SECONDS, follow_redirects=True, headers={"User-Agent": USER_AGENT}
        )
    semaphore = asyncio.Semaphore(concurrency)
    by_brand: Dict[str, List[Location]] = {}
    for loc in locations:
        by_brand.setdefault(loc.brand_key or loc.trade_name.upper(), []).append(loc)

    async def lookup(group: List[Location]) -> Optional[SiteMatch]:
        async with semaphore:
            try:
                return await find_website(client, group[0].trade_name)
            except Exception:  # one odd site must not stop the batch
                return None

    try:
        groups = list(by_brand.values())
        results = await asyncio.gather(*(lookup(group) for group in groups))
    finally:
        if own_client:
            await client.aclose()

    found = 0
    for group, match in zip(groups, results):
        if not match:
            continue
        for loc in group:
            loc.website = match.url
            loc.phone = loc.phone or match.phone
            loc.email = loc.email or match.email
            found += 1
    return found
