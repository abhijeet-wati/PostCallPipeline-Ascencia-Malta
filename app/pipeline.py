"""The post-call pipeline: wait -> fetch transcript & summary -> OpenAI -> push to lead API -> print + log."""
import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any

from app.analyzer import LeadAnalyzer
from app.config import Settings, get_settings
from app.email_check import clean_email
from app.lead_push import push_lead
from app.models import CallWebhookPayload, LeadInsights
from app.wati_client import WatiClient, short, summary_to_text, transcript_to_text

log = logging.getLogger("pipeline")

# Webhooks can be retried; don't process the same call twice while this process is running.
_seen_call_ids: set[str] = set()


def claim_call(call_id: str) -> bool:
    """Returns False if this call is already being processed / was processed."""
    if call_id in _seen_call_ids:
        return False
    _seen_call_ids.add(call_id)
    return True


def _call_timing(payload: CallWebhookPayload) -> tuple[str | None, str | None, str | None]:
    """(started_at, ended_at, business_number) from an Astra outbound webhook, if present."""
    session = (payload.model_extra or {}).get("session")
    if not isinstance(session, dict):
        return None, None, None
    attempts = session.get("attempts") or [{}]
    last = attempts[-1] if isinstance(attempts[-1], dict) else {}
    business = (session.get("call_metadata") or {}).get("business_phone_number")
    return last.get("started_at"), last.get("ended_at"), business


def _digits(value: str | None) -> str:
    return "".join(ch for ch in (value or "") if ch.isdigit())


def _call_metadata(payload: CallWebhookPayload) -> dict[str, Any]:
    """Useful call info for the model. Excludes the signed recording URL."""
    meta: dict[str, Any] = {"call_id": payload.call_id, "recording_status": payload.recording_status}
    if payload.file_metadata:
        meta["duration_seconds"] = payload.file_metadata.duration_seconds
        meta["created_at"] = payload.file_metadata.created_at
    meta.update(payload.model_extra or {})  # e.g. caller phone, if Wati ever adds it
    return meta


async def run_pipeline(
    payload: CallWebhookPayload,
    settings: Settings | None = None,
    wati: WatiClient | None = None,
    analyzer: LeadAnalyzer | None = None,
    skip_initial_delay: bool = False,
) -> LeadInsights | None:
    settings = settings or get_settings()
    call_id = payload.call_id
    cid = short(call_id)
    missing = missing_settings(settings)
    if missing:
        log.error("[%s] cannot process: %s not set in .env", cid, ", ".join(missing))
        return None
    owns_wati = wati is None

    try:
        wati = wati or WatiClient(settings)
        analyzer = analyzer or LeadAnalyzer(settings)

        if not skip_initial_delay and settings.initial_delay_seconds > 0:
            log.info("[%s] waiting %ss for transcript to be generated", cid, settings.initial_delay_seconds)
            await asyncio.sleep(settings.initial_delay_seconds)

        transcript_data, summary_data = await asyncio.gather(
            wati.wait_for_transcript(call_id), wati.wait_for_summary(call_id)
        )
        if not transcript_data:
            log.error("[%s] no transcript available - stopping", cid)
            return None

        transcript_text = transcript_to_text(transcript_data)
        summary_text = summary_to_text(summary_data)
        if not summary_text:
            log.warning("[%s] no summary available - continuing with transcript only", cid)

        log.info("[%s] sending %d transcript segments to %s (%s)",
                 cid, len(transcript_data.get("transcript", [])),
                 settings.openai_base_url or "OpenAI", settings.openai_model)
        started_at, ended_at, business_number = _call_timing(payload)
        insights, dialled = await asyncio.gather(
            analyzer.analyze(transcript_text, summary_text, _call_metadata(payload)),
            wati.find_contact_number(call_id, started_at, ended_at, business_number),
        )

        # The number from Wati's call history is the one actually called, so it wins.
        # If the caller mentioned a different number on the call, keep it as a note.
        notes = []
        spoken = insights.phone_number
        if dialled:
            insights = insights.model_copy(update={"phone_number": dialled})
            if spoken and _digits(spoken) != _digits(dialled):
                notes.append(f"Phone mentioned on call: {spoken}")

        # Email clean-up: spoken numbers -> digits, garbled Gmail domains -> gmail.com
        insights = insights.model_copy(update={"email": clean_email(insights.email)})

        push_result = await push_lead(insights, call_id, settings, extra_notes=notes)
        _emit(payload, insights, summary_text, settings, push_result)
        return insights
    except Exception:
        log.exception("[%s] pipeline failed", cid)
        return None
    finally:
        if owns_wati and wati is not None:
            await wati.aclose()


def missing_settings(settings: Settings) -> list[str]:
    """Names of required keys that are empty or still placeholders."""
    missing = []
    for env_name, value in (("WATI_API_TOKEN", settings.wati_api_token),
                            ("OPENAI_API_KEY", settings.openai_api_key)):
        if not value or value.startswith("replace-with"):
            missing.append(env_name)
    return missing


def _push_line(push_result: dict | None) -> str:
    if not push_result:
        return "-"
    if push_result["status"] == "sent":
        return f"sent (HTTP {push_result['http_status']})"
    if push_result["status"] == "skipped":
        return f"skipped ({push_result['reason']})"
    return f"FAILED ({push_result.get('error')})"


def _emit(payload: CallWebhookPayload, insights: LeadInsights, summary_text: str | None, settings: Settings,
          push_result: dict | None = None) -> None:
    """Print a readable block to the terminal/log, and append a JSON line to output/results.jsonl."""
    i = insights
    block = "\n".join([
        "",
        "=" * 72,
        f" POST-CALL INSIGHTS  |  {short(payload.call_id)}",
        "=" * 72,
        f" Lead          : {i.lead_temperature.upper()}  ({i.lead_score}/10)",
        f" Name          : {i.customer_name or '-'}",
        f" Email         : {i.email or '-'}",
        f" Phone         : {i.phone_number or '-'}",
        f" Country       : {i.country or '-'}",
        f" Sentiment     : {i.sentiment} - {i.sentiment_reason}",
        f" Query         : {i.query_category} - {i.query_summary}",
        f" Programs      : {', '.join(i.programs_of_interest) or '-'}",
        f" Signals       : {'; '.join(i.interest_signals) or '-'}",
        f" Concerns      : {'; '.join(i.concerns_or_objections) or '-'}",
        f" Why this score: {i.score_reasoning}",
        f" Next action   : {i.recommended_next_action}",
        f" Lead API      : {_push_line(push_result)}",
        "=" * 72,
    ])
    log.info(block)

    record = {
        "processed_at": datetime.now(timezone.utc).isoformat(),
        "call_id": payload.call_id,
        "call_duration_seconds": payload.file_metadata.duration_seconds if payload.file_metadata else None,
        "call_created_at": payload.file_metadata.created_at if payload.file_metadata else None,
        "insights": insights.model_dump(),
        "wati_summary": summary_text,
        "lead_push": push_result,
    }
    settings.results_file.parent.mkdir(parents=True, exist_ok=True)
    with settings.results_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    log.info("[%s] saved to %s", short(payload.call_id), settings.results_file)