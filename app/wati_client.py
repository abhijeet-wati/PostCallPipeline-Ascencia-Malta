"""Wati Public API v3: fetch a call's transcript and summary, waiting until they are ready."""
import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

import httpx

from app.config import Settings

log = logging.getLogger("wati")

# Statuses that mean "not ready yet, keep polling"
PENDING_STATUSES = {"pending", "processing", "in_progress", "queued", "not_ready", None}
# Statuses that mean "this will never be ready"
FAILED_STATUSES = {"failed", "error", "unavailable"}
# HTTP codes that mean "not ready yet" rather than a real error
RETRYABLE_HTTP = {202, 404, 409, 425, 429, 500, 502, 503, 504}


class WatiError(Exception):
    pass


class WatiClient:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None):
        self.settings = settings
        self._client = client or httpx.AsyncClient(
            base_url=settings.wati_api_base_url.rstrip("/"),
            timeout=settings.http_timeout_seconds,
            headers={
                "accept": "application/json",
                "Authorization": f"Bearer {settings.wati_api_token}",
            },
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    def _path(self, call_id: str, resource: str) -> str:
        # Keep '=' as-is (as in Wati's own examples); escape '/' and '+' which base64 ids can contain
        return f"/api/ext/v3/calls/{quote(call_id, safe='=')}/{resource}"

    async def _get(self, call_id: str, resource: str) -> tuple[int, dict[str, Any] | None]:
        resp = await self._client.get(self._path(call_id, resource))
        if resp.status_code in (401, 403):
            raise WatiError(f"Wati auth failed ({resp.status_code}) - check WATI_API_TOKEN")
        if resp.status_code == 200:
            return 200, resp.json()
        return resp.status_code, None

    async def _poll(self, call_id: str, resource: str, is_ready) -> dict[str, Any] | None:
        s = self.settings
        for attempt in range(1, s.max_poll_attempts + 1):
            try:
                status_code, data = await self._get(call_id, resource)
            except httpx.HTTPError as exc:
                status_code, data = None, None
                log.warning("[%s] %s request error: %s", short(call_id), resource, exc)

            if data is not None:
                status = (data.get("status") or "").lower() or None
                if status in FAILED_STATUSES:
                    log.error("[%s] %s status=%s - giving up", short(call_id), resource, status)
                    return None
                if is_ready(data):
                    log.info("[%s] %s ready (attempt %d)", short(call_id), resource, attempt)
                    return data
                log.info("[%s] %s not ready (status=%s), attempt %d/%d",
                         short(call_id), resource, status, attempt, s.max_poll_attempts)
            elif status_code is not None and status_code not in RETRYABLE_HTTP:
                raise WatiError(f"Unexpected HTTP {status_code} fetching {resource}")
            else:
                log.info("[%s] %s not available yet (HTTP %s), attempt %d/%d",
                         short(call_id), resource, status_code, attempt, s.max_poll_attempts)

            if attempt < s.max_poll_attempts:
                await asyncio.sleep(s.poll_interval_seconds)

        log.error("[%s] %s still not ready after %d attempts", short(call_id), resource, s.max_poll_attempts)
        return None

    async def wait_for_transcript(self, call_id: str) -> dict[str, Any] | None:
        return await self._poll(
            call_id, "transcript",
            lambda d: (d.get("status") or "").lower() == "completed" and bool(d.get("transcript")),
        )

    async def wait_for_summary(self, call_id: str) -> dict[str, Any] | None:
        return await self._poll(
            call_id, "summary",
            lambda d: (d.get("status") or "").lower() == "completed" and bool(d.get("summary_data")),
        )


    async def find_contact_number(
        self,
        call_id: str,
        started_at: str | None = None,
        ended_at: str | None = None,
        business_number: str | None = None,
    ) -> str | None:
        """Look up the customer's phone number for a call in Wati's call history.

        Lists calls in a small time window around the call (from the webhook's timestamps), finds the
        record with this call_id, and returns the phone number in it that isn't the business number.
        Returns None if anything goes wrong; never raises.
        """
        s = self.settings
        try:
            start, end = _lookup_window(started_at, ended_at, s.call_lookup_window_minutes)
            for page in range(s.call_lookup_max_pages):
                resp = await self._client.get("/api/ext/v3/calls", params={
                    "start_date": start, "end_date": end, "limit": 100, "offset": page * 100,
                })
                if resp.status_code != 200:
                    log.warning("[%s] call history lookup failed (HTTP %s)", short(call_id), resp.status_code)
                    return None
                data = resp.json().get("data") or []
                for record in data:
                    if record.get("call_id") == call_id:
                        number = _contact_number(_flatten_record(record), business_number)
                        log.info("[%s] phone from Wati call history: %s", short(call_id), number or "not found in record")
                        return number
                if len(data) < 100:
                    break
            log.info("[%s] call not found in Wati call history (%s to %s)", short(call_id), start, end)
        except Exception as exc:  # the lookup is optional: never break the pipeline
            log.warning("[%s] call history lookup error: %s", short(call_id), exc)
        return None


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _lookup_window(started_at: str | None, ended_at: str | None, minutes: float) -> tuple[str, str]:
    """RFC3339 start/end around the call. Without timestamps (e.g. the CLI), the last 7 days."""
    start = _parse_time(started_at)
    end = _parse_time(ended_at) or start
    if start is None:
        now = datetime.now(timezone.utc)
        start, end = now - timedelta(days=7), now
    pad = timedelta(minutes=minutes)
    fmt = lambda t: (t.astimezone(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    return fmt(start - pad), fmt(end + pad)


_PHONE = re.compile(r"^\+?\d{8,15}$")
# Keys to prefer, in order, depending on the call's direction
_PREFER = {
    "outbound": ("to_number", "to", "recipient_number", "contact_number", "contact_phone", "wa_id", "from_number"),
    "inbound": ("from_number", "from", "contact_number", "contact_phone", "wa_id", "to_number"),
}


def _flatten_record(record: dict[str, Any]) -> dict[str, Any]:
    """Fields from the record itself and from its metadata object, so to_number is found in either place."""
    flat = {k: v for k, v in record.items() if not isinstance(v, (dict, list))}
    meta = record.get("metadata")
    if isinstance(meta, dict):
        flat.update({k: v for k, v in meta.items() if not isinstance(v, (dict, list))})
    return flat


def _digits(value: str | None) -> str:
    return re.sub(r"\D", "", value or "")


def _contact_number(metadata: dict[str, Any], business_number: str | None) -> str | None:
    """The phone number in a call record that isn't the business number, as +digits."""
    business = _digits(business_number)
    candidates = {k: v for k, v in metadata.items() if isinstance(v, str) and _PHONE.match(v.strip())}
    direction = str(metadata.get("direction") or "").lower()
    order = list(_PREFER.get(direction, _PREFER["outbound"])) + [k for k in candidates if k not in sum(_PREFER.values(), ())]
    for key in order:
        value = candidates.get(key)
        if value and _digits(value) != business:
            return "+" + _digits(value)
    return None


def short(call_id: str) -> str:
    """Shortened call id for readable log lines."""
    return call_id if len(call_id) <= 24 else f"{call_id[:14]}…{call_id[-8:]}"


def transcript_to_text(transcript_data: dict[str, Any]) -> str:
    """Turn Wati's speaker-separated segments into a readable dialogue."""
    labels = {"operator": "Agent", "contact": "Caller"}
    lines = []
    for seg in transcript_data.get("transcript") or []:
        speaker = labels.get(seg.get("speaker"), seg.get("speaker") or "Unknown")
        start = seg.get("start_time_seconds")
        ts = f"[{int(start // 60):02d}:{int(start % 60):02d}] " if isinstance(start, (int, float)) else ""
        lines.append(f"{ts}{speaker}: {seg.get('text', '').strip()}")
    return "\n".join(lines)


def summary_to_text(summary_data: dict[str, Any] | None) -> str | None:
    if not summary_data:
        return None
    inner = summary_data.get("summary_data")
    if isinstance(inner, dict):
        return inner.get("summary") or None
    if isinstance(inner, str):
        return inner
    return None