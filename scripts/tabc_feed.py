#!/usr/bin/env python3
"""
TABC new-openings feed: restaurants, bars and stores that applied for a Texas alcohol license
and have not opened yet, one row per location, ranked so multi-location operators come first.

  # 1. Look at the live data first: columns, counties covered, license types, date range
  python scripts/tabc_feed.py --inspect

  # 2. A 30-day sample for one broker's area (writes data/feeds/<label>-<date>.csv)
  python scripts/tabc_feed.py --area dfw --days 30 --label north-texas-sample --find-websites

  # 3. Same, written to its own tab of a Google Sheet you can share view-only
  python scripts/tabc_feed.py --area dfw --days 30 --label north-texas-sample --find-websites --sheet-id <id>

  # 4. Weekly delivery: only locations this label has not been sent before
  python scripts/tabc_feed.py --area dfw --label north-texas-weekly --only-new --find-websites --sheet-id <id>

If the API is unreachable, download the dataset as CSV from data.texas.gov and pass --csv <file>.
"""
import argparse
import asyncio
import os
import re
import sys
from datetime import date, timedelta
from pathlib import Path

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
os.chdir(PROJECT_ROOT)  # .env and relative credential paths resolve from the project root

from app.config import settings  # noqa: E402
from app.sources import tabc  # noqa: E402

FEED_NAME = "tabc"


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--inspect", action="store_true", help="print the live columns and coverage, then stop")
    p.add_argument("--csv", type=Path, help="use a CSV exported from the portal instead of the API")
    p.add_argument("--area", action="append", default=[], choices=sorted(tabc.AREA_PRESETS),
                   help="county preset; repeat to combine (e.g. --area austin --area san-antonio)")
    p.add_argument("--county", action="append", default=[], help="extra county by name; repeatable")
    p.add_argument("--city", action="append", default=[], help="city by name; repeatable")
    p.add_argument("--days", type=int, default=30, help="only filings submitted in the last N days (0 = all)")
    p.add_argument("--venue", choices=["all", "restaurants", "stores"], default="all")
    p.add_argument("--license-types", help="comma-separated license codes to keep, e.g. MB,BG")
    p.add_argument("--label", help="name for this broker/feed: used for the file name, sheet tab and 'already sent' memory")
    p.add_argument("--only-new", action="store_true", help="leave out locations already sent under this label")
    p.add_argument("--find-websites", action="store_true", help="look for each operator's own website, phone and email")
    p.add_argument("--sheet-id", help="Google Sheet ID or URL; the feed goes into a tab named after --label")
    p.add_argument("--out", type=Path, default=Path("data/feeds"), help="folder for the CSV (default data/feeds)")
    p.add_argument("--limit", type=int, default=0, help="keep only the top N rows (0 = all)")
    p.add_argument("--dataset", default=tabc.PENDING_DATASET_ID, help="Socrata dataset ID")
    p.add_argument("--domain", default=tabc.SOCRATA_DOMAIN, help="Socrata portal host")
    p.add_argument("--today", type=date.fromisoformat, default=None, help=argparse.SUPPRESS)
    args = p.parse_args(argv)
    if not args.inspect:
        if not args.label or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _-]{0,59}", args.label):
            p.error("--label is required: letters, digits, spaces, '-' or '_', up to 60 characters")
        if not (args.area or args.county or args.city):
            p.error("choose an area with --area, --county or --city")
    return args


def load_rows(args):
    if args.csv:
        print(f"Reading {args.csv}")
        return tabc.load_csv(args.csv), str(args.csv)
    source = f"https://{args.domain}/resource/{args.dataset}.json"
    print(f"Downloading TABC pending new-license applications from {source}")
    with httpx.Client(timeout=60) as client:
        rows = tabc.fetch_rows(client, args.dataset, args.domain, settings.SOCRATA_APP_TOKEN)
    return rows, source


def open_spreadsheet(sheet_id: str):
    import gspread
    creds = settings.GOOGLE_SERVICE_ACCOUNT_FILE
    if not creds or not Path(creds).is_file():
        raise SystemExit("--sheet-id needs GOOGLE_SERVICE_ACCOUNT_FILE in .env (see README, Google Sheets setup).")
    sheet_id = type(settings).extract_sheet_id(sheet_id)
    return gspread.service_account(filename=creds).open_by_key(sheet_id)


def main(argv=None) -> int:
    args = parse_args(argv)
    try:
        rows, source = load_rows(args)
    except tabc.TabcFeedError as e:
        print(f"ERROR: {e}\nIf the portal is down or blocks you, export the dataset as CSV and use --csv.")
        return 1

    if args.inspect:
        print(tabc.inspect_rows(rows))
        return 0

    today = args.today or date.today()
    since = today - timedelta(days=args.days) if args.days > 0 else None
    counties = tabc.counties_for(args.area, args.county) if (args.area or args.county) else None
    cities = set(args.city) or None
    license_types = {c.strip().upper() for c in args.license_types.split(",")} if args.license_types else None

    try:
        result = tabc.build_feed(rows, counties, cities, since, args.venue, license_types)
    except tabc.TabcFeedError as e:
        print(f"ERROR: {e}")
        return 1

    store = tabc.SeenStore(settings.DATA_DIR / "feeds" / "feeds.db")
    tabc.mark_new(result.selected, store.seen_keys(FEED_NAME, args.label))
    selected = [loc for loc in result.selected if loc.is_new] if args.only_new else result.selected
    if args.limit > 0:
        selected = selected[: args.limit]

    area_text = ", ".join(args.area + args.county + args.city)
    window = f"filed since {since}" if since else "any filing date"
    merged = result.total_filings - result.total_locations
    print(f"\n{result.total_filings} filings in Texas -> {result.total_locations} locations "
          f"({merged} duplicate filing{'' if merged == 1 else 's'} merged)")
    print(f"{area_text}, {window}, venue={args.venue}: {len(result.selected)} locations")
    if args.only_new:
        print(f"Not sent before under '{args.label}': {len(selected)}")
    for warning in result.warnings:
        print(f"WARNING: {warning}")

    if args.find_websites and selected:
        from app.sources.website_finder import enrich_locations
        print(f"Looking for websites ({len({loc.brand_key or loc.trade_name for loc in selected})} distinct names)...")
        found = asyncio.run(enrich_locations(selected))
        print(f"Websites found for {found} of {len(selected)} locations")

    suffix = "-new" if args.only_new else ""
    csv_path = tabc.write_csv(args.out / f"{args.label}-{today:%Y%m%d}{suffix}.csv", selected)
    print(f"Wrote {csv_path}")

    if args.sheet_id:
        try:
            written = tabc.write_sheet_tab(open_spreadsheet(args.sheet_id), args.label, selected)
        except tabc.TabcFeedError as e:
            print(f"ERROR: {e}")
            return 1
        except Exception as e:  # gspread/google-auth raise many unrelated exception types
            print(f"ERROR: Google Sheets write failed: {type(e).__name__}: {e}")
            return 1
        print(f"Google Sheet tab '{args.label}': {written} rows written")

    # Only remember what was actually delivered, so a failed run doesn't hide rows next time.
    store.remember(FEED_NAME, args.label, [loc.key for loc in selected])

    multi = [loc for loc in selected if loc.related]
    print(f"\n{len(multi)} of {len(selected)} rows belong to operators with other pending Texas locations.")
    if selected:
        print("Top 10:")
    for loc in selected[:10]:
        print(f"  {loc.trade_name[:34]:<34} {loc.city[:16]:<16} filed {loc.first_filed or '?'}  "
              f"same owner +{loc.other_same_owner}  same name +{loc.other_same_name}  {loc.website}")
    print(f"\nSource: {source}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
