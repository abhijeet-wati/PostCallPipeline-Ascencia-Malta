"""Offline tests: Wati is mocked with respx, OpenAI with a fake analyzer. No keys needed."""
import asyncio
import json

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app import main as main_module
from app.analyzer import enforce_score_band
from app.config import Settings
from app.models import CallWebhookPayload, LeadInsights
from app.pipeline import run_pipeline
from app.wati_client import WatiClient, transcript_to_text

BASE = "https://wati.test"
CALL_ID = "wacid.TEST+abc/def=="
ENC = "wacid.TEST%2Babc%2Fdef=="

TRANSCRIPT_READY = {
    "call_id": CALL_ID,
    "status": "completed",
    "transcript": [
        {"speaker": "operator", "start_time_seconds": 1.0, "end_time_seconds": 3.0, "text": "Hello, how can I help?"},
        {"speaker": "contact", "start_time_seconds": 65.2, "end_time_seconds": 70.0, "text": "What are the MSc fees?"},
    ],
}
SUMMARY_READY = {"call_id": CALL_ID, "status": "completed", "summary_data": {"summary": "Caller asked about fees."}}


def make_insights(**over) -> LeadInsights:
    base = dict(
        customer_name="Test", email="t@example.com", email_confidence="high", phone_number=None,
        country="India", sentiment="positive", sentiment_reason="Engaged", query_category="Fees",
        query_summary="Asked about MSc fees", programs_of_interest=["MSc"], questions_asked=["Fees?"],
        interest_signals=["asked about fees"], concerns_or_objections=[], lead_temperature="hot",
        lead_score=9, score_reasoning="Asked fees and agreed to apply", recommended_next_action="Send application link",
    )
    base.update(over)
    return LeadInsights(**base)


class FakeAnalyzer:
    def __init__(self):
        self.calls = []

    async def analyze(self, transcript_text, summary_text, call_metadata):
        self.calls.append((transcript_text, summary_text, call_metadata))
        return make_insights()


@pytest.fixture
def settings(tmp_path):
    return Settings(
        wati_api_base_url=BASE, wati_api_token="t", openai_api_key="k",
        initial_delay_seconds=0, poll_interval_seconds=0, max_poll_attempts=3,
        log_file=tmp_path / "pipeline.log", results_file=tmp_path / "results.jsonl",
    )


@respx.mock
def test_pipeline_polls_until_ready_and_writes_result(settings):
    respx.get(f"{BASE}/api/ext/v3/calls/{ENC}/transcript").mock(side_effect=[
        httpx.Response(404),
        httpx.Response(200, json={"call_id": CALL_ID, "status": "processing", "transcript": []}),
        httpx.Response(200, json=TRANSCRIPT_READY),
    ])
    respx.get(f"{BASE}/api/ext/v3/calls/{ENC}/summary").mock(return_value=httpx.Response(200, json=SUMMARY_READY))

    analyzer = FakeAnalyzer()
    payload = CallWebhookPayload(call_id=CALL_ID, recording_status="available",
                                 file_metadata={"duration_seconds": 310.0})
    result = asyncio.run(run_pipeline(payload, settings=settings, wati=WatiClient(settings), analyzer=analyzer))

    assert result is not None and result.lead_temperature == "hot"
    transcript_text, summary_text, meta = analyzer.calls[0]
    assert "[01:05] Caller: What are the MSc fees?" in transcript_text
    assert summary_text == "Caller asked about fees."
    assert meta["duration_seconds"] == 310.0
    record = json.loads(settings.results_file.read_text().strip())
    assert record["call_id"] == CALL_ID and record["insights"]["lead_score"] == 9


@respx.mock
def test_pipeline_continues_without_summary(settings):
    respx.get(f"{BASE}/api/ext/v3/calls/{ENC}/transcript").mock(return_value=httpx.Response(200, json=TRANSCRIPT_READY))
    respx.get(f"{BASE}/api/ext/v3/calls/{ENC}/summary").mock(
        return_value=httpx.Response(200, json={"status": "processing", "summary_data": None}))
    analyzer = FakeAnalyzer()
    result = asyncio.run(run_pipeline(CallWebhookPayload(call_id=CALL_ID), settings=settings,
                                      wati=WatiClient(settings), analyzer=analyzer))
    assert result is not None
    assert analyzer.calls[0][1] is None


@respx.mock
def test_pipeline_stops_on_auth_error(settings):
    respx.get(f"{BASE}/api/ext/v3/calls/{ENC}/transcript").mock(return_value=httpx.Response(401))
    respx.get(f"{BASE}/api/ext/v3/calls/{ENC}/summary").mock(return_value=httpx.Response(401))
    analyzer = FakeAnalyzer()
    result = asyncio.run(run_pipeline(CallWebhookPayload(call_id=CALL_ID), settings=settings,
                                      wati=WatiClient(settings), analyzer=analyzer))
    assert result is None and analyzer.calls == []


@pytest.fixture
def webhook_client(monkeypatch, tmp_path):
    """TestClient with the pipeline stubbed out and settings pointed at tmp files."""
    queued = []

    async def fake_pipeline(payload):
        queued.append(payload.call_id)

    s = Settings(wati_api_token="t", openai_api_key="k", webhook_signing_secret=SIGNING_SECRET,
                 log_file=tmp_path / "l.log", results_file=tmp_path / "r.jsonl",
                 raw_webhook_file=tmp_path / "raw.jsonl")
    monkeypatch.setattr(main_module, "run_pipeline", fake_pipeline)
    monkeypatch.setattr(main_module, "get_settings", lambda: s)
    return TestClient(main_module.app), queued, s


SIGNING_SECRET = "whsec_" + "ab" * 32


def test_webhook_acks_immediately_and_dedupes(webhook_client):
    client, queued, _ = webhook_client
    body = {"call_id": "wacid.dedupe-test==", "recording_status": "available"}
    r1 = client.post("/webhooks/call-completed", json=body)
    r2 = client.post("/webhooks/call-completed", json=body)
    assert r1.status_code == 200 and r1.json()["action"] == "queued"
    assert r2.status_code == 200 and r2.json()["action"] == "ignored: duplicate"
    assert queued == ["wacid.dedupe-test=="]


def test_status_events_are_stored_not_processed(webhook_client):
    client, queued, s = webhook_client
    r1 = client.post("/webhooks/call-completed", json={"event": "call.ringing", "session_id": "s1"})
    r2 = client.post("/webhooks/call-completed",
                     json={"event": "call.started", "data": {"session_id": "s1", "call_id": "wacid.status=="}})
    r3 = client.post("/webhooks/call-completed",
                     json={"event": "call.ended", "data": {"session_id": "s1", "call_id": "wacid.status=="}})
    assert [r.status_code for r in (r1, r2, r3)] == [200, 200, 200]
    assert r1.json()["action"] == "stored: call not finished yet"
    assert r2.json()["action"] == "stored: call not finished yet"
    assert r3.json()["action"] == "queued"
    assert queued == ["wacid.status=="]
    raw = [json.loads(l) for l in s.raw_webhook_file.read_text().splitlines()]
    assert len(raw) == 3 and raw[0]["session_id"] == "s1"


@pytest.mark.parametrize("payload, expected", [
    ({"status": "completed"}, "final"),
    ({"call_status": "COMPLETED"}, "final"),
    ({"type": "status_update", "status": "completed"}, "final"),
    ({"event": "call.ended"}, "final"),
    ({"event": "callCompleted"}, "final"),
    ({"data": {"status": "completed"}}, "final"),
    ({"event": "transcript.ready"}, "final"),
    ({"recording_status": "available"}, "final"),          # Wati post-call payload (no status key)
    ({"status": "pending"}, "not_yet"),                   # must not match 'end'
    ({"status": "in_progress"}, "not_yet"),
    ({"status": "ringing"}, "not_yet"),
    ({"event": "call.started"}, "not_yet"),
    ({"event": "recording.started"}, "not_yet"),
    ({"status": "answered"}, "not_yet"),
    ({"status": "failed"}, "no_conversation"),
    ({"status": "no_answer"}, "no_conversation"),
    ({"status": "busy"}, "no_conversation"),
    ({"status": "completed", "reason": "x"}, "final"),
    ({"status": "something_new"}, "unknown"),
])
def test_classify_event(payload, expected):
    from app.webhook_utils import classify_event
    assert classify_event(payload)[0] == expected


def test_completed_status_without_call_id_is_stored(webhook_client):
    client, queued, _ = webhook_client
    r = client.post("/webhooks/call-completed", json={"status": "completed", "session_id": "s9"})
    assert r.json()["action"] == "stored: call over but no call_id" and queued == []


def test_failed_call_is_not_analysed(webhook_client):
    client, queued, _ = webhook_client
    r = client.post("/webhooks/call-completed", json={"status": "failed", "call_id": "wacid.failed=="})
    assert r.json()["action"] == "stored: call ended without a conversation" and queued == []


def test_call_id_found_anywhere(webhook_client):
    client, queued, _ = webhook_client
    r = client.post("/webhooks/call-completed", json={"status": "completed", "result": {"ids": ["x", "wacid.deep=="]}})
    assert r.json()["action"] == "queued" and queued == ["wacid.deep=="]


def test_non_json_body_is_ignored_with_200(webhook_client):
    client, queued, _ = webhook_client
    r = client.post("/webhooks/call-completed", content=b"not json", headers={"content-type": "text/plain"})
    assert r.status_code == 200 and r.json()["status"] == "ignored" and queued == []


def _hmac(key: bytes, msg: bytes) -> bytes:
    import hashlib, hmac as _h
    return _h.new(key, msg, hashlib.sha256).digest()


def test_probe_signature_simple_body_hex():
    from app.webhook_utils import probe_signature
    body = b'{"event":"call.ended"}'
    sig = _hmac(SIGNING_SECRET.encode(), body).hex()
    found = probe_signature(SIGNING_SECRET, {"X-Webhook-Signature": f"sha256={sig}"}, body)
    assert found and "full secret as text" in found and "hex" in found


def test_probe_signature_standard_webhooks():
    import base64
    from app.webhook_utils import probe_signature
    body = b'{"event":"call.ended"}'
    key = bytes.fromhex(SIGNING_SECRET.split("_", 1)[1])
    sig = base64.b64encode(_hmac(key, b"msg_1.1700000000." + body)).decode()
    headers = {"webhook-id": "msg_1", "webhook-timestamp": "1700000000", "webhook-signature": f"v1,{sig}"}
    found = probe_signature(SIGNING_SECRET, headers, body)
    assert found and "hex-decoded" in found and "webhook-id" in found


def test_probe_signature_wrong_secret():
    from app.webhook_utils import probe_signature
    body = b"{}"
    sig = _hmac(b"other", body).hex()
    assert probe_signature(SIGNING_SECRET, {"x-signature": sig}, body) is None


def test_score_clamped_to_temperature_band():
    assert enforce_score_band(make_insights(lead_temperature="cold", lead_score=8)).lead_score == 3
    assert enforce_score_band(make_insights(lead_temperature="warm", lead_score=5)).lead_score == 5
    assert enforce_score_band(make_insights(lead_temperature="hot", lead_score=6)).lead_score == 8


def test_schema_is_valid_for_openai_structured_outputs():
    from openai.lib._pydantic import to_strict_json_schema
    schema = to_strict_json_schema(LeadInsights)
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(LeadInsights.model_fields)


def test_transcript_to_text_labels_speakers():
    text = transcript_to_text(TRANSCRIPT_READY)
    assert text.splitlines()[0] == "[00:01] Agent: Hello, how can I help?"


# ---------- OpenAI-compatible gateway (chat completions) ----------

GW = "https://gw.test/v1"


def _chat_response(content: str) -> dict:
    return {"id": "c1", "object": "chat.completion", "created": 0, "model": "openai/gpt-4.1-mini",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": content, "refusal": None}}]}


def _gateway_analyzer(tmp_path):
    """Real LeadAnalyzer built from settings, on a plain httpx client so respx can intercept it."""
    from app.analyzer import LeadAnalyzer
    analyzer = LeadAnalyzer(_gateway_settings(tmp_path))
    analyzer.client = analyzer.client.with_options(http_client=httpx.AsyncClient(), max_retries=0)
    return analyzer


def _gateway_settings(tmp_path):
    return Settings(openai_api_key="k", openai_base_url=GW, openai_model="openai/gpt-4.1-mini",
                    log_file=tmp_path / "l.log", results_file=tmp_path / "r.jsonl")


@respx.mock
def test_analyzer_uses_base_url_and_strict_schema(tmp_path):
    route = respx.post(f"{GW}/chat/completions").mock(
        return_value=httpx.Response(200, json=_chat_response(make_insights(lead_score=12).model_dump_json())))
    result = asyncio.run(_gateway_analyzer(tmp_path).analyze("Caller: hi", None, {}))
    assert result.lead_score == 10  # clamped into hot band
    sent = json.loads(route.calls[0].request.content)
    assert sent["model"] == "openai/gpt-4.1-mini"
    assert sent["response_format"]["type"] == "json_schema" and sent["response_format"]["json_schema"]["strict"]


@respx.mock
def test_analyzer_falls_back_to_json_mode(tmp_path):
    route = respx.post(f"{GW}/chat/completions").mock(side_effect=[
        httpx.Response(400, json={"error": {"message": "response_format json_schema not supported"}}),
        httpx.Response(200, json=_chat_response("```json\n" + make_insights(lead_temperature="warm", lead_score=5).model_dump_json() + "\n```")),
    ])
    result = asyncio.run(_gateway_analyzer(tmp_path).analyze("Caller: hi", None, {}))
    assert result.lead_temperature == "warm" and result.lead_score == 5
    assert json.loads(route.calls[1].request.content)["response_format"] == {"type": "json_object"}


# ---------- Lead API push ----------

LEAD_URL = "https://lead.test/aicalling/lead/"


def _lead_settings(tmp_path, **over):
    base = dict(wati_api_base_url=BASE, wati_api_token="t", openai_api_key="k",
                lead_api_url=LEAD_URL, lead_api_key="lead-key", lead_api_retry_seconds=0,
                initial_delay_seconds=0, poll_interval_seconds=0, max_poll_attempts=2,
                log_file=tmp_path / "l.log", results_file=tmp_path / "r.jsonl")
    base.update(over)
    return Settings(**base)


def test_lead_payload_mapping():
    from app.lead_push import build_lead_payload
    p = build_lead_payload(make_insights(programs_of_interest=["MSc Data Science", "MBA"], email_confidence="medium",
                                         concerns_or_objections=["Fees"]), "wacid.X==")
    assert p["name"] == "Test" and p["email"] == "t@example.com" and p["country"] == "India"
    assert p["interested_programme"] == "MSc Data Science, MBA"
    assert "phone" not in p  # empty optional fields are left out
    od = p["other_details"]
    assert "Lead: HOT (9/10)" in od and "Next step: Send application link" in od
    assert "Concerns: Fees" in od and "Call ID: wacid.X==" in od
    assert "please verify" not in od and "confidence" not in od  # no email notes


def test_lead_payload_minimal_call():
    from app.lead_push import build_lead_payload
    p = build_lead_payload(make_insights(customer_name=None, email=None, email_confidence="not_provided",
                                         country=None, programs_of_interest=[]), "wacid.Y==")
    assert set(p) == {"name", "other_details"} and p["name"] == "Unknown"


@respx.mock
def test_push_sends_header_and_json(tmp_path):
    from app.lead_push import push_lead
    route = respx.post(LEAD_URL).mock(return_value=httpx.Response(201, json={"ok": True}))
    r = asyncio.run(push_lead(make_insights(), "wacid.Z==", _lead_settings(tmp_path)))
    assert r["status"] == "sent" and r["http_status"] == 201
    req = route.calls[0].request
    assert req.headers["x-api-key"] == "lead-key" and req.headers["content-type"] == "application/json"
    assert json.loads(req.content)["name"] == "Test"


@respx.mock
def test_push_retries_on_server_error(tmp_path):
    from app.lead_push import push_lead
    route = respx.post(LEAD_URL).mock(side_effect=[httpx.Response(502), httpx.ConnectError("down"), httpx.Response(200)])
    r = asyncio.run(push_lead(make_insights(), "wacid.Z==", _lead_settings(tmp_path)))
    assert r["status"] == "sent" and r["attempts"] == 3 and route.call_count == 3


@respx.mock
def test_push_does_not_retry_client_error(tmp_path):
    from app.lead_push import push_lead
    route = respx.post(LEAD_URL).mock(return_value=httpx.Response(401, text="bad key"))
    r = asyncio.run(push_lead(make_insights(), "wacid.Z==", _lead_settings(tmp_path)))
    assert r["status"] == "failed" and "401" in r["error"] and route.call_count == 1


def test_push_skipped_without_url(tmp_path):
    from app.lead_push import push_lead
    r = asyncio.run(push_lead(make_insights(), "wacid.Z==", _lead_settings(tmp_path, lead_api_url="")))
    assert r["status"] == "skipped"


@respx.mock
def test_pipeline_pushes_lead_and_records_result(tmp_path):
    s = _lead_settings(tmp_path)
    respx.get(f"{BASE}/api/ext/v3/calls/{ENC}/transcript").mock(return_value=httpx.Response(200, json=TRANSCRIPT_READY))
    respx.get(f"{BASE}/api/ext/v3/calls/{ENC}/summary").mock(return_value=httpx.Response(200, json=SUMMARY_READY))
    respx.post(LEAD_URL).mock(return_value=httpx.Response(201))
    result = asyncio.run(run_pipeline(CallWebhookPayload(call_id=CALL_ID), settings=s,
                                      wati=WatiClient(s), analyzer=FakeAnalyzer()))
    assert result is not None
    record = json.loads(s.results_file.read_text().strip())
    assert record["lead_push"]["status"] == "sent" and record["lead_push"]["payload"]["name"] == "Test"


@respx.mock
def test_pipeline_still_saves_when_push_fails(tmp_path):
    s = _lead_settings(tmp_path, lead_api_max_attempts=2)
    respx.get(f"{BASE}/api/ext/v3/calls/{ENC}/transcript").mock(return_value=httpx.Response(200, json=TRANSCRIPT_READY))
    respx.get(f"{BASE}/api/ext/v3/calls/{ENC}/summary").mock(return_value=httpx.Response(200, json=SUMMARY_READY))
    respx.post(LEAD_URL).mock(return_value=httpx.Response(503))
    result = asyncio.run(run_pipeline(CallWebhookPayload(call_id=CALL_ID), settings=s,
                                      wati=WatiClient(s), analyzer=FakeAnalyzer()))
    assert result is not None
    assert json.loads(s.results_file.read_text().strip())["lead_push"]["status"] == "failed"


# ---------- Phone lookup in Wati call history ----------

ASTRA_CALL = "wacid.IRggMTVDQjQ2Njc5NTU4MUU5RjZGMDcwNDBGRjQxQUFDRkYcGAw5MTkyMjg4NDkwNTkVAgAVHAA="
ASTRA_ENC = ASTRA_CALL  # no '/' or '+' in this id


def _astra_payload():
    """Webhook-shaped payload, as main.py builds it from an Astra 'ended' event."""
    return CallWebhookPayload.model_validate({
        "call_id": ASTRA_CALL, "event": "ended",
        "session": {"call_metadata": {"business_phone_number": "+919228849059"},
                    "attempts": [{"call_id": ASTRA_CALL, "started_at": "2026-12-17T05:19:48.384Z",
                                  "ended_at": "2026-12-17T05:22:17Z", "outcome": "answered"}]},
    })


def _calls_page(*records):
    return {"status": "success", "data": list(records), "pagination": {"total_records": len(records)}}


def test_contact_number_skips_business_number():
    from app.wati_client import _contact_number
    # Outbound record where from_number is the business: pick the other number
    assert _contact_number({"direction": "outbound", "from_number": "919228849059", "to_number": "918630966711"},
                           "+919228849059") == "+918630966711"
    # Unknown field name: still finds the non-business number
    assert _contact_number({"direction": "outbound", "from_number": "919228849059", "customer": "918630966711"},
                           "+919228849059") == "+918630966711"
    # Inbound: from_number is the customer
    assert _contact_number({"direction": "inbound", "from_number": "919842194747"}, "13613373673") == "+919842194747"
    # Only the business number present: nothing
    assert _contact_number({"direction": "outbound", "from_number": "919228849059"}, "+919228849059") is None


@respx.mock
def test_find_contact_number_uses_time_window_and_matches_call_id(settings):
    route = respx.get(f"{BASE}/api/ext/v3/calls").mock(return_value=httpx.Response(200, json=_calls_page(
        {"call_id": "wacid.other==", "metadata": {"direction": "outbound", "to_number": "910000000000"}},
        {"call_id": ASTRA_CALL, "metadata": {"direction": "outbound", "from_number": "919228849059",
                                             "to_number": "918630966711"}},
    )))
    number = asyncio.run(WatiClient(settings).find_contact_number(
        ASTRA_CALL, "2026-12-17T05:19:48.384Z", "2026-12-17T05:22:17Z", "+919228849059"))
    assert number == "+918630966711"
    params = route.calls[0].request.url.params
    assert params["start_date"] == "2026-12-17T05:09:48Z" and params["end_date"] == "2026-12-17T05:32:17Z"


@respx.mock
def test_find_contact_number_pages_until_found(settings):
    first = [{"call_id": f"wacid.x{i}==", "metadata": {}} for i in range(100)]
    route = respx.get(f"{BASE}/api/ext/v3/calls").mock(side_effect=[
        httpx.Response(200, json=_calls_page(*first)),
        httpx.Response(200, json=_calls_page({"call_id": ASTRA_CALL, "metadata": {"to_number": "918630966711"}})),
    ])
    number = asyncio.run(WatiClient(settings).find_contact_number(ASTRA_CALL, "2026-12-17T05:19:48Z", None, None))
    assert number == "+918630966711" and route.call_count == 2
    assert route.calls[1].request.url.params["offset"] == "100"


@respx.mock
def test_find_contact_number_never_raises(settings):
    respx.get(f"{BASE}/api/ext/v3/calls").mock(side_effect=httpx.ConnectError("down"))
    assert asyncio.run(WatiClient(settings).find_contact_number(ASTRA_CALL)) is None
    respx.get(f"{BASE}/api/ext/v3/calls").mock(return_value=httpx.Response(500))
    assert asyncio.run(WatiClient(settings).find_contact_number(ASTRA_CALL)) is None


def _mock_astra_call(phone_record_meta):
    respx.get(f"{BASE}/api/ext/v3/calls/{ASTRA_ENC}/transcript").mock(return_value=httpx.Response(200, json=TRANSCRIPT_READY))
    respx.get(f"{BASE}/api/ext/v3/calls/{ASTRA_ENC}/summary").mock(return_value=httpx.Response(200, json=SUMMARY_READY))
    respx.get(f"{BASE}/api/ext/v3/calls").mock(return_value=httpx.Response(200, json=_calls_page(
        {"call_id": ASTRA_CALL, "metadata": phone_record_meta})))


@respx.mock
def test_pipeline_fills_phone_from_call_history_and_pushes_it(tmp_path):
    s = _lead_settings(tmp_path)
    _mock_astra_call({"direction": "outbound", "from_number": "919228849059", "to_number": "918630966711"})
    lead = respx.post(LEAD_URL).mock(return_value=httpx.Response(201))
    result = asyncio.run(run_pipeline(_astra_payload(), settings=s, wati=WatiClient(s), analyzer=FakeAnalyzer()))
    assert result.phone_number == "+918630966711"
    sent = json.loads(lead.calls[0].request.content)
    assert sent["phone"] == "+918630966711" and "Phone mentioned" not in sent["other_details"]
    assert json.loads(s.results_file.read_text().strip())["insights"]["phone_number"] == "+918630966711"


@respx.mock
def test_pipeline_keeps_spoken_number_as_note(tmp_path):
    class SpokenPhoneAnalyzer(FakeAnalyzer):
        async def analyze(self, *a):
            return make_insights(phone_number="+447700900123")
    s = _lead_settings(tmp_path)
    _mock_astra_call({"direction": "outbound", "to_number": "918630966711"})
    lead = respx.post(LEAD_URL).mock(return_value=httpx.Response(201))
    asyncio.run(run_pipeline(_astra_payload(), settings=s, wati=WatiClient(s), analyzer=SpokenPhoneAnalyzer()))
    sent = json.loads(lead.calls[0].request.content)
    assert sent["phone"] == "+918630966711" and "Phone mentioned on call: +447700900123" in sent["other_details"]


@respx.mock
def test_pipeline_without_lookup_result_uses_spoken_or_nothing(tmp_path):
    s = _lead_settings(tmp_path)
    _mock_astra_call({"direction": "outbound", "from_number": "919228849059"})  # only business number
    lead = respx.post(LEAD_URL).mock(return_value=httpx.Response(201))
    asyncio.run(run_pipeline(_astra_payload(), settings=s, wati=WatiClient(s), analyzer=FakeAnalyzer()))
    assert "phone" not in json.loads(lead.calls[0].request.content)


@respx.mock
def test_find_contact_number_with_to_number_next_to_call_id(settings):
    respx.get(f"{BASE}/api/ext/v3/calls").mock(return_value=httpx.Response(200, json=_calls_page(
        {"call_id": ASTRA_CALL, "to_number": "918630966711", "metadata": {"direction": "outbound",
                                                                         "from_number": "919228849059"}})))
    number = asyncio.run(WatiClient(settings).find_contact_number(ASTRA_CALL, business_number="+919228849059"))
    assert number == "+918630966711"


# ---------- Customer's real call-history format (Ascencia tenant, numbers replaced) ----------

ASC_CALL = "wacid.IRggNUUwRjhCMDU0MDE0MThCODlCRjU4RTJBODU5QzE5QzEcGAszNTY3OTU2NzEwORUCABUEAA=="
ASC_HISTORY = {
    "status": "success",
    "data": [
        {"call_id": ASC_CALL,
         "metadata": {"direction": "outbound", "status": "completed", "to_number": "917000000015",
                      "duration_seconds": 212, "timestamp": "2026-12-28T13:54:58.026Z",
                      "operator_id": "Unknown", "contact_bsuid": "IN.0000000000000001"}},
        {"call_id": "wacid.IRggNEE0MUYwOUE2RkU2MjlDQTFCRjM0QkRGMTA1NEVBRTEcGAszNTY3OTU2NzEwORUCABUEAA==",
         "metadata": {"direction": "outbound", "status": "completed", "to_number": "917000000099",
                      "duration_seconds": 139, "timestamp": "2026-12-28T07:29:54.881Z"}},
        {"call_id": "wacid.IhggMDBCQ0NDNjY3QzI0MkQ0MzYwRTlENDM3QTU1REEwNUIcGAszNTY3OTU2NzEwORUCABUUAA==",
         "metadata": {"direction": "inbound", "status": "completed", "from_number": "212600000025",
                      "duration_seconds": 0, "timestamp": "2026-11-18T10:23:46.281Z"}},
    ],
    "pagination": {"total_records": 1251, "limit": 20, "offset": 0, "next_page": "/api/ext/v3/calls?limit=20&offset=20"},
}


@respx.mock
def test_customer_format_end_to_end(tmp_path):
    """Astra 'ended' webhook -> transcript -> call history lookup (to_number) -> lead API push."""
    s = _lead_settings(tmp_path)
    payload = CallWebhookPayload.model_validate({
        "call_id": ASC_CALL, "event": "ended",
        "session": {"call_metadata": {"business_phone_number": "+35679567109"},
                    "attempts": [{"call_id": ASC_CALL, "started_at": "2026-12-28T13:54:58Z",
                                  "ended_at": "2026-12-28T13:58:30Z", "outcome": "answered"}]},
    })
    respx.get(f"{BASE}/api/ext/v3/calls/{ASC_CALL}/transcript").mock(return_value=httpx.Response(200, json=TRANSCRIPT_READY))
    respx.get(f"{BASE}/api/ext/v3/calls/{ASC_CALL}/summary").mock(return_value=httpx.Response(200, json=SUMMARY_READY))
    history = respx.get(f"{BASE}/api/ext/v3/calls").mock(return_value=httpx.Response(200, json=ASC_HISTORY))
    lead = respx.post(LEAD_URL).mock(return_value=httpx.Response(201))

    result = asyncio.run(run_pipeline(payload, settings=s, wati=WatiClient(s), analyzer=FakeAnalyzer()))

    assert result.phone_number == "+917000000015"
    q = history.calls[0].request.url.params
    assert q["start_date"] == "2026-12-28T13:44:58Z" and q["end_date"] == "2026-12-28T14:08:30Z"
    sent = json.loads(lead.calls[0].request.content)
    assert sent["phone"] == "+917000000015"
    assert lead.calls[0].request.headers["x-api-key"] == "lead-key"


@respx.mock
def test_customer_format_inbound_uses_from_number(settings):
    respx.get(f"{BASE}/api/ext/v3/calls").mock(return_value=httpx.Response(200, json=ASC_HISTORY))
    cid = ASC_HISTORY["data"][2]["call_id"]
    assert asyncio.run(WatiClient(settings).find_contact_number(cid, business_number="+35679567109")) == "+212600000025"


# ---------- Email clean-up: numbers and Gmail ----------

@pytest.mark.parametrize("raw, expected", [
    # numbers
    ("abhijeet one nine nine five at gmail dot com", "abhijeet1995@gmail.com"),
    ("abhijeet nineteen ninety five at the rate gmail dot com", "abhijeet1995@gmail.com"),
    ("priya double five at gmail dot com", "priya55@gmail.com"),
    ("rahul twenty one at gmail dot com", "rahul21@gmail.com"),
    ("sam two zero zero one at g mail dot com", "sam2001@gmail.com"),
    ("neha123@gmail.com", "neha123@gmail.com"),
    # gmail
    ("abhijeetbg@gmial.com", "abhijeetbg@gmail.com"),
    ("john@gamil.com", "john@gmail.com"),
    ("john@gmai.com", "john@gmail.com"),
    ("john@gmail.co", "john@gmail.com"),
    ("john@gmail.con", "john@gmail.com"),
    ("john@gmail.com.com", "john@gmail.com"),
    ("abhi at gee mail dot com", "abhi@gmail.com"),
    ("abhijeet at gmail", "abhijeet@gmail.com"),
    ("John.Doe@Gmail.Com.", "john.doe@gmail.com"),
    # left alone
    ("someone@gmail.com", "someone@gmail.com"),
    ("one.direction@gmail.com", "one.direction@gmail.com"),
    ("student@ascenciamalta.mt", "student@ascenciamalta.mt"),
    ("x@mail.com", "x@mail.com"),
    ("x@email.com", "x@email.com"),
    ("x@googlemail.com", "x@googlemail.com"),
    # not an email
    ("not an email", None),
    (None, None),
])
def test_clean_email(raw, expected):
    from app.email_check import clean_email
    assert clean_email(raw) == expected


@respx.mock
def test_pipeline_cleans_email_before_push(tmp_path):
    class SpokenEmailAnalyzer(FakeAnalyzer):
        async def analyze(self, *a):
            return make_insights(email="abhijeet one nine nine five at gmial dot com", email_confidence="low")
    s = _lead_settings(tmp_path)
    _mock_astra_call({"direction": "outbound", "to_number": "918630966711"})
    lead = respx.post(LEAD_URL).mock(return_value=httpx.Response(201))
    result = asyncio.run(run_pipeline(_astra_payload(), settings=s, wati=WatiClient(s), analyzer=SpokenEmailAnalyzer()))
    assert result.email == "abhijeet1995@gmail.com"
    sent = json.loads(lead.calls[0].request.content)
    assert sent["email"] == "abhijeet1995@gmail.com"
    assert "verify" not in sent["other_details"].lower()  # no email notes