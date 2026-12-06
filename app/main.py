import secrets
import uuid
import time
import logging
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional
from contextlib import asynccontextmanager

from fastapi import FastAPI, BackgroundTasks, Depends, HTTPException, Header, Query, status
from fastapi.responses import Response
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.models import (
    LeadBase,
    LeadCreate,
    LeadRecord,
    ScrapeJobRequest,
    ScrapeJobResponse,
    JobStatusResponse,
    StatsResponse
)
from app.deduper import LeadDeduper
from app.scraper import RealEstateScraper
from app.integrations.google_sheets import GoogleSheetsClient
from app.integrations.slack import SlackNotifier
from app.mock_server import mock_router
from app.csv_safety import csv_safe
from app.signals.feed import build_feed
from app.signals.models import Signal, SignalRunRequest
from app.signals.sources import SourceError
from app.signals.store import SignalStore

# Setup Structured Logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("LeadPulse.Main")

# Global In-Memory Job Registry
JOBS: Dict[str, Dict[str, Any]] = {}

# Singletons with lazy-initialization
_deduper: Optional[LeadDeduper] = None
_sheets_client: Optional[GoogleSheetsClient] = None
_slack_notifier: Optional[SlackNotifier] = None


def get_deduper() -> LeadDeduper:
    global _deduper
    if _deduper is None:
        _deduper = LeadDeduper()
    return _deduper


def get_sheets_client() -> GoogleSheetsClient:
    global _sheets_client
    if _sheets_client is None:
        _sheets_client = GoogleSheetsClient()
    return _sheets_client


def get_slack_notifier() -> SlackNotifier:
    global _slack_notifier
    if _slack_notifier is None:
        _slack_notifier = SlackNotifier()
    return _slack_notifier


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: Ensure database & data directories are warm
    logger.info(f"Starting {settings.APP_NAME} in {settings.APP_ENV} mode...")
    app.state.deduper = get_deduper()
    app.state.sheets_client = get_sheets_client()
    app.state.slack_notifier = get_slack_notifier()
    logger.info("Storage and Integrations initialized successfully.")
    yield
    logger.info("Shutting down LeadPulse...")


app = FastAPI(
    title=settings.APP_NAME,
    description="Autonomous B2B Real Estate Lead Scraping, Multi-factor Deduplication, and Sync Pipeline.",
    version="1.0.0",
    lifespan=lifespan
)

# Enable CORS for dashboards / webhooks
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ALLOW_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "X-API-Key", "X-Webhook-Token"],
)

# Mount Mock Directory Router for offline testability & instant live demos
app.include_router(mock_router)


def _unique_by_id(leads: List[LeadRecord]) -> List[LeadRecord]:
    """Collapses repeat sightings of one lead within a batch, keeping the latest record."""
    latest: Dict[int, LeadRecord] = {}
    for lead in leads:
        latest[lead.id] = lead
    return list(latest.values())


async def sync_leads_to_sheets(
    leads: List[LeadRecord], deduper: LeadDeduper, sheets_client: GoogleSheetsClient
) -> Dict[str, Any]:
    """Upserts leads into Sheets and marks them synced only when Google accepted the write."""
    result = await sheets_client.push_leads(leads)
    if result["status"] == "synced":
        deduper.mark_synced_many([lead.id for lead in leads], sheets=True)
    return result


def _overall_slack_status(counts: Dict[str, int]) -> str:
    if counts["failed"] and counts["delivered"]:
        return "partial"
    if counts["failed"]:
        return "failed"
    if counts["delivered"]:
        return "delivered"
    if counts["not_configured"]:
        return "not_configured"
    return "skipped"


async def notify_leads_on_slack(
    leads: List[LeadRecord], deduper: LeadDeduper, slack_notifier: SlackNotifier
) -> Dict[str, Any]:
    """Alerts on leads Slack has not yet confirmed; previously failed alerts are retried."""
    pending = [lead for lead in leads if not lead.pushed_to_slack]
    counts = {"delivered": 0, "failed": 0, "not_configured": 0}
    errors: List[str] = []
    for lead in pending:
        outcome = await slack_notifier.send_lead_alert(lead)
        counts[outcome["status"]] += 1
        if outcome["status"] == "delivered":
            deduper.mark_synced(lead.id, slack=True)
        elif outcome["status"] == "failed":
            errors.append(f"{lead.name}: {outcome['error']}")
    return {
        "status": _overall_slack_status(counts),
        "alerts": counts,
        "already_notified": len(leads) - len(pending),
        "errors": errors,
    }


def _job_status_from_delivery(delivery: Dict[str, Any]) -> str:
    failed_states = {"failed", "partial"}
    sheets_failed = delivery.get("sheets", {}).get("status") in failed_states
    slack = delivery.get("slack", {})
    slack_failed = slack.get("status") in failed_states or slack.get("summary") == "failed"
    return "completed_with_errors" if sheets_failed or slack_failed else "completed"


async def _deliver(
    job_id: str, request: ScrapeJobRequest, touched: List[LeadRecord], new_count: int,
    duplicate_count: int, start_time: float
) -> Dict[str, Any]:
    """Sends the batch to every requested destination and returns what each one reported."""
    deduper = getattr(app.state, "deduper", None) or get_deduper()
    sheets_client = getattr(app.state, "sheets_client", None) or get_sheets_client()
    slack_notifier = getattr(app.state, "slack_notifier", None) or get_slack_notifier()
    delivery: Dict[str, Any] = {}

    if request.sync_to_sheets:
        delivery["sheets"] = await sync_leads_to_sheets(touched, deduper, sheets_client)
        logger.info(f"[{job_id}] Google Sheets: {delivery['sheets']['status']}")

    if request.notify_slack:
        delivery["slack"] = await notify_leads_on_slack(touched, deduper, slack_notifier)
        summary = await slack_notifier.send_summary(
            query=request.query,
            location=request.location,
            total_found=new_count + duplicate_count,
            new_leads=new_count,
            duplicates=duplicate_count,
            duration=time.time() - start_time
        )
        delivery["slack"]["summary"] = summary["status"]
        logger.info(f"[{job_id}] Slack: {delivery['slack']['status']} (summary: {summary['status']})")

    return delivery


async def execute_scraping_pipeline(job_id: str, request: ScrapeJobRequest):
    """
    Background worker that runs the full end-to-end flow:
    crawl -> enrich -> dedupe -> upsert to Google Sheets -> Slack alerts.
    The job only reports a destination as delivered when that destination confirmed it.
    """
    job = JOBS[job_id]
    job["status"] = "running"
    job["started_at"] = datetime.now(timezone.utc).isoformat()
    start_time = time.time()
    deduper: LeadDeduper = getattr(app.state, "deduper", None) or get_deduper()

    try:
        logger.info(f"[{job_id}] Launching Playwright crawler for query='{request.query}' in '{request.location}'...")
        scraper = RealEstateScraper(headless=settings.PLAYWRIGHT_HEADLESS)
        raw_leads: List[LeadBase] = await scraper.scrape(
            query=request.query,
            location=request.location,
            max_pages=request.max_pages,
            target_url=request.target_url,
            use_mock=request.use_mock,
            enrich_contacts=request.enrich_contacts
        )
        if request.limit:
            raw_leads = raw_leads[:request.limit]
        job["total_found"] = len(raw_leads)

        sightings = [deduper.check_and_upsert(raw_lead) for raw_lead in raw_leads]
        new_leads = [record for record, is_new in sightings if is_new]
        duplicate_count = len(sightings) - len(new_leads)
        touched = _unique_by_id([record for record, _ in sightings])

        job["new_leads_saved"] = len(new_leads)
        job["duplicates_filtered"] = duplicate_count
        logger.info(f"[{job_id}] Dedupe: {len(new_leads)} new, {duplicate_count} duplicates.")

        job["delivery"] = await _deliver(job_id, request, touched, len(new_leads), duplicate_count, start_time)
        # Re-read so each lead's pushed_to_* flags reflect confirmed deliveries
        job["leads"] = [lead.model_dump() for lead in deduper.get_by_ids([lead.id for lead in new_leads])]
        job["status"] = _job_status_from_delivery(job["delivery"])
        job["duration_seconds"] = round(time.time() - start_time, 2)
        job["completed_at"] = datetime.now(timezone.utc).isoformat()
        logger.info(f"[{job_id}] Pipeline {job['status']} in {job['duration_seconds']}s.")

    except Exception as e:
        logger.exception(f"[{job_id}] Scraping job failed: {e}")
        job["status"] = "failed"
        job["error"] = str(e)
        job["duration_seconds"] = round(time.time() - start_time, 2)


# ==========================================
# API ENDPOINTS
# ==========================================

def require_api_key(
    x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
    x_webhook_token: Optional[str] = Header(None, alias="X-Webhook-Token"),
) -> None:
    """
    Guards webhook and lead-data endpoints. Fails closed: with no API_KEY configured
    the endpoints return 503 instead of serving lead data to anyone.
    """
    if settings.AUTH_DISABLED:
        return
    expected_key = settings.API_KEY or settings.WEBHOOK_SECRET_TOKEN
    if not expected_key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="API key authentication is not configured. Set API_KEY in .env."
        )
    provided = x_api_key or x_webhook_token
    if not provided or not secrets.compare_digest(provided.encode("utf-8"), expected_key.encode("utf-8")):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized: invalid or missing X-API-Key header."
        )


@app.get("/health", tags=["System"])
async def health_check():
    """System health check and configuration verification."""
    return {
        "status": "healthy",
        "app": settings.APP_NAME,
        "version": "1.0.0",
        "playwright_headless": settings.PLAYWRIGHT_HEADLESS,
        "api_key_auth_enabled": not settings.AUTH_DISABLED and bool(settings.API_KEY or settings.WEBHOOK_SECRET_TOKEN),
        "slack_webhook_configured": get_slack_notifier().is_configured,
        "google_sheets_configured": get_sheets_client().is_configured,
        "simulation_fallback_active": settings.ENABLE_SIMULATION_FALLBACK
    }


@app.post("/webhook/trigger", response_model=ScrapeJobResponse, status_code=status.HTTP_202_ACCEPTED, tags=["Webhooks"], dependencies=[Depends(require_api_key)])
async def trigger_scraping_webhook(request: ScrapeJobRequest, background_tasks: BackgroundTasks):
    """
    Webhook Receiver: Triggers an autonomous scraping and deduplication job on-demand.
    Returns HTTP 202 Accepted with job_id immediately and executes Playwright in background.
    Requires the X-API-Key header.
    """
    job_id = uuid.uuid4().hex[:12]
    JOBS[job_id] = {
        "job_id": job_id,
        "status": "queued",
        "query": request.query,
        "location": request.location,
        "total_found": 0,
        "new_leads_saved": 0,
        "duplicates_filtered": 0,
        "duration_seconds": None,
        "leads": [],
        "error": None,
        "delivery": {},
        "created_at": datetime.now(timezone.utc).isoformat()
    }

    # Queue background task so caller gets immediate HTTP 202 response
    background_tasks.add_task(execute_scraping_pipeline, job_id, request)

    return ScrapeJobResponse(
        job_id=job_id,
        status="queued",
        created_at=JOBS[job_id]["created_at"],
        message=f"Scrape job queued for '{request.query}' in '{request.location}'.",
        poll_url=f"/jobs/{job_id}"
    )


@app.get("/jobs/{job_id}", response_model=JobStatusResponse, tags=["Jobs"], dependencies=[Depends(require_api_key)])
async def get_job_status(job_id: str):
    """Check the real-time execution status and metrics of a scraping job."""
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")
    return JobStatusResponse(**job)


@app.post("/webhook/ingest", tags=["Webhooks"], dependencies=[Depends(require_api_key)])
async def ingest_lead_webhook(lead: LeadCreate, sync_to_sheets: bool = True, notify_slack: bool = True):
    """
    Webhook Ingestion: Ingests an individual lead directly (from Zapier, Typeform, or external CRM)
    for deduplication, a Google Sheets upsert, and a Slack alert for leads not yet announced.
    Requires the X-API-Key header. "delivery" reports what each destination actually confirmed.
    """
    deduper: LeadDeduper = getattr(app.state, "deduper", None) or get_deduper()
    sheets_client: GoogleSheetsClient = getattr(app.state, "sheets_client", None) or get_sheets_client()
    slack_notifier: SlackNotifier = getattr(app.state, "slack_notifier", None) or get_slack_notifier()

    record, is_new = deduper.check_and_upsert(lead)

    delivery: Dict[str, Any] = {}
    if sync_to_sheets:
        delivery["sheets"] = await sync_leads_to_sheets([record], deduper, sheets_client)
    if notify_slack:
        delivery["slack"] = await notify_leads_on_slack([record], deduper, slack_notifier)

    return {
        "status": "success",
        "is_new": is_new,
        "action": "created" if is_new else "duplicate_updated",
        "dedupe_key": record.dedupe_key,
        "lead_id": record.id,
        "times_seen": record.times_seen,
        "delivery": delivery,
    }


@app.get("/leads", response_model=List[LeadRecord], tags=["Leads"], dependencies=[Depends(require_api_key)])
async def list_leads(
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    city: Optional[str] = Query(None),
    state: Optional[str] = Query(None)
):
    """Query clean deduplicated leads from SQLite with optional filtering."""
    deduper: LeadDeduper = getattr(app.state, "deduper", None) or get_deduper()
    return deduper.get_all(limit=limit, offset=offset, city=city, state=state)


@app.get("/leads/export/csv", tags=["Leads"], dependencies=[Depends(require_api_key)])
async def export_leads_csv():
    """Export all deduplicated leads as a downloadable clean CSV file."""
    deduper: LeadDeduper = getattr(app.state, "deduper", None) or get_deduper()
    leads = deduper.get_all(limit=10000)

    import io
    import csv
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "ID", "Name", "Category", "Domain", "Phone", "Email",
        "Address", "City", "State", "Zip", "Rating", "Reviews", "Website", "Times Seen", "Discovered"
    ])
    for l in leads:
        writer.writerow([csv_safe(cell) for cell in [
            l.id, l.name, l.category, l.domain or "", l.phone or "", l.email or "",
            l.address or "", l.city or "", l.state or "", l.zip_code or "",
            l.rating or "", l.review_count or 0, l.website or "", l.times_seen, l.first_seen_at
        ]])

    return Response(
        content=output.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=clean_real_estate_leads.csv"}
    )


@app.get("/stats", response_model=StatsResponse, tags=["Analytics"], dependencies=[Depends(require_api_key)])
async def get_deduplication_stats():
    """Returns real-time deduplication metrics and database totals."""
    deduper: LeadDeduper = getattr(app.state, "deduper", None) or get_deduper()
    raw_stats = deduper.get_stats()
    recent = deduper.get_all(limit=5)
    return StatsResponse(
        total_leads_in_db=raw_stats["total_leads_in_db"],
        total_unique_domains=raw_stats["total_unique_domains"],
        total_new_leads_this_session=raw_stats["total_leads_in_db"],
        total_duplicates_filtered=raw_stats["total_duplicates_filtered"],
        deduplication_rate_percent=raw_stats["deduplication_rate_percent"],
        recent_leads=recent
    )


@app.post("/signals/run", response_model=List[Signal], tags=["Signals"], dependencies=[Depends(require_api_key)])
async def run_signals(request: SignalRunRequest):
    """
    Builds the expansion-signals feed for the given Texas cities: new sales tax permits and
    TABC licence applications from the last `days` days, scored and filtered by `min_score`.
    """
    import httpx

    try:
        async with httpx.AsyncClient() as http:
            return await build_feed(request.cities, request.days, request.min_score, SignalStore(), http)
    except SourceError as e:
        logger.error(f"Signals source failed: {e}")
        raise HTTPException(status_code=502, detail="Texas open data portal is unavailable; try again shortly.")
