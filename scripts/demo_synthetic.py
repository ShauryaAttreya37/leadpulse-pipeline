#!/usr/bin/env python3
"""
Recorded-demo driver: pushes clearly labelled SYNTHETIC leads through the real LeadPulse API
into a real Google Sheet and a real Slack channel, twice, to show deduplication and upserts.

Requires .env with API_KEY, GOOGLE_SERVICE_ACCOUNT_FILE, GOOGLE_SHEET_ID and SLACK_WEBHOOK_URL.
Refuses to run if Sheets or Slack is not configured, so the recording can't silently fall back.

  python scripts/demo_synthetic.py --reset-sheet
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
os.chdir(PROJECT_ROOT)  # .env and relative credential paths resolve from the project root

DATASET = PROJECT_ROOT / "demo" / "synthetic_leads.json"
DEMO_DATA_DIR = PROJECT_ROOT / "data" / "demo"
PORT = 8765
BASE_URL = f"http://127.0.0.1:{PORT}"
SYNTHETIC_PREFIX = "[SYNTHETIC]"
STEP_PAUSE_SECONDS = float(os.environ.get("DEMO_STEP_PAUSE", "2.0"))  # paced for a 60-90s recording

BOLD, DIM, GREEN, YELLOW, RED, CYAN, RESET = "\033[1m", "\033[2m", "\033[32m", "\033[33m", "\033[31m", "\033[36m", "\033[0m"


def say(text: str = "", pause: float = 0.0) -> None:
    print(text, flush=True)
    if pause:
        time.sleep(pause)


def start_server() -> subprocess.Popen:
    env = {**os.environ, "DATA_DIR": str(DEMO_DATA_DIR)}
    DEMO_DATA_DIR.mkdir(parents=True, exist_ok=True)
    server_log = open(DEMO_DATA_DIR / "server.log", "w")  # keeps the recording free of server log noise
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT), "--log-level", "warning"],
        cwd=PROJECT_ROOT, env=env, stdout=server_log, stderr=subprocess.STDOUT
    )
    for _ in range(50):
        try:
            if httpx.get(f"{BASE_URL}/health", timeout=1).status_code == 200:
                return proc
        except httpx.HTTPError:
            time.sleep(0.2)
    proc.terminate()
    raise SystemExit("LeadPulse server did not start")


def open_worksheet():
    from app.integrations.google_sheets import GoogleSheetsClient
    return GoogleSheetsClient()._get_gspread_worksheet()


def reset_sheet_if_synthetic() -> None:
    """Clears data rows only when every existing row is a synthetic demo row."""
    worksheet = open_worksheet()
    names = worksheet.col_values(2)[1:]
    foreign = [n for n in names if n and not n.startswith(SYNTHETIC_PREFIX)]
    if foreign:
        raise SystemExit(f"Refusing to reset: sheet has {len(foreign)} non-synthetic rows. Use an empty sheet.")
    if names:
        worksheet.batch_clear([f"A2:Z{len(names) + 1}"])


def sheet_row_count() -> int:
    return max(0, len(open_worksheet().col_values(1)) - 1)


def preflight(headers: dict) -> None:
    health = httpx.get(f"{BASE_URL}/health").json()
    missing = [k for k in ("api_key_auth_enabled", "google_sheets_configured", "slack_webhook_configured") if not health[k]]
    if missing:
        raise SystemExit(f"Not configured: {', '.join(missing)}. Fill in .env first.")
    unauthenticated = httpx.get(f"{BASE_URL}/leads").status_code
    authenticated = httpx.get(f"{BASE_URL}/leads", headers=headers).status_code
    say(f"{DIM}GET /leads without key -> {unauthenticated}   with X-API-Key -> {authenticated}{RESET}", STEP_PAUSE_SECONDS)


def describe(result: dict) -> str:
    """One terminal line per record, kept under ~80 columns so it doesn't wrap on screen."""
    sheets, slack = result["delivery"]["sheets"], result["delivery"]["slack"]
    verdict = f"{GREEN}NEW      {RESET}" if result["is_new"] else f"{YELLOW}DUPLICATE{RESET}"
    if sheets["status"] != "synced":
        sheet_action = f"{RED}{sheets['status']}{RESET}"
    else:
        sheet_action = "appended" if sheets["appended"] else "updated "
    slack_action = {"delivered": "posted", "skipped": "no repeat"}.get(slack["status"], f"{RED}{slack['status']}{RESET}")
    return f"{verdict} x{result['times_seen']} | Sheet: {sheet_action} | Slack: {slack_action}"


def ingest_batch(label: str, records: list, headers: dict) -> int:
    """Ingests one feed and returns how many Slack alerts were posted."""
    alerts = 0
    say(f"\n{BOLD}{CYAN}{label}{RESET} ({len(records)} records)", STEP_PAUSE_SECONDS)
    for record in records:
        resp = httpx.post(f"{BASE_URL}/webhook/ingest", json=record, headers=headers, timeout=60)
        resp.raise_for_status()
        result = resp.json()
        alerts += result["delivery"]["slack"]["alerts"]["delivered"]
        say(f"  {record['name'][len(SYNTHETIC_PREFIX) + 1:][:30]:<30} {describe(result)}", STEP_PAUSE_SECONDS)
        if result["delivery"]["sheets"]["status"] != "synced" or result["delivery"]["slack"]["status"] in ("failed", "partial"):
            raise SystemExit(f"Delivery failed: {json.dumps(result['delivery'])}")
    say(f"  {BOLD}Google Sheet now holds {sheet_row_count()} rows{RESET}", STEP_PAUSE_SECONDS * 2)
    return alerts


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--reset-sheet", action="store_true", help="clear synthetic rows from a previous demo first")
    parser.add_argument("--check", action="store_true", help="verify config and sheet access without posting anything")
    args = parser.parse_args()

    from app.config import settings
    headers = {"X-API-Key": settings.API_KEY or ""}
    dataset = json.loads(DATASET.read_text())

    if not args.check:
        shutil.rmtree(DEMO_DATA_DIR, ignore_errors=True)
    if args.reset_sheet and not args.check:
        reset_sheet_if_synthetic()

    server = start_server()
    try:
        say(f"{BOLD}LeadPulse demo -- all records are SYNTHETIC (example.com domains, 555-01xx phones){RESET}", STEP_PAUSE_SECONDS)
        preflight(headers)
        if args.check:
            say(f"{GREEN}Config OK. Sheet reachable with {sheet_row_count()} data rows. Nothing was posted.{RESET}")
            return
        alerts = ingest_batch("Run 1: first feed, 2 messy duplicates inside", dataset["run_1"], headers)
        alerts += ingest_batch("Run 2: next day's feed, repeats + 1 new lead", dataset["run_2"], headers)
        records_in = len(dataset["run_1"]) + len(dataset["run_2"])
        say(f"\n{GREEN}{BOLD}Done: {records_in} records in -> {sheet_row_count()} unique rows in Google Sheets, "
            f"{alerts} Slack alerts.{RESET}")
    finally:
        server.terminate()
        server.wait(timeout=10)


if __name__ == "__main__":
    main()
