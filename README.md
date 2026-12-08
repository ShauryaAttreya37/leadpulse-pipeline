# 🏢 LeadPulse: Autonomous B2B Real Estate Lead Pipeline

[![Python](https://img.shields.io/badge/Python-3.11%20%7C%203.12%20%7C%203.14-blue?logo=python)](https://www.python.org/)
[![Playwright](https://img.shields.io/badge/Async%20Playwright-1.42+-2EAD33?logo=playwright)](https://playwright.dev/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.110+-009688?logo=fastapi)](https://fastapi.tiangolo.com/)
[![Docker](https://img.shields.io/badge/Docker-Ready-2496ED?logo=docker)](https://www.docker.com/)
[![License](https://img.shields.io/badge/License-MIT-purple.svg)](LICENSE)
[![Demo](https://img.shields.io/badge/Demo-Recorded%20Run-success)](assets/demo-real.mp4)

A webhook-triggered scraping, deduplication, and synchronization pipeline built with **Python**, **Async Playwright**, **FastAPI**, **Google Sheets API**, **Slack Webhooks**, and **Docker**.

---

## 📈 LeadPulse Signals: Texas businesses opening new locations, every Monday

Commercial brokers earn their commission when a business needs space. LeadPulse Signals finds those businesses
the week they commit to a location, using two official Texas datasets that update daily:

| Source | What it means |
|---|---|
| [Texas Comptroller: sales tax permits](https://data.texas.gov/d/jrea-zgmq) | A business registered a new selling location, often with its planned opening date |
| [TABC: pending new licence applications](https://data.texas.gov/d/mxm5-tdpj) | A bar, restaurant or store applied to sell alcohol at a specific premise |

Most new permits are noise (home businesses, online sellers, paperwork). Each record is filtered and scored:

- **Dropped:** apartments and residential streets, private mailboxes (PMB, `# 625012`, 5-digit suites),
  coworking and virtual-office suites shared by unrelated companies, market booths and stadium gate vendors,
  online sellers, food trucks, contract caterers, parking lots, trades, and businesses that were already trading
  45+ days before the permit.
- **Scored up:** commercial suite address, an existing business opening location #2+, a future opening date,
  an out-of-state company entering Texas, on-premise liquor licences (a built-out venue).
- **Scored down:** a shop whose mailing address is the same street address with no suite (often home-based), and
  one owner registering 3+ sites in a week or 2+ opening the same day (usually a takeover of existing locations).

**Volume, week ending 2026-12-06 (score 55+):** Houston 80 · Dallas 42 · San Antonio 40 · Austin 22 · Fort Worth 25.

Each row carries the score, category, address, opening date, the reasons it was kept, a lookup link and the
state record ID so the client can verify it.

### Build a sample for a market

```bash
python -m app.signals sample --city Austin --days 7            # writes samples/sample-austin-<date>.csv
python -m app.signals sample --city Dallas --city Plano --days 14
```

### Deliver client feeds

1. `cp clients.example.json clients.json` and add one entry per client: cities, optional ZIP prefixes and categories,
   their Google Sheet ID (shared with the service account as Editor) and an optional Slack webhook.
2. `python -m app.signals run --all`

Each client's sheet gets a **Signals** tab, upserted on a stable key so re-runs never duplicate rows. Slack gets a
digest of only the signals that client has not been sent before. A dated CSV is written to `data/deliveries/`.
The [weekly workflow](.github/workflows/weekly-signals.yml) runs this every Monday at 12:00 UTC from GitHub
Actions; run it from a private repository, because Actions logs list client ids.

The API exposes the same feed: `POST /signals/run` with `{"cities": ["Austin"], "days": 7, "min_score": 55}`
and an `X-API-Key` header.

### Find buyers: Texas commercial broker prospects

`python -m app.prospects build` builds the outreach list for the feed itself:

1. Pulls every active brokerage in 20 Texas metros (the big five plus El Paso, the Rio Grande Valley, Corpus Christi,
   Lubbock and other smaller markets) from the [TREC licence file](https://data.texas.gov/d/s7ft-44qi),
   with its designated broker and number of sponsored agents.
2. Keeps firms whose name reads commercial (commercial, CRE, retail, tenant, industrial, office, leasing) and drops
   residential brands, franchises and national firms. Firms with weaker names ("Properties", "Capital") stay only if
   their own website is clearly commercial.
3. Finds each firm's website from its name, rejecting parked domains and redirects to unrelated brands, then reads
   the home, contact, about and team pages for email addresses, phone numbers and commercial terms. A site whose
   only office number has an out-of-state area code is treated as a different firm with the same name.
4. Picks the best address (the designated broker's, then a general inbox), scores the firm, and writes a first email
   that greets the designated broker by name and quotes this week's real signals from the firm's metro.

Output is a CSV in `data/prospects/` (ignored by git) with the score, firm, metro, designated broker, website, email,
phone, template, subject and body for each prospect. `--exclude-file` (repeatable) skips firms already contacted (one
name or domain per line) and `--strict` checks only clearly commercial names.

`python -m app.prospects refresh --in data/prospects/<file>.csv` rewrites every email in an existing list from this
week's signals without crawling websites again, so examples stay current from one send day to the next.

---

## 📺 Recorded Demo (67 s, real Google Sheets + Slack, synthetic data)

![LeadPulse recorded demo](assets/demo-real.gif)

<p align="center">
  <em>Unedited screen recording, trimmed only at the start and end. Left: the LeadPulse API run in a terminal and the Slack channel receiving alerts. Right: the Google Sheet receiving rows.</em>
</p>

What happens in the recording ([`assets/demo-real.mp4`](assets/demo-real.mp4)):
1. `GET /leads` is refused without an API key (`401`) and allowed with one (`200`).
2. **Run 1:** 6 records go into `POST /webhook/ingest`. Two of them are messy duplicates: a `utm_`-tagged URL and a branch-office name. LeadPulse stores 4 leads, appends 4 rows to Google Sheets and posts 4 Slack alerts. Each duplicate updates its original row instead.
3. **Run 2:** next day's feed has 2 repeats (one with a newly found email and LinkedIn) and 1 new lead. The repeats update their existing rows and get no second Slack alert. The new lead is appended and announced.
4. **Result:** 9 records in, 5 unique rows in the sheet, 5 Slack alerts, no duplicate rows.

**All data in the demo is synthetic.** Every business name starts with `[SYNTHETIC]`, domains use the reserved `example.com` zone and phone numbers use the fictional `555-01xx` range ([`demo/synthetic_leads.json`](demo/synthetic_leads.json)). Reproduce it with your own sheet and webhook:
```bash
python scripts/demo_synthetic.py --check        # verify config, posts nothing
python scripts/demo_synthetic.py --reset-sheet  # run the demo
```

> The older `assets/demo.gif` / `assets/demo.mp4` are an animated mockup generated by `scripts/generate_demo_video.py`, not a recording of the pipeline.

```
[Webhook Trigger: Zapier/cURL] 
         ↓ (HTTP 202 Accepted + job_id)
[FastAPI Background Worker] 
         ↓ (Async Playwright Chromium + Asset Interception)
[Live Commercial Directory: Austin, TX] 
         ↓ (Bounded Concurrent Enrichment: asyncio.Semaphore(5), timeout=8s)
[SQLite Deduplication Engine: Canonical Hashing] 
         ↓ (Filters duplicates & enriches missing fields)
[Multi-Channel Dispatcher] 
    ├── Google Sheets API (upsert keyed on Dedupe Key + local CSV mirror)
    └── Slack Webhook (Block Kit cards with contact info & action buttons)
```

---

## 🎯 The High-Pain Target: Commercial Real Estate Agency Discovery

### The Commercial Reality
Automates directory prospecting that would otherwise be done by hand, and stops the same agency being contacted twice.

In B2B lead generation, raw scraped directory records are notoriously messy and counter-productive if unvetted:
1. **Duplicate Waste & Burned Reputation:** The same commercial brokerage is often listed 3–5 times across categories, sub-offices, or branches with subtle spelling variants (`"Keller Williams Commercial"` vs `"KW Commercial Austin Downtown"`). Unchecked, SDRs double-contact the same broker and destroy sender domain reputation.
2. **Hidden Direct Contacts:** Contact emails and broker LinkedIn URLs are rarely placed on the directory index card; scrapers must visit the agency's website, follow contact routes, and extract `mailto:` tags.
3. **Fragile Crawling:** Visiting agency websites sequentially stalls if one dead agency site hangs for 30 seconds.

### What LeadPulse Solves
LeadPulse automates this pipeline:
* **Webhook-Triggered Async Playwright:** Receives a webhook trigger (from Zapier, Make, CRON, or internal CRM) and immediately returns **`HTTP 202 Accepted`** while spinning up headless Chromium in the background. Uses **asset route-blocking** (blocking images, fonts, and stylesheets so pages load faster).
* **Bounded Concurrent Enrichment:** Uses `asyncio.Semaphore(5)` with a strict **`timeout=8000` (8s)** per sub-page visit. If an agency's website is dead or slow, it times out in 8 seconds and the other 4 concurrent pages continue without stalling the batch.
* **Multi-Factor Deduplication:** Normalizes canonical domains, cleans phone numbers to standard formats (`(XXX) XXX-XXXX ext XX`), strips corporate noise suffixes ("LLC", "Inc", "Group"), and maintains a persistent SQLite WAL database. Duplicates are filtered out, and existing records are enriched with new contact data.
* **Google Sheets API:** Upserts rows keyed on each lead's dedupe key, so repeat runs refresh existing rows instead of creating duplicates. A local CSV mirror is kept as an audit copy.
* **Slack Webhooks:** Dispatches rich Slack **Block Kit** cards with company details, phone, email, ratings, and clickable website/LinkedIn buttons.
* **API Key Security:** Every webhook and lead-data endpoint requires an `X-API-Key` header and fails closed when no key is configured.

---

## 🏗️ Architecture

```mermaid
flowchart TD
    A["Webhook Trigger<br>(Zapier / CRON / cURL)"] -->|"POST /webhook/trigger<br>X-API-Key Auth"| B["FastAPI Receiver"]
    B -->|"Returns 202 Accepted + job_id"| A
    B -->|"Background Task"| C["Async Playwright (Chromium)"]
    
    subgraph Playwright Engine
        C -->|"Route Interception (skip images and fonts)"| D["Directory Crawl"]
        D -->|"Bounded Enrichment: Semaphore(5), timeout=8s"| E["Extract Emails, Phones & LinkedIn"]
    end

    E -->|"Raw Leads"| F["SQLite Deduplication Engine"]
    
    subgraph Deduplication & Normalization
        F --> G{"Exists in DB?"}
        G -->|"Duplicate"| H["Update times_seen & Enrich Missing Fields"]
        G -->|"Brand New"| I["Generate SHA256 Key & Insert Record"]
    end

    I -->|"Append Row"| J["Google Sheets API<br>(upsert on Dedupe Key)"]
    H -->|"Update Existing Row"| J
    I -->|"Block Kit Card<br>(once per lead)"| K["Slack Incoming Webhook"]
    J -->|"Local Audit Copy"| L["CSV Mirror"]
    J -->|"synced / failed / not_configured"| S["Job Delivery Report"]
    K -->|"delivered / failed / not_configured"| S
```

---

## 📂 Project Structure

```
leadpulse-pipeline/
├── app/
│   ├── __init__.py
│   ├── config.py                 # Pydantic Settings & environment loader
│   ├── models.py                 # Pydantic schemas (Lead, Job, Stats, Webhook)
│   ├── deduper.py                # SQLite persistent deduplication engine
│   ├── scraper.py                # Async Playwright crawler & bounded enrichment
│   ├── mock_server.py            # Local mock directory sandbox (used for pytest/CI)
│   ├── main.py                   # FastAPI application & webhook endpoints
│   └── integrations/
│       ├── __init__.py
│       ├── google_sheets.py      # Google Sheets API client + local CSV mirror
│       └── slack.py              # Slack Webhook Block Kit notification dispatcher
├── data/                         # Persistent database, CSV mirror, and logs
├── demo/
│   └── synthetic_leads.json      # Clearly labelled synthetic records used in the recorded demo
├── scripts/
│   ├── demo_synthetic.py         # Recorded demo: synthetic leads -> real Sheets + Slack
│   ├── run_demo.py               # Live demo against public real estate directory
│   └── trigger_webhook.sh        # cURL webhook testing script
├── tests/
│   ├── __init__.py
│   ├── conftest.py               # Isolated test database fixture
│   ├── test_deduper.py           # Deduplication & normalization unit tests
│   ├── test_api.py               # FastAPI endpoints & webhook tests
│   ├── test_edge_cases.py        # Comprehensive edge-case & auth tests
│   ├── test_security_and_delivery.py  # Auth, delivery status & Sheets upsert regressions
│   └── test_scraper.py           # Playwright scraper & DOM extraction tests
├── Dockerfile                    # Production Playwright container
├── docker-compose.yml            # Container orchestration with volume mounts
├── requirements.txt              # Production Python dependencies
├── .env.example                  # Environment configuration template
└── README.md                     # Documentation
```

---

## 🚀 Quickstart

### 1. Local Setup

```bash
# Clone the repository
git clone https://github.com/ShauryaAttreya37/leadpulse-pipeline.git && cd leadpulse-pipeline

# Create and activate virtual environment
python3 -m venv .venv
source .venv/bin/activate

# Install dependencies and Playwright Chromium
pip install -r requirements.txt
playwright install chromium
```

### 2. Run the Live Demo

Run the automated pipeline demonstration. By default, this runs against a **real, public commercial real estate directory** (Central Texas Real Estate Council corporate member registry), scrapes real commercial brokerages in Austin, TX, enriches them with `asyncio.Semaphore(5)` concurrency, dedupes them, and pushes clean leads to Google Sheets and Slack:

```bash
python scripts/run_demo.py
```

*(Note: Pass `--mock` if you are working completely offline; `mock_server.py` is reserved for automated CI/pytest runs).*

**Terminal output without Google/Slack credentials (real live directory; delivery lines show the destinations honestly as not configured):**
```
================================================================================
 🚀 LeadPulse: Autonomous Real Estate Lead Scraping & Deduplication Pipeline
================================================================================
Target:  Commercial Real Estate Agencies & Brokerages in Austin, TX
Source:  Public Commercial Real Estate Registry (https://www.reca.org/corporate--elite-member-companies.html)
Engine:  Async Playwright (Chromium) + Asset Interception + Semaphore(5) Enrichment
Storage: SQLite with Canonical Multi-Factor Hashing (WAL Mode)
Sinks:   Google Sheets API + Slack Block Kit Webhook
--------------------------------------------------------------------------------

[Step 1/5] Launching Async Playwright Browser...
  ✓ Browser crawl & bounded enrichment finished in 15.19s
  ✓ Discovered 179 raw commercial brokerages from live directory

[Step 2/5] Running Multi-Factor Deduplication & Normalization Engine...
  [+] NEW LEAD: Adolfson & Peterson Construction    | Domain: a-p.com
  [+] NEW LEAD: AGILE INTERIORS                     | Domain: agileinteriors.com
  [+] NEW LEAD: Allen Boone Humphries Robinson LLP  | Domain: abhr.com
  [+] NEW LEAD: Alterman Inc.                       | Domain: goalterman.com
  [+] NEW LEAD: American Bank of Commerce           | Domain: theabcbank.com
  [+] NEW LEAD: American Structurepoint, Inc.       | Domain: structurepoint.com
  [+] NEW LEAD: Apex Multifamily Builders           | Domain: apex-multifamily.com
  [+] NEW LEAD: AQUILA Commercial                   | Domain: aquilacommercial.com
  [♻️] DUPLICATE: Adolfson & Peterson Construction    | Domain: a-p.com (Seen 2x)

  Summary: 8 Unique New Leads | 1 Duplicates Filtered

[Step 3/5] Upserting Leads into Google Sheets...
  NOT_CONFIGURED: Local mirror only (google_sheets_live_mirror.csv) (0 appended, 0 updated)

[Step 4/5] Dispatching Slack Block Kit Notifications...
  NOT_CONFIGURED: alerts {'delivered': 0, 'failed': 0, 'not_configured': 8}, summary not_configured

[Step 5/5] Final Pipeline Metrics & Clean Lead Table:
================================================================================
ID   | Business Name                      | Phone              | Email                    
--------------------------------------------------------------------------------
1    | Adolfson & Peterson Construction   | (512) 385-9200     | contact@a-p.com
2    | AGILE INTERIORS                    | (713) 629-5599     | info@agileinteriors.com  
3    | Allen Boone Humphries Robinson LLP | (512) 518-2424     | austin@abhr.com
4    | Alterman Inc.                      | (210) 496-6888     | marketing@goalterman.com 
5    | American Bank of Commerce          | (888) 902-2552     | info@theabcbank.com
6    | American Structurepoint, Inc.       | (512) 346-6700     | press@structurepoint.com
================================================================================
📊 Total Stored Leads: 8
🌐 Unique Domains:     8
🛡️ Duplicates Blocked: 1
⚡ Deduplication Rate: 11.11%
⏱️ Total Execution:    15.19 seconds
================================================================================
✅ DEMO FINISHED (see delivery statuses above)
```

---

## 🌐 Running the FastAPI Webhook Server

Start the API server:
```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

Set `API_KEY` in `.env` first (`cp .env.example .env`). Without it every endpoint except `/health` returns `503`.

Interactive API documentation:
* **Swagger UI:** [http://localhost:8000/docs](http://localhost:8000/docs)
* **ReDoc:** [http://localhost:8000/redoc](http://localhost:8000/redoc)

---

## 📡 Webhook Trigger & Endpoints

### 1. Trigger an Autonomous Scrape Run (`POST /webhook/trigger`)
Can be triggered from Zapier, Make, CRON, or internal systems.  
Every endpoint except `/health` requires the `X-API-Key` header (see [Security](#-security-api-key-authentication)).

```bash
curl -X POST "http://localhost:8000/webhook/trigger" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: your_secret_api_key" \
  -d '{
    "target": "real_estate",
    "query": "Commercial Real Estate Agencies",
    "location": "Austin, TX",
    "limit": 10,
    "max_pages": 1,
    "enrich_contacts": true,
    "sync_to_sheets": true,
    "notify_slack": true
  }'
```

**Response: `HTTP 202 Accepted` (Background Task Scheduled):**
```json
{
  "job_id": "9e4a0bc28179",
  "status": "queued",
  "created_at": "2026-11-22T03:08:46Z",
  "message": "Scrape job queued for 'Commercial Real Estate Agencies' in 'Austin, TX'.",
  "poll_url": "/jobs/9e4a0bc28179"
}
```

### 2. Poll Job Status (`GET /jobs/{job_id}`)
```bash
curl -H "X-API-Key: your_secret_api_key" "http://localhost:8000/jobs/9e4a0bc28179"
```

The finished job reports what each destination actually confirmed:
```json
{
  "status": "completed",
  "new_leads_saved": 4,
  "duplicates_filtered": 2,
  "delivery": {
    "sheets": {"status": "synced", "appended": 4, "updated": 0, "error": null},
    "slack": {"status": "delivered", "alerts": {"delivered": 4, "failed": 0, "not_configured": 0},
              "already_notified": 0, "errors": [], "summary": "delivered"}
  }
}
```

| Field | Values |
|---|---|
| `status` | `completed`, `completed_with_errors` (a requested destination rejected the data), `failed` (the pipeline itself crashed) |
| `delivery.sheets.status` | `synced`, `failed`, `not_configured` (only the local CSV mirror was written), `skipped` |
| `delivery.slack.status` | `delivered`, `partial`, `failed`, `not_configured`, `skipped` (every lead was already announced) |

A lead's `pushed_to_sheets` / `pushed_to_slack` flags only flip to `true` after Google or Slack accepted the write. Failed Slack alerts are retried the next time that lead is seen.

### 3. Ingest Leads Directly (`POST /webhook/ingest`)
For syncing leads directly from forms or third-party webhooks:
```bash
curl -X POST "http://localhost:8000/webhook/ingest" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: your_secret_api_key" \
  -d '{
    "name": "Hill Country Commercial Brokerage",
    "category": "Commercial Brokerage",
    "phone": "(512) 555-7744",
    "email": "partners@hillcountrybrokerage.com",
    "website": "https://www.hillcountrybrokerage.com",
    "city": "Austin",
    "state": "TX"
  }'
```

### 4. Fetch Stored Leads (`GET /leads`)
```bash
curl -H "X-API-Key: your_secret_api_key" "http://localhost:8000/leads?limit=10&city=Austin"
```

### 5. Export Deduplicated CSV (`GET /leads/export/csv`)
```bash
curl -H "X-API-Key: your_secret_api_key" -o leads.csv "http://localhost:8000/leads/export/csv"
```

### 6. Pipeline Analytics (`GET /stats`)
```bash
curl -H "X-API-Key: your_secret_api_key" "http://localhost:8000/stats"
```

---

## 🔒 Security: API Key Authentication
Set `API_KEY` in your `.env` (generate one with `python -c "import secrets; print(secrets.token_urlsafe(32))"`):
```env
API_KEY=<long random value>
```
* `/webhook/trigger`, `/webhook/ingest`, `/jobs/{id}`, `/leads`, `/leads/export/csv` and `/stats` all require `X-API-Key: <API_KEY>` (the legacy `X-Webhook-Token` header is also accepted). A missing or wrong key gets **`401 Unauthorized`**.
* The check **fails closed**: if `API_KEY` is not set, those endpoints return **`503`** instead of serving lead data to anyone. For purely local experiments you can set `AUTH_DISABLED=true`; never do that on a reachable host.
* `/health` stays public and only reports which integrations are configured.
* CORS is closed by default. Allow a browser dashboard with `CORS_ALLOW_ORIGINS=["https://dashboard.example.com"]`.
* Scraped text is written to Google Sheets with `RAW` input and CSV cells starting with `= + - @` are escaped, so a scraped name like `=IMPORTXML(...)` is stored as text and never runs as a formula.

---

## 🐳 Docker Deployment

The application includes a production multi-stage Docker setup with Playwright pre-installed.

### Build and Run with Docker Compose
```bash
# Build and run container
docker compose up --build -d

# Check container health and logs
docker compose logs -f
```

The container automatically mounts `./data` as a persistent volume for the SQLite database and sync audit logs.

---

## ⚙️ Integrations Setup

### 1. Google Sheets API
1. Create a project in [Google Cloud Console](https://console.cloud.google.com/).
2. Enable the **Google Sheets API** and **Google Drive API**.
3. Create a **Service Account**, generate a JSON key, and save it as `service_account.json` in the project root (it is git-ignored).
4. Create an empty Google Sheet and **share it with the service account's email** (`...@...iam.gserviceaccount.com`) as Editor.
5. Set in `.env`:
   ```env
   GOOGLE_SERVICE_ACCOUNT_FILE=service_account.json
   GOOGLE_SHEET_ID=<the long id from the sheet URL>
   ```
6. **Upserts, not appends.** Each row carries a `Dedupe Key` column. Re-running a scrape or re-ingesting a lead updates that lead's existing row (times seen, last seen, newly found email/LinkedIn) and appends only leads the sheet has never seen. LeadPulse refuses to write into a sheet that already holds data in a different column layout rather than corrupting it.
7. *(Local mirror)* Every push is also upserted into `data/google_sheets_live_mirror.csv`. Without credentials that mirror is the only copy, and the job reports `sheets.status = "not_configured"`, not `synced`.

### 2. Slack Incoming Webhook
1. Go to [api.slack.com/apps](https://api.slack.com/apps) -> **Incoming Webhooks** -> **Activate Incoming Webhooks**.
2. Click **Add New Webhook to Workspace** and select your target channel (e.g. `#b2b-leads`).
3. Set in `.env`:
   ```env
   SLACK_WEBHOOK_URL="https://hooks.slack.com/services/T000/B000/XXXX"
   ```
4. *(Audit log)* Every Slack attempt is recorded in `data/slack_notifications.log` with its real outcome (`delivered`, `failed`, or `not_configured`). Without a webhook, nothing reaches Slack and the job says so.

---

## 🧪 Automated Tests

Run the full pytest suite (isolated test databases and mock server fixtures, so it runs fully offline):
```bash
pytest -v tests/
```

Tests cover:
* Canonical domain normalization (subdomains, ports, auth, query stripping)
* Phone number normalization with office extensions (`ext 102`, `x108`, `#5`)
* Disambiguation of identical business names across different cities
* Dynamic duplicate enrichment of missing fields (email, address, ratings, LinkedIn)
* FastAPI `HTTP 202 Accepted` response on `/webhook/trigger`
* `X-API-Key` required on every lead-data endpoint, `503` when no key is configured
* Delivery status: Slack/Sheets failures reported as `failed`, unconfigured destinations never reported as delivered, failed Slack alerts retried
* Google Sheets upsert: repeat runs and in-batch duplicates update rows instead of appending copies; RAW input blocks formula injection
* Input schema validation (422) and 404 handling
* Playwright DOM selector extraction & route interception

---

## 📄 License
MIT License. See [LICENSE](LICENSE).
