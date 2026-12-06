import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, List, Optional

from app.config import settings
from app.signals.models import Signal


class SignalStore:
    """Remembers when each signal was first seen and which clients have already received it."""

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path or str(settings.DATA_DIR / "signals.db")
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn, conn:
            conn.execute("""
            CREATE TABLE IF NOT EXISTS signals (
                key TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL
            )""")
            conn.execute("""
            CREATE TABLE IF NOT EXISTS deliveries (
                client_id TEXT NOT NULL,
                key TEXT NOT NULL,
                delivered_at TEXT NOT NULL,
                PRIMARY KEY (client_id, key)
            )""")

    def _connect(self) -> sqlite3.Connection:
        # Default rollback journal, not WAL: CI caches this single file between runs.
        return sqlite3.connect(self.db_path)

    def upsert(self, signals: Iterable[Signal]) -> List[Signal]:
        """Stores signals and returns copies carrying their original first_seen_at."""
        now = datetime.now(timezone.utc).isoformat()
        stored: List[Signal] = []
        with closing(self._connect()) as conn, conn:
            for signal in signals:
                row = conn.execute("SELECT first_seen_at FROM signals WHERE key = ?", (signal.key,)).fetchone()
                first_seen = row[0] if row else now
                updated = signal.model_copy(update={"first_seen_at": first_seen})
                conn.execute(
                    "INSERT INTO signals (key, payload, first_seen_at, last_seen_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET payload = excluded.payload, last_seen_at = excluded.last_seen_at",
                    (signal.key, updated.model_dump_json(), first_seen, now),
                )
                stored.append(updated)
        return stored

    def mark_delivered(self, client_id: str, keys: Iterable[str]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as conn, conn:
            conn.executemany(
                "INSERT OR IGNORE INTO deliveries (client_id, key, delivered_at) VALUES (?, ?, ?)",
                [(client_id, key, now) for key in keys],
            )

    def undelivered(self, client_id: str, signals: List[Signal]) -> List[Signal]:
        with closing(self._connect()) as conn, conn:
            delivered = {row[0] for row in conn.execute("SELECT key FROM deliveries WHERE client_id = ?", (client_id,))}
        return [signal for signal in signals if signal.key not in delivered]
