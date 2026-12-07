"""
Command line:
  python -m app.prospects build                              # full prospect list + first emails
  python -m app.prospects build --exclude-file sent.txt      # skip firms already contacted (names or domains)
  python -m app.prospects build --strict                     # only firms with a clearly commercial name
"""
import argparse
import asyncio
import sys
from pathlib import Path
from typing import Set, Tuple

import httpx

from app.config import settings
from app.prospects.build import (LONG_WINDOW_DAYS, MIN_NAME_SCORE, SHORT_WINDOW_DAYS, STRONG_NAME_SCORE, attach_emails,
                                 build_prospects, choose_window, write_prospects_csv)
from app.prospects.emails import pick_examples
from app.prospects.metros import METROS
from app.signals.classify import display_name
from app.signals.feed import build_feed, local_today
from app.signals.sources import SourceError
from app.signals.store import SignalStore

DEFAULT_OUT_DIR = settings.DATA_DIR / "prospects"
CONNECTION_LIMIT = 20
FEED_MIN_SCORE = 55


def _read_excludes(path: Path) -> Tuple[Set[str], Set[str]]:
    """One firm name or domain per line."""
    names, domains = set(), set()
    if path:
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            entry = line.strip()
            if not entry or entry.startswith("#"):
                continue
            if "." in entry and " " not in entry:
                domains.add(entry.lower().removeprefix("www."))
            else:
                names.add(display_name(entry).upper())
    return names, domains


async def _metro_feeds(http: httpx.AsyncClient, store: SignalStore, today):
    """Each metro's signals: one week if busy enough, otherwise two."""
    feeds = {}
    for metro in METROS:
        week = await build_feed(list(metro.cities), SHORT_WINDOW_DAYS, FEED_MIN_SCORE, store, http)
        usable = len(pick_examples(week, today, prefer_expansions=False))
        days = choose_window(len(week), usable)
        signals = week if days == SHORT_WINDOW_DAYS else await build_feed(
            list(metro.cities), LONG_WINDOW_DAYS, FEED_MIN_SCORE, store, http)
        feeds[metro.name] = (signals, days)
    return feeds


async def _build(out_dir: Path, exclude_file: Path, limit: int, strict: bool) -> int:
    names, domains = _read_excludes(exclude_file)
    today = local_today()
    limits = httpx.Limits(max_connections=CONNECTION_LIMIT)
    async with httpx.AsyncClient(limits=limits) as http:
        prospects = await build_prospects(http, names, domains, limit=limit,
                                          min_name_score=STRONG_NAME_SCORE if strict else MIN_NAME_SCORE)
        feeds = await _metro_feeds(http, SignalStore(), today)
    rows = attach_emails(prospects, feeds, today)
    path = write_prospects_csv(rows, out_dir / f"prospects-{today.isoformat()}.csv")
    ready = [r for r in rows if r["body"]]
    print(f"{len(rows)} commercial brokerages with a website; {len(ready)} with an email and a written first email")
    for metro in METROS:
        signals, days = feeds[metro.name]
        print(f"  {metro.name}: {sum(1 for r in ready if r['metro'] == metro.name)} ready "
              f"({len(signals)} signals in {days} days)")
    print(f"-> {path}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.prospects", description="Texas commercial broker prospect list")
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build", help="Build the prospect list and first emails")
    b.add_argument("--out", type=Path, default=DEFAULT_OUT_DIR)
    b.add_argument("--exclude-file", type=Path, default=None, help="Firm names or domains already contacted, one per line")
    b.add_argument("--limit", type=int, default=None, help="Only check the N most commercial-looking firms")
    b.add_argument("--strict", action="store_true", help="Only firms with a clearly commercial name (faster, fewer)")
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_build(args.out, args.exclude_file, args.limit, args.strict))
    except (SourceError, OSError, ValueError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
