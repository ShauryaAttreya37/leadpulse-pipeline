import json
from pathlib import Path
from typing import List, Optional

from pydantic import BaseModel, Field, field_validator

from app.signals.classify import soql_quote


class ClientConfig(BaseModel):
    """One paying customer: which market they cover and where their feed goes."""

    id: str = Field(..., pattern=r"^[a-z0-9][a-z0-9_-]{0,40}$")
    name: str
    cities: List[str] = Field(..., min_length=1, max_length=20)
    zip_prefixes: List[str] = Field(default_factory=list, description="Optional, e.g. ['787'] or ['78701', '78702']")
    categories: List[str] = Field(default_factory=list, description="Optional category whitelist")
    min_score: int = Field(default=55, ge=0, le=100)
    days: int = Field(default=7, ge=1, le=60)
    sheet_id: Optional[str] = None
    slack_webhook_url: Optional[str] = None
    active: bool = True

    @field_validator("cities")
    @classmethod
    def cities_are_place_names(cls, cities: List[str]) -> List[str]:
        for city in cities:
            soql_quote(city)  # raises ValueError on anything that is not a plain place name
        return cities

    @field_validator("zip_prefixes")
    @classmethod
    def zips_are_digits(cls, prefixes: List[str]) -> List[str]:
        if any(not p.isdigit() or not 1 <= len(p) <= 5 for p in prefixes):
            raise ValueError("zip_prefixes must be 1-5 digits each")
        return prefixes

    @field_validator("slack_webhook_url")
    @classmethod
    def slack_url_is_slack(cls, url: Optional[str]) -> Optional[str]:
        if url and not url.startswith("https://hooks.slack.com/"):
            raise ValueError("slack_webhook_url must be a https://hooks.slack.com/ URL")
        return url or None


def load_clients(path: Path) -> List[ClientConfig]:
    if not Path(path).is_file():
        raise ValueError(f"Client file not found: {path}. Copy clients.example.json to clients.json.")
    clients = [ClientConfig(**entry) for entry in json.loads(Path(path).read_text(encoding="utf-8"))]
    ids = [client.id for client in clients]
    duplicates = {client_id for client_id in ids if ids.count(client_id) > 1}
    if duplicates:
        raise ValueError(f"Duplicate client ids: {sorted(duplicates)}")
    return clients
