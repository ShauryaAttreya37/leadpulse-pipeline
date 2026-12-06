"""Builds a scored feed for a market and delivers it to one client."""
import asyncio
import logging
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import httpx

from app.config import settings
from app.signals import sources
from app.signals.classify import drop_virtual_offices, flag_acquisitions, permit_to_signal, tabc_rows_to_signals
from app.signals.clients import ClientConfig
from app.signals.delivery import build_slack_digest, push_to_sheet, send_slack_digest, write_csv
from app.signals.models import Signal
from app.signals.store import SignalStore

logger = logging.getLogger("LeadPulse.Signals.Feed")


def local_today() -> date:
    return datetime.now(ZoneInfo(settings.SIGNALS_TIMEZONE)).date()


def _matches(signal: Signal, min_score: int, zip_prefixes: List[str], categories: List[str]) -> bool:
    if signal.score < min_score:
        return False
    if zip_prefixes and not any((signal.zip_code or "").startswith(p) for p in zip_prefixes):
        return False
    return not categories or signal.category in categories


async def build_feed(
    cities: List[str], days: int, min_score: int, store: SignalStore, http: httpx.AsyncClient,
    today: Optional[date] = None, zip_prefixes: Optional[List[str]] = None, categories: Optional[List[str]] = None,
) -> List[Signal]:
    """Fetches both sources for the window, scores, filters and stores. Highest score first."""
    today = today or local_today()
    since = today - timedelta(days=days)
    permit_rows, tabc_rows = await asyncio.gather(
        sources.fetch_sales_tax_permits(http, cities, since),
        sources.fetch_tabc_applications(http, cities, since),
    )
    signals = [s for s in (permit_to_signal(row, today) for row in permit_rows) if s]
    signals = flag_acquisitions(drop_virtual_offices(signals)) + tabc_rows_to_signals(tabc_rows, today)
    logger.info(f"{cities}: {len(permit_rows)} permits + {len(tabc_rows)} TABC rows -> {len(signals)} signals")

    kept = [s for s in signals if _matches(s, min_score, zip_prefixes or [], categories or [])]
    kept.sort(key=lambda s: (-s.score, s.signal_date))
    return await asyncio.to_thread(store.upsert, kept)


def _sheet_url(sheet_id: Optional[str]) -> Optional[str]:
    return f"https://docs.google.com/spreadsheets/d/{sheet_id}" if sheet_id else None


async def run_client(
    client: ClientConfig, store: SignalStore, http: httpx.AsyncClient, out_dir: Path, today: Optional[date] = None,
) -> Dict[str, Any]:
    """
    Delivers one client's weekly feed. The sheet gets every signal in the window (upserted),
    Slack gets only signals this client has not been sent before.
    """
    today = today or local_today()
    feed = await build_feed(client.cities, client.days, client.min_score, store, http, today,
                            client.zip_prefixes, client.categories)
    new = await asyncio.to_thread(store.undelivered, client.id, feed)

    csv_path = write_csv(feed, Path(out_dir) / f"{client.id}-{today.isoformat()}.csv")
    sheets = await push_to_sheet(client.sheet_id, feed)
    slack = {"status": "skipped"}
    if new:
        slack = await send_slack_digest(http, client.slack_webhook_url,
                                        build_slack_digest(client.name, new, _sheet_url(client.sheet_id)))
    if slack["status"] == "delivered":
        await asyncio.to_thread(store.mark_delivered, client.id, [s.key for s in new])

    return {
        "client": client.id,
        "total": len(feed),
        "new": len(new),
        "csv": csv_path.name,
        "sheets": sheets["status"],
        "slack": slack["status"],
        "errors": [r["error"] for r in (sheets, slack) if r.get("error")],
    }
