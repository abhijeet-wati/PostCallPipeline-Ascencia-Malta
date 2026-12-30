"""FastAPI app: receives call webhooks, always returns 200 at once, processes finished calls in the background.

Every incoming webhook is saved raw (headers + body) to logs/webhooks_raw.jsonl, so we can see exactly
what the sender posts. Only events that carry a Wati call id and look like "call is over" start the pipeline.
"""
import json
import logging
import secrets
from datetime import datetime, timezone

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from pydantic import ValidationError

from app.config import get_settings
from app.logging_setup import setup_logging
from app.models import CallWebhookPayload
from app.pipeline import claim_call, missing_settings, run_pipeline
from app.wati_client import short
from app.webhook_utils import FINAL, NO_CONVERSATION, NOT_YET, classify_event, find_call_id, find_session_id, probe_signature

setup_logging()
log = logging.getLogger("webhook")

app = FastAPI(title="Ascencia Malta - Post-call pipeline", version="0.2.0")

_missing = missing_settings(get_settings())
if _missing:
    log.warning("%s not set - webhooks will be acknowledged but not processed. Fill in .env.",
                ", ".join(_missing))


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


def _save_raw(headers: dict, body: bytes, note: dict) -> None:
    settings = get_settings()
    settings.raw_webhook_file.parent.mkdir(parents=True, exist_ok=True)
    record = {"received_at": datetime.now(timezone.utc).isoformat(), **note,
              "headers": headers, "body": body.decode("utf-8", errors="replace")}
    with settings.raw_webhook_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


@app.post("/webhooks/call-completed")
async def call_completed(request: Request, background_tasks: BackgroundTasks) -> dict:
    settings = get_settings()
    body = await request.body()
    headers = dict(request.headers)

    # Old-style shared secret (header equality). Leave WEBHOOK_SECRET empty for Wati/outbound webhooks.
    if settings.webhook_secret and not secrets.compare_digest(
        headers.get("x-webhook-secret", ""), settings.webhook_secret
    ):
        raise HTTPException(status_code=401, detail="invalid webhook secret")

    # Signing secret (whsec_...): for now, only report whether the signature checks out.
    signature = None
    if settings.webhook_signing_secret:
        signature = probe_signature(settings.webhook_signing_secret, headers, body)
        if signature:
            log.info("signature verified (%s)", signature)
        else:
            log.warning("signature NOT verified - not rejecting yet; headers saved to %s",
                        settings.raw_webhook_file.name)

    try:
        data = json.loads(body or b"{}")
    except json.JSONDecodeError:
        _save_raw(headers, body, {"action": "ignored: not JSON"})
        log.warning("webhook body is not JSON - saved raw, ignoring")
        return {"status": "ignored", "reason": "not json"}
    if not isinstance(data, dict):
        _save_raw(headers, body, {"action": "ignored: JSON is not an object"})
        return {"status": "ignored", "reason": "unexpected json"}

    call_id = find_call_id(data)
    session_id = find_session_id(data)
    kind, event = classify_event(data)
    ref = short(call_id) if call_id else f"session {session_id}" if session_id else "no id"

    if kind == NOT_YET:
        action = "stored: call not finished yet"
    elif kind == NO_CONVERSATION:
        action = "stored: call ended without a conversation"
    elif kind != FINAL:
        action = "stored: unrecognised status"
    elif not call_id:
        action = "stored: call over but no call_id"
    elif not claim_call(call_id):
        action = "ignored: duplicate"
    else:
        action = "queued"
    _save_raw(headers, body, {"action": action, "event": event, "call_id": call_id,
                              "session_id": session_id, "signature": signature})
    log.info("[%s] webhook event=%s -> %s", ref, event or "-", action)

    if action != "queued":
        return {"status": "accepted", "action": action, "call_id": call_id, "session_id": session_id}

    try:
        payload = CallWebhookPayload.model_validate({**data, "call_id": call_id})
    except ValidationError:
        payload = CallWebhookPayload(call_id=call_id)  # unfamiliar shape: keep just the id
    background_tasks.add_task(run_pipeline, payload)
    return {"status": "accepted", "action": "queued", "call_id": call_id}