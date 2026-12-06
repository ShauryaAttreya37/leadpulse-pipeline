"""
Command line:
  python -m app.signals sample --city Austin --days 7          # outreach sample CSV for a market
  python -m app.signals run --client acme                      # deliver one client's weekly feed
  python -m app.signals run --all                              # deliver every active client
"""
import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import List

import httpx

from app.config import settings
from app.signals.clients import load_clients
from app.signals.delivery import write_csv
from app.signals.feed import build_feed, local_today, run_client
from app.signals.sources import SourceError
from app.signals.store import SignalStore

DEFAULT_OUT_DIR = Path("samples")
SUMMARY_ROWS = 15


def _print_summary(signals) -> None:
    for s in signals[:SUMMARY_ROWS]:
        print(f"{s.score:>3}  {s.business_name[:34]:<34}  {s.category[:28]:<28}  {s.address[:34]}")
    if len(signals) > SUMMARY_ROWS:
        print(f"... and {len(signals) - SUMMARY_ROWS} more")


async def _sample(cities: List[str], days: int, min_score: int, out_dir: Path) -> int:
    async with httpx.AsyncClient() as http:
        feed = await build_feed(cities, days, min_score, SignalStore(), http)
    slug = "-".join(c.lower().replace(" ", "_") for c in cities)
    path = write_csv(feed, out_dir / f"sample-{slug}-{local_today().isoformat()}.csv")
    _print_summary(feed)
    print(f"\n{len(feed)} signals in the last {days} days -> {path}")
    return 0


async def _run(client_id: str, run_all: bool, out_dir: Path) -> int:
    clients = [c for c in load_clients(settings.SIGNALS_CLIENTS_FILE) if c.active]
    if not run_all:
        clients = [c for c in clients if c.id == client_id]
        if not clients:
            print(f"No active client with id '{client_id}'", file=sys.stderr)
            return 2
    store, exit_code = SignalStore(), 0
    async with httpx.AsyncClient() as http:
        for client in clients:
            try:
                result = await run_client(client, store, http, out_dir)
            except Exception as e:  # one client's failure must not stop the others' deliveries
                result = {"client": client.id, "error": f"{type(e).__name__}: {e}"}
            exit_code = 1 if result.get("error") or result.get("errors") else exit_code
            print(json.dumps(result))
    return exit_code


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.signals", description="Texas expansion signals feed")
    sub = parser.add_subparsers(dest="command", required=True)

    sample = sub.add_parser("sample", help="Build a sample CSV for one or more cities")
    sample.add_argument("--city", action="append", required=True, help="Repeat for several cities")
    sample.add_argument("--days", type=int, default=7)
    sample.add_argument("--min-score", type=int, default=55)
    sample.add_argument("--out", type=Path, default=DEFAULT_OUT_DIR)

    run = sub.add_parser("run", help="Deliver feeds to clients listed in clients.json")
    target = run.add_mutually_exclusive_group(required=True)
    target.add_argument("--client")
    target.add_argument("--all", action="store_true")
    run.add_argument("--out", type=Path, default=settings.DATA_DIR / "deliveries")

    args = parser.parse_args(argv)
    try:
        if args.command == "sample":
            return asyncio.run(_sample(args.city, args.days, args.min_score, args.out))
        return asyncio.run(_run(args.client, args.all, args.out))
    except (ValueError, SourceError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
