import re
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from typing import List, Optional
from pathlib import Path


class Settings(BaseSettings):
    # Application Config
    APP_NAME: str = "LeadPulse"
    APP_ENV: str = "development"
    HOST: str = "0.0.0.0"
    PORT: int = 8000
    DEBUG: bool = False
    
    # Storage / Database
    DATA_DIR: Path = Path(__file__).resolve().parent.parent / "data"
    DATABASE_URL: str = f"sqlite:///{Path(__file__).resolve().parent.parent}/data/leads.db"
    
    # Playwright Crawler Settings
    PLAYWRIGHT_HEADLESS: bool = True
    PLAYWRIGHT_TIMEOUT_MS: int = 25000
    SCRAPE_DELAY_MS: int = 800
    MAX_CONCURRENT_PAGES: int = 4
    BLOCK_ASSETS: bool = True  # Block images, fonts, media to 5x scrape speeds
    
    # Slack Integration
    SLACK_WEBHOOK_URL: Optional[str] = None
    SLACK_CHANNEL: Optional[str] = "#b2b-leads"
    
    # Google Sheets Integration
    GOOGLE_SERVICE_ACCOUNT_FILE: Optional[str] = None
    GOOGLE_SHEET_ID: Optional[str] = None
    GOOGLE_SHEET_TITLE: str = "B2B Real Estate Agencies - Clean Leads"
    
    # Expansion signals feed (data.texas.gov)
    # Optional Socrata app token: raises the anonymous rate limit. Get one at data.texas.gov -> Developer Settings.
    SOCRATA_APP_TOKEN: Optional[str] = None
    SIGNALS_CLIENTS_FILE: Path = Path(__file__).resolve().parent.parent / "clients.json"
    SIGNALS_TIMEZONE: str = "America/Chicago"

    # Simulation / Safe Fallback Mode
    # If credentials for Slack or Google Sheets are absent, fallback to local mirror & formatted terminal logs
    ENABLE_SIMULATION_FALLBACK: bool = True
    
    # Webhook Security Header Authentication
    # Required in production: clients must pass header `X-API-Key: <API_KEY>`
    # Webhook and lead-data endpoints fail closed (HTTP 503) until API_KEY is set.
    API_KEY: Optional[str] = None
    WEBHOOK_SECRET_TOKEN: Optional[str] = None  # Kept for backward compatibility
    # Local development only: skips the API key check entirely. Never enable on a reachable host.
    AUTH_DISABLED: bool = False

    # Browser origins allowed to call the API (JSON list, e.g. ["https://dashboard.example.com"])
    CORS_ALLOW_ORIGINS: List[str] = []

    @field_validator("GOOGLE_SHEET_ID")
    @classmethod
    def extract_sheet_id(cls, value: Optional[str]) -> Optional[str]:
        """Accepts a bare ID, 'ID/edit#gid=0', or a full Sheets URL, and keeps only the ID."""
        if not value or not value.strip():
            return None
        match = re.search(r"/d/([A-Za-z0-9_-]+)", value) or re.match(r"\s*([A-Za-z0-9_-]+)", value)
        return match.group(1) if match else value.strip()

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )


settings = Settings()
settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
