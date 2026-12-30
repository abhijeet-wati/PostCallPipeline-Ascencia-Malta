# Essentia Malta: post-call pipeline (demo)

When an Astra voice call ends, Wati sends a webhook. This service:

1. **Acknowledges at once** with `200 {"status": "accepted"}` and does all other work in the background.
2. **Waits** for Wati to finish transcribing (default 60 s), then **polls** the transcript and summary
   endpoints until both report `status: "completed"` (every 30 s, up to 10 tries).
3. **Sends the transcript and Wati's summary to OpenAI** (or any OpenAI-compatible gateway) via Chat Completions
   with a strict JSON schema. If the gateway doesn't support that, it retries in JSON mode and validates the result itself.
4. **Prints the result** in the terminal, appends it to `logs/pipeline.log`, and writes one JSON line
   per call to `output/results.jsonl`.

No database: everything is in the terminal and files.

## What gets extracted

| Field | Notes |
|---|---|
| `customer_name`, `email`, `phone_number`, `country` | `null` if not said in the call |
| `email_confidence` | `high / medium / low / not_provided`. Speech-to-text often garbles emails, so the model rebuilds the most likely address and says how sure it is |
| `sentiment` + `sentiment_reason` | `positive / neutral / negative` |
| `query_category`, `query_summary` | What the call was about |
| `programs_of_interest`, `questions_asked`, `interest_signals`, `concerns_or_objections` | Evidence behind the score |
| `lead_temperature` + `lead_score` | **cold 1–3 (≈2), warm 4–7 (≈5), hot 8–10 (9–10)**. The score is forced into its temperature's band |
| `score_reasoning`, `recommended_next_action` | For the admissions team |

The scoring rubric is in `SYSTEM_PROMPT` in `app/analyzer.py`. The fields are in `LeadInsights` in `app/models.py`.

## Deployment

For hosting on a server, see [DEPLOYMENT.md](DEPLOYMENT.md) (Docker, environment variables, network, logs).

## Setup

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # then put your WATI_API_TOKEN and OPENAI_API_KEY in .env
```

## Run

```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Webhook URL to give Wati: `POST https://<your-host>/webhooks/call-completed`
(for a local demo, expose port 8000 with e.g. `ngrok http 8000`).

### Try it without making a call

```bash
# Simulate the webhook (uses scripts/sample_payload.json)
./scripts/send_sample_webhook.sh

# Or run one call directly, with no webhook and no initial wait (good for demos)
python -m app.cli "wacid.IhggMDA5OEYzRUZDMTQyOTlBQzBCQjU2OTY5NzE1MkUxMEMcGAsxMzYxMzM3MzY3MxUCABUcAA=="
```

### Tests (offline, no keys needed)

```bash
pytest -q
```

## Configuration (`.env`)

| Variable | Default | |
|---|---|---|
| `WATI_API_TOKEN` | – | Bearer token for `live-mt-server.wati.io` |
| `OPENAI_API_KEY` | – | |
| `OPENAI_BASE_URL` | empty (= api.openai.com) | Set for an OpenAI-compatible gateway, e.g. `https://api.aicredits.in/v1` |
| `OPENAI_MODEL` | `gpt-4.1-mini` | On gateways, use their model ID (e.g. `openai/gpt-4.1-mini`) |
| `INITIAL_DELAY_SECONDS` | `60` | Wait before the first check |
| `POLL_INTERVAL_SECONDS` / `MAX_POLL_ATTEMPTS` | `30` / `10` | So it gives up after about 6 minutes |
| `WEBHOOK_SECRET` | empty | If set, requests need a matching `X-Webhook-Secret` header |

## Layout

```
app/
  main.py          FastAPI app + webhook endpoint (ack + background task)
  pipeline.py      wait -> fetch -> analyse -> output
  wati_client.py   Wati transcript/summary API with polling
  analyzer.py      OpenAI structured output + scoring rubric
  models.py        Webhook payload + LeadInsights schema
  config.py        Settings from .env
  cli.py           Run one call from the terminal
scripts/           Sample payload + webhook simulator
tests/             Offline tests (Wati and OpenAI mocked)
logs/  output/     Created on first run
```

## Demo limitations

- **Phone number:** the webhook payload doesn't include the caller's number, so `phone_number` is only
  filled if the caller says it during the call. If Wati adds a phone field to the payload later, it is
  passed to the model automatically (unknown payload fields are kept).
- **Duplicate webhooks** are ignored, but only while the process is running (memory only). A restart forgets them.
- Background tasks run inside the web process. A job in progress is lost if the server restarts.
  For production, use a queue (e.g. Celery/RQ/Cloud Tasks) and a database.