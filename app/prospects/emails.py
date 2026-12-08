"""Writes each prospect's first email, quoting this week's real signals from their metro."""
import re
from datetime import date
from typing import Dict, List, Optional

from app.prospects.metros import ALL_CITY_NAMES, Metro
from app.signals.models import Signal

FOOTER = """Shaurya
LeadPulse
2400 N Henderson Ave Ste B #1154, Dallas, TX 75206
Reply "no" and I won't email again."""
MONDAY_LINE = "It lands in your Google Sheet or Slack every Monday morning, so nobody on your team has to go looking for it."
EXAMPLES_PER_EMAIL = 3
MAX_EXPANSION_NUMBER = 10
STOREFRONT_FIRST = ("Restaurant", "Bar", "Retail store", "Salon / personal care", "Fitness studio",
                    "Entertainment venue", "Hotel / lodging", "Grocery / specialty food", "Health and beauty store",
                    "Medical / health clinic", "Bar / restaurant (mixed beverage)", "Bar / restaurant (wine and beer)")
# Legal-entity names ("JGGR Ventures") mean nothing to a reader; quote recognisable businesses.
ENTITY_WORDS = {"VENTURES", "HOLDINGS", "ENTERPRISES", "INVESTMENTS", "MANAGEMENT", "PARTNERS", "GROUP",
                "CAPITAL", "ACQUISITION", "OPERATING", "CORPORATION", "SERVICES", "SOLUTIONS",
                "LLC", "INC", "DBA", "LTD", "LP", "CORP", "PLLC"}
# Charities and clubs are not tenants a broker can lease to.
# Fireworks stands open for two weeks a year; they never sign a lease.
SEASONAL_WORDS = {"FIREWORKS", "FIREWORK", "PUMPKIN", "PUMPKINS"}
CITY_WORDS = {word for city in ALL_CITY_NAMES for word in city.upper().split()}
MIN_NAME_WORD_LENGTH = 3
NONPROFIT_WORDS = {"CHAPTER", "VETERANS", "CHURCH", "MINISTRIES", "MINISTRY", "ASSOCIATION", "FOUNDATION", "LODGE", "POST"}
ORDINALS = {2: "second", 3: "third", 4: "fourth", 5: "fifth", 6: "sixth", 7: "seventh", 8: "eighth", 9: "ninth", 10: "tenth"}


def _day(d: date) -> str:
    return f"{d:%B} {d.day}"


def _describe(signal: Signal, today: date) -> str:
    where = f"{signal.business_name} at {signal.address}"
    if signal.is_expansion and signal.location_number in ORDINALS:
        return f"{where}, their {ORDINALS[signal.location_number]} registered location."
    if signal.opens_on and signal.opens_on > today:
        return f"{where}, opening {_day(signal.opens_on)}."
    if signal.signal_type == "liquor_license_application":
        return f"{where}, which applied for a liquor licence on {_day(signal.signal_date)}."
    if signal.opens_on:
        return f"{where}, open since {_day(signal.opens_on)}."
    return f"{where}."


def _says_who(name: str, address: str) -> bool:
    """False for names like "Plano" or "Barnard" (at Barnard Dr): a branch label, not a business a reader knows."""
    address_words = set(re.findall(r"[A-Z0-9]+", address.upper()))
    return any(len(word) >= MIN_NAME_WORD_LENGTH and word not in CITY_WORDS and word not in address_words
               for word in re.findall(r"[A-Z0-9']+", name.upper()))


def _usable(signal: Signal) -> bool:
    if any(r.endswith("ownership change") or "ownership change" in r for r in signal.reasons):
        return False
    if signal.is_expansion and (signal.location_number or 0) > MAX_EXPANSION_NUMBER:
        return False
    words = set(re.findall(r"[A-Z0-9]+", signal.business_name.upper()))
    if (ENTITY_WORDS | NONPROFIT_WORDS | SEASONAL_WORDS) & words or "#" in signal.business_name:
        return False
    if not _says_who(signal.business_name, signal.address):
        return False
    return signal.category in STOREFRONT_FIRST and len(signal.address) <= 45


def pick_examples(signals: List[Signal], today: date, prefer_expansions: bool) -> List[str]:
    usable = [s for s in signals if _usable(s)]
    ranked = sorted(usable, key=lambda s: (
        not (s.is_expansion if prefer_expansions else bool(s.opens_on and s.opens_on > today)),
        -s.score,
    ))
    picked, names = [], set()
    for signal in ranked:
        if signal.business_name not in names:
            picked.append(_describe(signal, today))
            names.add(signal.business_name)
        if len(picked) == EXAMPLES_PER_EMAIL:
            break
    return picked


def _period(days: int) -> str:
    return "last week" if days <= 7 else "in the last two weeks"


def build_email(metro: Metro, signal_count: int, days: int, examples: List[str], greeting_name: Optional[str],
                tenant_rep: bool) -> Dict[str, str]:
    greeting = f"Hi {greeting_name}," if greeting_name else "Hi there,"
    example_block = "\n".join(examples)
    place = metro.place[:1].upper() + metro.place[1:]
    period = _period(days)
    if tenant_rep:
        subject = f"{metro.adjective} businesses opening new locations this month"
        body = f"""{greeting}

Texas publishes every new sales tax permit and liquor licence application. I filter out home businesses, online sellers and mailbox addresses, then rank what's left. {place} had {signal_count} {period}, including:

{example_block}

Most of these have this space sorted. The list shows you who's growing, so you can get to know them before they start looking for the next one.

I can send you the full list each week. {MONDAY_LINE} Want this week's full list free, and next Monday's, to see if it's worth keeping?

{FOOTER}"""
    else:
        subject = f"{signal_count} businesses opened or filed for new {metro.adjective} locations {period}"
        body = f"""{greeting}

Texas publishes every new sales tax permit and liquor licence application. I filter out home businesses, online sellers and mailbox addresses, and keep the ones moving into a real storefront or office. {place} had {signal_count} {period}, including:

{example_block}

These are tenants signing leases right now, so they're worth a call about your other space.

I can send you the full list each week, filtered to your submarkets. {MONDAY_LINE} Want this week's full list free, and next Monday's, to see if it's useful?

{FOOTER}"""
    return {"subject": subject, "body": body}
