from datetime import date
from typing import List, Optional

from pydantic import BaseModel, Field, field_validator


class Signal(BaseModel):
    """One business that has committed to a new physical location."""

    key: str = Field(..., description="Stable ID used to upsert the same signal across runs")
    signal_type: str = Field(..., description="new_sales_tax_permit or liquor_license_application")
    business_name: str
    legal_name: Optional[str] = None
    category: str
    address: str
    city: str
    state: str = "TX"
    zip_code: Optional[str] = None
    signal_date: date = Field(..., description="Date the state recorded the filing")
    opens_on: Optional[date] = Field(None, description="First sales date the business gave the state")
    is_expansion: bool = False
    location_number: Optional[int] = None
    score: int = Field(..., ge=0, le=100)
    reasons: List[str] = Field(default_factory=list)
    source: str
    source_ref: str = Field(..., description="Record ID in the source dataset, for verification")
    lookup_url: str
    first_seen_at: Optional[str] = None


class SignalRunRequest(BaseModel):
    cities: List[str] = Field(..., min_length=1, max_length=20)
    days: int = Field(default=7, ge=1, le=60)
    min_score: int = Field(default=55, ge=0, le=100)

    @field_validator("cities")
    @classmethod
    def cities_are_place_names(cls, cities: List[str]) -> List[str]:
        from app.signals.classify import soql_quote

        for city in cities:
            soql_quote(city)  # raises ValueError on anything that is not a plain place name
        return cities
