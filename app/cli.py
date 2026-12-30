"""Run the pipeline for one call straight from the terminal, without the webhook or the wait.

    python -m app.cli <call_id>

If logs/webhooks_raw.jsonl has a webhook for this call, it's reused, so the run sees the same call
times and business number as the live webhook did (used for the phone lookup).
"""
import asyncio
import json
import sys

from app.config import get_settings
from app.logging_setup import setup_logging
from app.models import CallWebhookPayload
from app.pipeline import run_pipeline


def _payload_from_saved_webhook(call_id: str) -> CallWebhookPayload:
    raw_file = get_settings().raw_webhook_file
    best = None
    if raw_file.exists():
        for line in raw_file.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
                if rec.get("call_id") != call_id:
                    continue
                body = json.loads(rec["body"])
                session = body.get("session") or {}
                # Prefer the most complete event (the one with ended_at)
                attempts = session.get("attempts") or [{}]
                score = (1 if attempts[-1].get("ended_at") else 0, session.get("session_revision") or 0)
                if best is None or score >= best[0]:
                    best = (score, body)
            except (ValueError, KeyError, AttributeError, IndexError):
                continue
    if best:
        print(f"Using saved webhook for this call from {raw_file.name}")
        try:
            return CallWebhookPayload.model_validate({**best[1], "call_id": call_id})
        except ValueError:
            pass
    return CallWebhookPayload(call_id=call_id)


def main() -> None:
    if len(sys.argv) != 2:
        print("usage: python -m app.cli <call_id>")
        sys.exit(1)
    setup_logging()
    payload = _payload_from_saved_webhook(sys.argv[1])
    result = asyncio.run(run_pipeline(payload, skip_initial_delay=True))
    sys.exit(0 if result else 1)


if __name__ == "__main__":
    main()