"""Push each analysed call to the customer's lead API (Ascencia Malta).

    POST {LEAD_API_URL}
    X-API-Key: {LEAD_API_KEY}
    {"name", "email", "phone", "interested_programme", "country", "other_details"}

All fields except name are optional: empty values are left out. Multiple programmes are comma-separated.
Everything else we extract (lead rating, sentiment, query, questions, next step) goes into other_details.
If LEAD_API_URL is empty, the push is skipped.
"""
import asyncio
import logging
from typing import Any

import httpx

from app.config import Settings
from app.models import LeadInsights

log = logging.getLogger("lead_push")

RETRYABLE_HTTP = {408, 425, 429, 500, 502, 503, 504}


def build_lead_payload(insights: LeadInsights, call_id: str, extra_notes: list[str] | None = None) -> dict[str, Any]:
    i = insights
    details = [
        f"Lead: {i.lead_temperature.upper()} ({i.lead_score}/10)",
        f"Sentiment: {i.sentiment}",
        f"Query: {i.query_category} - {i.query_summary}",
    ]
    if i.questions_asked:
        details.append("Questions asked: " + "; ".join(i.questions_asked))
    if i.concerns_or_objections:
        details.append("Concerns: " + "; ".join(i.concerns_or_objections))
    details.append(f"Next step: {i.recommended_next_action}")
    details.extend(extra_notes or [])
    details.append(f"Call ID: {call_id}")

    payload = {
        "name": i.customer_name or "Unknown",
        "email": i.email,
        "phone": i.phone_number,
        "interested_programme": ", ".join(p for p in i.programs_of_interest if p) or None,
        "country": i.country,
        "other_details": "\n".join(details),
    }
    return {k: v for k, v in payload.items() if v not in (None, "")}


async def push_lead(
    insights: LeadInsights,
    call_id: str,
    settings: Settings,
    extra_notes: list[str] | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Send the lead. Never raises: returns a small result dict that gets saved with the call."""
    if not settings.lead_api_url:
        log.info("LEAD_API_URL not set - skipping lead push")
        return {"status": "skipped", "reason": "LEAD_API_URL not set"}

    payload = build_lead_payload(insights, call_id, extra_notes)
    headers = {"Content-Type": "application/json", "X-API-Key": settings.lead_api_key}
    owns_client = client is None
    client = client or httpx.AsyncClient(timeout=settings.lead_api_timeout_seconds)
    last_error = None
    try:
        for attempt in range(1, settings.lead_api_max_attempts + 1):
            try:
                resp = await client.post(settings.lead_api_url, json=payload, headers=headers)
                if resp.status_code < 300:
                    log.info("lead pushed (HTTP %s, attempt %d), response: %s",
                             resp.status_code, attempt, resp.text[:500] or "(empty)")
                    return {"status": "sent", "http_status": resp.status_code, "attempts": attempt,
                            "payload": payload, "response": resp.text[:500]}
                last_error = f"HTTP {resp.status_code}: {resp.text[:300]}"
                if resp.status_code not in RETRYABLE_HTTP:
                    break  # e.g. 400/401/422: retrying won't help
            except httpx.HTTPError as exc:
                last_error = f"{exc.__class__.__name__}: {exc}"
            if attempt < settings.lead_api_max_attempts:
                log.warning("lead push failed (%s), retrying (attempt %d/%d)",
                            last_error, attempt, settings.lead_api_max_attempts)
                await asyncio.sleep(settings.lead_api_retry_seconds * attempt)
        log.error("lead push FAILED: %s", last_error)
        return {"status": "failed", "error": last_error, "payload": payload}
    finally:
        if owns_client:
            await client.aclose()