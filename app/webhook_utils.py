"""Helpers for incoming webhooks whose exact format we haven't confirmed yet.

- find_call_id(): finds the Wati call id ("wacid....") wherever it sits in the payload
- classify_event(): decides whether this event means the call is over
- probe_signature(): tries the common HMAC signing schemes and reports which one matches
"""
import base64
import binascii
import re
import hashlib
import hmac
from typing import Any

CALL_ID_KEYS = ("call_id", "callId", "wa_call_id", "waCallId", "wacid")
EVENT_KEYS = ("event", "event_type", "eventType", "type", "status", "call_status", "callStatus", "state")
SESSION_KEYS = ("session_id", "sessionId")
NESTED_KEYS = ("data", "payload", "call", "event_data", "details")

# Whole words (after splitting on '.', '_', '-', spaces and camelCase)
FINAL_WORDS = {"completed", "complete", "ended", "end", "finished", "finish", "disconnected",
               "hangup", "hung", "terminated", "done", "postcall", "transcript", "summary", "recording"}
NOT_YET_WORDS = {"start", "started", "starting", "ringing", "ring", "initiated", "initiating", "queued",
                 "dialing", "dialling", "pending", "progress", "answered", "connected", "connecting", "created"}
NO_CONVERSATION_WORDS = {"failed", "failure", "busy", "cancelled", "canceled", "rejected", "missed",
                         "unanswered", "noanswer", "declined", "error", "expired", "timeout"}

FINAL, NOT_YET, NO_CONVERSATION, UNKNOWN = "final", "not_yet", "no_conversation", "unknown"


def _dicts(data: dict) -> list[dict]:
    """The payload itself plus the usual nested objects."""
    out = [data]
    for k in NESTED_KEYS:
        if isinstance(data.get(k), dict):
            out.append(data[k])
    return out


def _first(data: dict, keys) -> Any:
    for d in _dicts(data):
        for k in keys:
            if d.get(k) not in (None, ""):
                return d[k]
    return None


def _scan_for_wacid(obj: Any) -> str | None:
    if isinstance(obj, str) and obj.startswith("wacid."):
        return obj
    if isinstance(obj, dict):
        obj = list(obj.values())
    if isinstance(obj, list):
        for v in obj:
            found = _scan_for_wacid(v)
            if found:
                return found
    return None


def find_call_id(data: dict) -> str | None:
    value = _first(data, CALL_ID_KEYS)
    if isinstance(value, str) and value:
        return value
    return _scan_for_wacid(data)


def find_session_id(data: dict) -> str | None:
    value = _first(data, SESSION_KEYS)
    return str(value) if value is not None else None


def event_values(data: dict) -> list[str]:
    """Every status/event-like string in the payload (top level and usual nested objects)."""
    values = []
    for d in _dicts(data):
        for k in EVENT_KEYS:
            if isinstance(d.get(k), str) and d[k]:
                values.append(d[k])
    return values


def _words(value: str) -> set[str]:
    value = re.sub(r"([a-z])([A-Z])", r"\1_\2", value).lower()  # callCompleted -> call_completed
    words = set(re.split(r"[^a-z]+", value)) - {""}
    if {"no", "answer"} <= words:
        words.add("noanswer")
    if {"post", "call"} <= words:
        words.add("postcall")
    return words


def classify_event(data: dict) -> tuple[str, str | None]:
    """Returns (FINAL | NOT_YET | NO_CONVERSATION | UNKNOWN, readable event text)."""
    values = event_values(data)
    text = " / ".join(values) or None
    if not values:
        return FINAL, None  # no status at all, like Wati's post-call payload
    words = set().union(*(_words(v) for v in values))
    if words & NO_CONVERSATION_WORDS:
        return NO_CONVERSATION, text
    if words & NOT_YET_WORDS and not words & {"completed", "ended", "finished", "disconnected", "terminated"}:
        return NOT_YET, text
    if words & FINAL_WORDS:
        return FINAL, text
    return UNKNOWN, text


# ---------- signature probing ----------

def _key_candidates(secret: str) -> list[tuple[str, bytes]]:
    raw = secret.split("_", 1)[1] if secret.startswith("whsec_") else secret
    keys = [("full secret as text", secret.encode()), ("secret after whsec_ as text", raw.encode())]
    try:
        keys.append(("secret after whsec_ hex-decoded", binascii.unhexlify(raw)))
    except (binascii.Error, ValueError):
        pass
    try:
        keys.append(("secret after whsec_ base64-decoded", base64.b64decode(raw, validate=True)))
    except (binascii.Error, ValueError):
        pass
    return keys


def _signature_values(headers: dict[str, str]) -> list[tuple[str, str]]:
    """(header name, candidate signature) pairs from any header that looks like a signature."""
    out = []
    for name, value in headers.items():
        if "signature" not in name and "sig" not in name.split("-"):
            continue
        for part in value.replace(" ", ",").split(","):
            part = part.strip()
            if not part or part in ("v1", "v1a"):
                continue
            if "=" in part and part.split("=", 1)[0] in ("v1", "sha256", "s", "sig"):
                part = part.split("=", 1)[1]
            elif part.startswith("t="):
                continue
            out.append((name, part))
    return out


def _timestamps(headers: dict[str, str]) -> list[str]:
    ts = [headers[h] for h in ("webhook-timestamp", "svix-timestamp", "x-timestamp",
                                 "x-webhook-timestamp", "x-signature-timestamp") if h in headers]
    for name, value in headers.items():
        if "signature" in name:
            for part in value.split(","):
                if part.strip().startswith("t="):
                    ts.append(part.strip()[2:])
    return ts


def probe_signature(secret: str, headers: dict[str, str], body: bytes) -> str | None:
    """Returns a description of the scheme that matches, or None if nothing matched."""
    headers = {k.lower(): v for k, v in headers.items()}
    sigs = _signature_values(headers)
    if not sigs:
        return None

    messages: list[tuple[str, bytes]] = [("body", body)]
    for ts in _timestamps(headers):
        messages.append((f"'{{timestamp}}.{{body}}'", f"{ts}.".encode() + body))
        for id_header in ("webhook-id", "svix-id", "x-webhook-id"):
            if id_header in headers:
                messages.append((f"'{{{id_header}}}.{{timestamp}}.{{body}}'",
                                 f"{headers[id_header]}.{ts}.".encode() + body))

    for key_desc, key in _key_candidates(secret):
        for msg_desc, msg in messages:
            digest = hmac.new(key, msg, hashlib.sha256).digest()
            encodings = {"hex": digest.hex(), "base64": base64.b64encode(digest).decode(),
                         "base64url": base64.urlsafe_b64encode(digest).decode().rstrip("=")}
            for header, sig in sigs:
                for enc, expected in encodings.items():
                    if hmac.compare_digest(sig.rstrip("="), expected.rstrip("=")):
                        return f"header {header}: HMAC-SHA256 of {msg_desc}, key = {key_desc}, {enc}"
    return None