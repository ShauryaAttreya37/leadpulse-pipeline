import httpx
import logging
import json
from datetime import datetime, timezone
from typing import Dict, Any, Optional, TypedDict
from app.config import settings
from app.models import LeadRecord

logger = logging.getLogger("LeadPulse.Slack")


class DeliveryResult(TypedDict):
    status: str  # "delivered" | "failed" | "not_configured"
    error: Optional[str]


class SlackNotifier:
    """
    Slack incoming webhook dispatcher with rich Block Kit layout.
    Sends lead alerts with contact details, ratings, and action buttons.
    """

    def __init__(self):
        self.webhook_url = (settings.SLACK_WEBHOOK_URL or "").strip() or None
        self.log_path = settings.DATA_DIR / "slack_notifications.log"

    def _format_lead_block(self, lead: LeadRecord) -> Dict[str, Any]:
        """Creates an elegant Slack Block Kit payload for a single B2B lead."""
        stars = "⭐" * int(round(lead.rating or 5.0))
        rating_text = f"{stars} {lead.rating} ({lead.review_count} reviews)" if lead.rating else "Not yet rated"
        
        email_display = f"`{lead.email}`" if lead.email else "_Not found_"
        phone_display = f"`{lead.phone}`" if lead.phone else "_Not found_"
        domain_display = f"*{lead.domain}*" if lead.domain else "_No website_"
        location_display = f"{lead.city or ''}, {lead.state or ''}".strip(", ") or "_Location undisclosed_"

        blocks = [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": f"🏢 New Real Estate Lead: {lead.name}",
                    "emoji": True
                }
            },
            {
                "type": "section",
                "fields": [
                    {"type": "mrkdwn", "text": f"*Category:*\n{lead.category}"},
                    {"type": "mrkdwn", "text": f"*Market:*\n📍 {location_display}"},
                    {"type": "mrkdwn", "text": f"*Phone:*\n📞 {phone_display}"},
                    {"type": "mrkdwn", "text": f"*Email:*\n✉️ {email_display}"},
                    {"type": "mrkdwn", "text": f"*Canonical Domain:*\n🌐 {domain_display}"},
                    {"type": "mrkdwn", "text": f"*Reputation:*\n{rating_text}"}
                ]
            }
        ]

        # Add interactive action buttons if links exist
        elements = []
        if lead.website:
            elements.append({
                "type": "button",
                "text": {"type": "plain_text", "text": "🌐 Visit Website", "emoji": True},
                "url": lead.website,
                "style": "primary"
            })
        if lead.social_linkedin:
            elements.append({
                "type": "button",
                "text": {"type": "plain_text", "text": "💼 LinkedIn", "emoji": True},
                "url": lead.social_linkedin
            })

        if elements:
            blocks.append({
                "type": "actions",
                "elements": elements
            })

        blocks.append({"type": "divider"})
        return {"blocks": blocks}

    def _format_summary_block(
        self,
        query: str,
        location: str,
        total_found: int,
        new_leads: int,
        duplicates: int,
        duration: float
    ) -> Dict[str, Any]:
        """Creates a scrape completion summary card for Slack."""
        blocks = [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": "🚀 LeadPulse Scraping Pipeline Finished",
                    "emoji": True
                }
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"*Target Query:* `{query}` in *{location}*\n"
                        f"• *Total Discovered:* `{total_found}` agencies\n"
                        f"• *✨ New Clean Leads Pushed:* `{new_leads}`\n"
                        f"• *♻️ Duplicate Listings Caught:* `{duplicates}` (saved CRM quota)\n"
                        f"• *Execution Time:* `{duration:.1f}s`"
                    )
                }
            },
            {"type": "divider"}
        ]
        return {"blocks": blocks}

    async def send_lead_alert(self, lead: LeadRecord) -> DeliveryResult:
        """Sends a single lead notification to Slack."""
        payload = self._format_lead_block(lead)
        return await self._dispatch_slack_payload(payload, description=f"Lead alert: {lead.name}")

    async def send_summary(
        self,
        query: str,
        location: str,
        total_found: int,
        new_leads: int,
        duplicates: int,
        duration: float
    ) -> DeliveryResult:
        """Dispatches run summary to Slack."""
        payload = self._format_summary_block(query, location, total_found, new_leads, duplicates, duration)
        return await self._dispatch_slack_payload(payload, description="Pipeline Summary")

    @property
    def is_configured(self) -> bool:
        return bool(self.webhook_url and self.webhook_url.startswith("https://"))

    async def _dispatch_slack_payload(self, payload: Dict[str, Any], description: str) -> DeliveryResult:
        """
        Posts the payload to the Slack webhook and reports what actually happened:
        - "delivered": Slack accepted the message (HTTP 200)
        - "failed": webhook configured but the post was rejected or errored
        - "not_configured": no webhook set; payload only written to the local audit log
        Every attempt is appended to the local audit log with its real outcome.
        """
        if not self.is_configured:
            result: DeliveryResult = {"status": "not_configured", "error": None}
        else:
            result = await self._post_to_webhook(payload)

        if result["status"] == "delivered":
            logger.info(f"Slack webhook delivered: {description}")
        elif result["status"] == "failed":
            logger.error(f"Slack delivery FAILED for {description}: {result['error']}")
        else:
            logger.info(f"Slack not configured; {description} written to {self.log_path.name} only")

        self._append_audit_log(payload, description, result)
        return result

    async def _post_to_webhook(self, payload: Dict[str, Any]) -> DeliveryResult:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(self.webhook_url, json=payload)
        except (httpx.HTTPError, httpx.InvalidURL) as e:
            return {"status": "failed", "error": f"{type(e).__name__}: {e}"}
        if resp.status_code == 200:
            return {"status": "delivered", "error": None}
        return {"status": "failed", "error": f"HTTP {resp.status_code}: {resp.text[:200]}"}

    def _append_audit_log(self, payload: Dict[str, Any], description: str, result: DeliveryResult) -> None:
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "description": description,
            "delivery_status": result["status"],
            "error": result["error"],
            "payload": payload
        }
        try:
            with open(self.log_path, mode="a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")
        except OSError as e:
            logger.error(f"Error writing Slack audit log: {e}")
