"""Texas Real Estate Commission licence data (data.texas.gov dataset s7ft-44qi)."""
from typing import Dict, List

import httpx

from app.prospects.classify import METRO_COUNTIES
from app.signals.sources import fetch_all

TREC_DATASET = "s7ft-44qi"
AGENT_COUNT_BATCH = 150


def _county_list() -> str:
    counties = [county for counties in METRO_COUNTIES.values() for county in counties]
    return ", ".join(f"'{county}'" for county in counties)  # fixed constants, not user input


async def fetch_brokerages(http: httpx.AsyncClient) -> List[dict]:
    """Active brokerage companies in the five metros."""
    where = f"license_type='Broker Company' AND status='Active' AND upper(county) in ({_county_list()})"
    return await fetch_all(http, TREC_DATASET, where)


async def fetch_agent_counts(http: httpx.AsyncClient, license_numbers: List[str]) -> Dict[str, int]:
    """Active sales agents sponsored by each brokerage licence number."""
    counts: Dict[str, int] = {}
    for start in range(0, len(license_numbers), AGENT_COUNT_BATCH):
        batch = [n for n in license_numbers[start:start + AGENT_COUNT_BATCH] if n.replace("-", "").isalnum()]
        if not batch:
            continue
        numbers = ", ".join(f"'{n}'" for n in batch)
        rows = await fetch_all(
            http, TREC_DATASET,
            f"license_type='Sales Agent' AND status='Active' AND related_license_number in ({numbers})",
            extra={"$select": "related_license_number, count(*) as agents", "$group": "related_license_number",
                   "$order": "related_license_number"},
        )
        counts.update({row["related_license_number"]: int(row["agents"]) for row in rows})
    return counts
