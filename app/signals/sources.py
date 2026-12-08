"""Fetches raw records from the Texas Open Data Portal (Socrata SODA API)."""
from datetime import date
from typing import Dict, List, Optional

import httpx

from app.config import settings
from app.signals.classify import soql_quote

BASE_URL = "https://data.texas.gov/resource"
SALES_TAX_DATASET = "jrea-zgmq"  # Active Sales Tax Permit Holders, updated daily
TABC_DATASET = "mxm5-tdpj"       # TABC Pending Original (New) License Applications, updated daily
PAGE_SIZE = 1000
MAX_PAGES = 20
REQUEST_TIMEOUT_SECONDS = 30.0


class SourceError(RuntimeError):
    """Raised when a dataset cannot be fetched."""


def _headers() -> Dict[str, str]:
    return {"X-App-Token": settings.SOCRATA_APP_TOKEN} if settings.SOCRATA_APP_TOKEN else {}


async def fetch_all(http: httpx.AsyncClient, dataset: str, where: str, extra: Optional[Dict[str, str]] = None) -> List[dict]:
    """Pages through a data.texas.gov dataset. `extra` adds SoQL params such as $select/$group."""
    rows: List[dict] = []
    for page in range(MAX_PAGES):
        params = {"$where": where, "$limit": str(PAGE_SIZE), "$offset": str(page * PAGE_SIZE),
                  "$order": (extra or {}).get("$order", ":id"), **(extra or {})}
        try:
            response = await http.get(f"{BASE_URL}/{dataset}.json", params=params, headers=_headers(),
                                      timeout=REQUEST_TIMEOUT_SECONDS)
            response.raise_for_status()
            batch = response.json()
        except httpx.HTTPStatusError as e:
            raise SourceError(f"Fetching dataset {dataset} failed: HTTP {e.response.status_code}") from e
        except (httpx.HTTPError, ValueError) as e:
            raise SourceError(f"Fetching dataset {dataset} failed: {type(e).__name__}") from e
        rows.extend(batch)
        if len(batch) < PAGE_SIZE:
            return rows
    raise SourceError(f"Dataset {dataset}: more than {MAX_PAGES * PAGE_SIZE} rows; narrow the cities or days.")


def _city_list(cities: List[str]) -> str:
    return ", ".join(soql_quote(city) for city in cities)


async def fetch_sales_tax_permits(http: httpx.AsyncClient, cities: List[str], since: date) -> List[dict]:
    where = f"upper(outlet_city) in ({_city_list(cities)}) AND outlet_permit_issue_date >= '{since.isoformat()}'"
    return await fetch_all(http, SALES_TAX_DATASET, where)


async def fetch_tabc_applications(http: httpx.AsyncClient, cities: List[str], since: date) -> List[dict]:
    where = f"upper(city) in ({_city_list(cities)}) AND submission_date >= '{since.isoformat()}'"
    return await fetch_all(http, TABC_DATASET, where)
