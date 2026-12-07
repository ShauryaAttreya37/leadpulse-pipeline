"""Finds a brokerage's website from its name and pulls contact emails and commercial evidence from it."""
import asyncio
import html as html_lib
import logging
import re
import socket
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import httpx

from app.prospects.classify import _words, domain_candidates, exact_domains
from app.prospects.metros import ALL_CITY_NAMES

logger = logging.getLogger("LeadPulse.Prospects.Enrich")

REQUEST_TIMEOUT_SECONDS = 8.0
MAX_EXTRA_PAGES = 3
USER_AGENT = "Mozilla/5.0 (compatible; LeadPulse prospect check; +https://github.com/ShauryaAttreya37/leadpulse-pipeline)"

EMAIL_PATTERN = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,24}")
CFEMAIL_PATTERN = re.compile(r'data-cfemail="([0-9a-fA-F]+)"')
MAILTO_PATTERN = re.compile(r'mailto:([^"\'?>\s]+)', re.IGNORECASE)
LINK_PATTERN = re.compile(r'href="([^"#]+)"', re.IGNORECASE)
CONTACT_LINK_PATTERN = re.compile(r"contact|about|team|people|agents|staff", re.IGNORECASE)
TAG_PATTERN = re.compile(r"<[^>]+>")

FILE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js")
PLATFORM_DOMAINS = ("sentry.io", "example.com", "wixpress.com", "godaddy.com", "squarespace.com", "domain.com",
                    "email.com", "sentry-next.wixpress.com", "yoursite.com", "website.com")
MAIL_PROVIDERS = ("gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "icloud.com", "aol.com", "att.net", "sbcglobal.net")
BLOCKED_INBOXES = ("accounting", "billing", "careers", "jobs", "hr", "noreply", "no-reply", "donotreply", "webmaster",
                   "privacy", "reservations", "orders", "payments", "ar", "ap", "invoices", "media", "press")
REAL_ESTATE_WORDS = ("real estate", "realty", "broker", "commercial property", "for lease", "leasing")
MIN_REDIRECT_WORD = 4
# A redirect may add a few letters ("anderson-senn"), not a whole new business line ("roofing").
MAX_REDIRECT_EXTRA_CHARS = 4
FRANCHISE_DOMAIN_MARKERS = ("svn", "kwcommercial", "cbre", "coldwell", "remax", "naiglobal", "marcusmillichap")
TEXAS_MARKERS = ("texas", " tx ", " tx,", ", tx") + ALL_CITY_NAMES
GENERIC_INBOXES = ("info", "contact", "office", "hello", "admin", "team", "leasing", "sales", "inquiries", "inquiry",
                   "mail", "brokerage", "listings", "support")
PARKED_MARKERS = ("is for sale", "buy this domain", "domain is parked", "parked free", "this domain may be for sale",
                  "hugedomains", "dan.com", "sedo", "afternic", "domain for sale")
GENERIC_NAME_WORDS = {"COMMERCIAL", "REAL", "ESTATE", "REALTY", "GROUP", "PARTNERS", "PROPERTIES", "ADVISORS",
                      "ADVISORY", "CAPITAL", "INVESTMENTS", "INVESTMENT", "SERVICES", "TEXAS", "TX", "CRE", "LLC",
                      "INC", "THE", "AND", "OF", "CO", "COMPANY", "RETAIL", "OFFICE", "INDUSTRIAL", "LAND",
                      "DALLAS", "HOUSTON", "AUSTIN", "SAN", "ANTONIO", "FORT", "WORTH", "NORTH", "SOUTH", "CENTRAL",
                      "SPACE", "SPACES", "SOLUTIONS", "BROKERS", "BROKERAGE", "DEVELOPMENT", "MANAGEMENT", "LEASING",
                      "TENANT", "LONE", "STAR", "FIRST", "AMERICAN", "UNITED", "PREMIER", "WEST", "EAST", "METRO"}
ACCEPTED_TLDS = (".com", ".net", ".org", ".us", ".co", ".biz", ".pro", ".realty", ".properties", ".land", ".group")

COMMERCIAL_TERMS = ("tenant", "landlord", "leasing", "lease", "retail", "office", "industrial", "warehouse",
                    "investment sales", "site selection", "net lease", "commercial")
TENANT_REP_TERMS = ("tenant rep", "tenant representation", "represent tenants", "tenant advisory", "site selection")
RESIDENTIAL_SITE_TERMS = ("dream home", "homes for sale", "search homes", "home buyers", "buy a home", "sell your home",
                          "first-time buyer", "first time buyer")


TEL_LINK_PATTERN = re.compile(r'href="tel:([^"]+)"', re.IGNORECASE)
PHONE_TEXT_PATTERN = re.compile(r"(fax[:\s]*)?\(?\b([2-9]\d{2})\)?[\s.-]*(\d{3})[\s.-]*(\d{4})\b", re.IGNORECASE)
MAX_PHONES = 3
TEXAS_AREA_CODES = {"210", "214", "254", "281", "325", "346", "361", "409", "430", "432", "469", "512", "682", "713",
                    "726", "737", "806", "817", "830", "832", "903", "915", "936", "940", "945", "956", "972", "979"}
TOLL_FREE_AREA_CODES = {"800", "833", "844", "855", "866", "877", "888"}


def _format_phone(digits: str) -> Optional[str]:
    digits = digits[-10:] if len(digits) == 11 and digits.startswith("1") else digits
    if len(digits) != 10 or digits[0] in "01" or len(set(digits)) == 1:
        return None
    return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}"


def extract_phones(page: str) -> List[str]:
    """US phone numbers from tel: links first, then page text, skipping fax lines."""
    found: List[str] = []
    for raw in TEL_LINK_PATTERN.findall(page):
        phone = _format_phone(re.sub(r"\D", "", raw))
        if phone and phone not in found:
            found.append(phone)
    for match in PHONE_TEXT_PATTERN.finditer(html_lib.unescape(TAG_PATTERN.sub(" ", page))):
        if match.group(1):
            continue
        phone = _format_phone(match.group(2) + match.group(3) + match.group(4))
        if phone and phone not in found:
            found.append(phone)
    return found[:MAX_PHONES]


def is_out_of_state_phone(phone: Optional[str]) -> bool:
    """True for a number whose area code is neither Texan nor toll-free: a sign the site belongs to another firm."""
    if not phone:
        return False
    area = phone[1:4]
    return area not in TEXAS_AREA_CODES and area not in TOLL_FREE_AREA_CODES


def no_texas_phone(phones: List[str]) -> bool:
    """True when the site lists an out-of-state office and no Texas number at all."""
    return (any(is_out_of_state_phone(p) for p in phones)
            and not any(p[1:4] in TEXAS_AREA_CODES for p in phones))


def _best_phone(phones: List[str]) -> Optional[str]:
    return next((p for p in phones if p[1:4] in TEXAS_AREA_CODES),
                next((p for p in phones if not is_out_of_state_phone(p)), phones[0] if phones else None))


def _decode_cfemail(encoded: str) -> str:
    key = int(encoded[:2], 16)
    return "".join(chr(int(encoded[i:i + 2], 16) ^ key) for i in range(2, len(encoded), 2))


def _valid(email: str) -> bool:
    email = email.lower()
    domain = email.rsplit("@", 1)[-1]
    return (bool(EMAIL_PATTERN.fullmatch(email)) and not email.endswith(FILE_SUFFIXES)
            and not any(domain == p or domain.endswith("." + p) for p in PLATFORM_DOMAINS))


def extract_emails(page: str) -> List[str]:
    found: List[str] = []
    candidates = [_decode_cfemail(e) for e in CFEMAIL_PATTERN.findall(page)]
    candidates += [html_lib.unescape(m) for m in MAILTO_PATTERN.findall(page)]
    candidates += EMAIL_PATTERN.findall(html_lib.unescape(TAG_PATTERN.sub(" ", page)))
    for email in candidates:
        email = email.strip().strip(".").lower()
        if _valid(email) and email not in found:
            found.append(email)
    return found


def choose_email(emails: List[str], domain: str, broker_first_name: Optional[str],
                 broker_last_name: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
    """Best address to write to and its kind: broker, generic or person."""
    usable = [e for e in emails if e.split("@")[0] not in BLOCKED_INBOXES]
    own = [e for e in usable if e.endswith("@" + domain)]
    first, last = (broker_first_name or "").lower(), (broker_last_name or "").lower()
    for email in own:
        local = email.split("@")[0]
        if first and (local == first or local.startswith(first + ".") or local.startswith(first)):
            return email, "broker"
    for email in own:
        if email.split("@")[0] in GENERIC_INBOXES:
            return email, "generic"
    if own:
        return own[0], "person"
    # A Gmail/Yahoo address on the site is often an agent's or the web developer's: only take the broker's own.
    for email in usable:
        local = email.split("@")[0]
        if email.rsplit("@", 1)[-1] in MAIL_PROVIDERS and any(n and len(n) >= 3 and n in local for n in (first, last)):
            return email, "broker"
    return None, None


def _text(page: str) -> str:
    return re.sub(r"\s+", " ", html_lib.unescape(TAG_PATTERN.sub(" ", page))).lower()


def looks_like_firm_site(page: str, firm_name: str) -> bool:
    """True when the page names the firm and is not a parked domain."""
    text = _text(page)
    if any(marker in text for marker in PARKED_MARKERS) or not any(w in text for w in REAL_ESTATE_WORDS):
        return False
    words = [w for w in _words(firm_name) if w not in {"LLC", "INC", "L", "C", "LP", "LTD", "CORP"}]
    distinctive = [w for w in words if w not in GENERIC_NAME_WORDS and len(w) > 2]
    if distinctive:
        return any(re.search(rf"\b{re.escape(w.lower())}\b", text) for w in distinctive)
    # Every word is common ("Office Space Advisors"): the whole name has to appear.
    phrase = " ".join(w.lower() for w in words if w != "AND")
    return len(words) >= 2 and phrase in re.sub(r"\band\b|&", " ", text).replace("  ", " ")


def _names_firm(page: str, firm_name: str) -> bool:
    """A shortened domain (goldcre.com for Gold Properties) could be another firm: the page must say the name."""
    words = [w.lower() for w in _words(firm_name) if w not in {"LLC", "INC", "LP", "LTD", "CORP", "AND", "THE"}]
    text = re.sub(r"\band\b|&", " ", _text(page))
    return len(words) >= 2 and " ".join(words[:2]) in re.sub(r"\s+", " ", text)


def _same_firm_domain(candidate: str, final: str, firm_name: str) -> bool:
    """A redirect is fine to www, or to another domain that still carries the firm's distinctive name."""
    if not final.endswith(ACCEPTED_TLDS):
        return False
    if final == candidate:
        return True
    base = final.rsplit(".", 1)[0].replace("-", "")
    if any(marker in base for marker in FRANCHISE_DOMAIN_MARKERS):
        return False
    words = [w.lower() for w in _words(firm_name) if w not in GENERIC_NAME_WORDS and len(w) >= MIN_REDIRECT_WORD]
    hits = sum(1 for w in words if w in base)
    return bool(words) and hits == len(words) and len(base) <= len("".join(words)) + MAX_REDIRECT_EXTRA_CHARS


def site_evidence(page: str) -> Tuple[List[str], bool, bool]:
    """(commercial terms found, mentions tenant rep, reads like a residential site)."""
    text = _text(page)
    evidence = [term for term in COMMERCIAL_TERMS if term in text]
    tenant_rep = any(term in text for term in TENANT_REP_TERMS) or "represent tenants" in text
    residential = sum(term in text for term in RESIDENTIAL_SITE_TERMS) >= 2 and len(evidence) < 3
    return evidence, tenant_rep, residential


def _resolves(host: str) -> bool:
    try:
        socket.getaddrinfo(host, 443)
        return True
    except OSError:
        return False


async def _get(http: httpx.AsyncClient, url: str) -> Optional[httpx.Response]:
    try:
        response = await http.get(url, timeout=REQUEST_TIMEOUT_SECONDS, follow_redirects=True,
                                  headers={"User-Agent": USER_AGENT})
    except (httpx.HTTPError, OSError, ValueError, UnicodeError) as e:
        # One misbehaving website (TLS errors, bad redirects, broken encodings) must never stop a 2,000-firm run.
        logger.debug(f"Skipping {url}: {type(e).__name__}")
        return None
    content_type = response.headers.get("content-type", "text/html")
    if response.status_code != 200 or not ("html" in content_type or content_type.startswith("text/")):
        return None
    return response


def _contact_links(page: str, base_url: str, domain: str) -> List[str]:
    links: List[str] = []
    for href in LINK_PATTERN.findall(page):
        url = urljoin(base_url, href)
        host = (urlparse(url).hostname or "").removeprefix("www.")
        if host == domain and CONTACT_LINK_PATTERN.search(urlparse(url).path) and url not in links:
            links.append(url)
    return links[:MAX_EXTRA_PAGES]


async def find_site(http: httpx.AsyncClient, firm_name: str,
                    resolve: Callable[[str], bool] = _resolves) -> Optional[Dict]:
    """Tries likely domains for the firm; returns the first that is clearly the firm's site, with its emails."""
    exact = exact_domains(firm_name)
    for domain in domain_candidates(firm_name):
        if not await asyncio.to_thread(resolve, domain):
            continue
        response = await _get(http, f"https://{domain}/")
        if response is None or not looks_like_firm_site(response.text, firm_name):
            continue
        if domain not in exact and not _names_firm(response.text, firm_name):
            continue
        final_domain = (response.url.host or domain).removeprefix("www.")
        if not _same_firm_domain(domain, final_domain, firm_name):
            continue
        pages = [response.text]
        for link in _contact_links(response.text, str(response.url), final_domain):
            extra = await _get(http, link)
            if extra is not None:
                pages.append(extra.text)
        combined = "\n".join(pages)
        evidence, tenant_rep, residential = site_evidence(combined)
        phones = extract_phones(combined)
        return {
            "domain": final_domain,
            "url": str(response.url),
            "emails": extract_emails(combined),
            "phone": _best_phone(phones),
            "out_of_state_phone": no_texas_phone(phones),
            "evidence": evidence,
            "tenant_rep": tenant_rep,
            "residential": residential,
            "texas": any(marker in f" {_text(combined)} " for marker in TEXAS_MARKERS),
        }
    return None
