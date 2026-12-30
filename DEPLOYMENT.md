# Deployment guide: Ascencia Malta post-call pipeline

A small FastAPI service. When an outbound voice-agent call on Wati Astra ends, Astra sends a webhook here.
The service replies `200` at once, then in the background:

1. fetches the call transcript and summary from the Wati API,
2. looks up the customer's phone number in Wati's call history,
3. asks an LLM (OpenAI-compatible, via AICredits) to extract lead details and score the lead,
4. POSTs the lead to Ascencia Malta's lead API,
5. logs the result.

No database. Typical load: up to ~500 calls/day, at most 20 at the same time.

---

## 1. Requirements

| Item | Value |
|---|---|
| Runtime | Docker (a `Dockerfile` is included) or Python 3.13 |
| Resources | 0.5 vCPU, 512 MB RAM is plenty |
| Instances | **Exactly 1 instance, 1 worker** (see "Important" below) |
| Port | `8000` (HTTP inside the container) |
| Public URL | HTTPS, reachable from the internet, routed to port 8000 |
| Webhook path | `POST /webhooks/call-completed` |
| Health check | `GET /health` → `200 {"status":"ok"}` |
| Request timeout | Webhook replies in well under 1 second; any normal proxy timeout is fine |

### Network

**Inbound:** Wati Astra must be able to POST to the public URL. Astra webhooks have come from these IPs so far
(`34.143.130.47`, `34.21.147.252`, `35.198.248.99`, `136.110.10.199`), but this list is not guaranteed by Wati,
so **don't IP-allowlist without confirming with the Astra team.**

**Outbound HTTPS (443) to:**

| Host | Why |
|---|---|
| `live-mt-server.wati.io` | Wati API: transcript, summary, call history |
| `api.aicredits.in` | LLM (OpenAI-compatible gateway) |
| `dev.ascencia-school.com` | Customer lead API (dev; production host to be added later) |

---

## 2. Configuration (environment variables)

Set these in your secret manager / deployment config. **Never commit them.** The values will be shared
separately through a secure channel.

| Variable | Required | Description |
|---|---|---|
| `WATI_API_BASE_URL` | yes | `https://live-mt-server.wati.io` |
| `WATI_API_TOKEN` | yes, secret | Wati API bearer token for the customer's tenant (without `Bearer`) |
| `OPENAI_BASE_URL` | yes | `https://api.aicredits.in/v1` |
| `OPENAI_API_KEY` | yes, secret | AICredits API key |
| `OPENAI_MODEL` | yes | e.g. `openai/gpt-4.1-mini` |
| `LEAD_API_URL` | yes | Customer lead endpoint, currently `https://dev.ascencia-school.com/aicalling/lead/` |
| `LEAD_API_KEY` | yes, secret | Sent as the `X-API-Key` header |
| `WEBHOOK_SIGNING_SECRET` | yes, secret | `whsec_...` from the Astra dashboard. **Changes every time the webhook URL is saved there** |
| `WEBHOOK_SECRET` | no | **Leave empty** (legacy option; if set, all Astra webhooks are rejected) |
| `INITIAL_DELAY_SECONDS` | no | Default `60`. Wait before fetching the transcript |
| `POLL_INTERVAL_SECONDS` | no | Default `30` |
| `MAX_POLL_ATTEMPTS` | no | Default `10` |
| `LOG_LEVEL` | no | Default `INFO` |

A full template is in `.env.example`.

---

## 3. Run

### With Docker

```bash
docker build -t ascencia-postcall .
docker run -d --name ascencia-postcall --restart unless-stopped \
  -p 8000:8000 --env-file /path/to/secure.env \
  -v ascencia-postcall-logs:/app/logs -v ascencia-postcall-output:/app/output \
  ascencia-postcall
```

The volumes are optional (see section 4).

### Without Docker

```bash
python3.13 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1 --proxy-headers --forwarded-allow-ips '*'
```

Run it under a process manager (systemd, supervisor) with automatic restart. Do **not** use `--reload`.

### Smoke test after deploy

```bash
curl https://<public-host>/health          # -> {"status":"ok"}
```

---

## 4. Logs and data

| Where | What | Notes |
|---|---|---|
| stdout | All application logs | Use this for your log platform |
| `logs/pipeline.log` | Same logs, as a file | |
| `logs/webhooks_raw.jsonl` | Every webhook received, headers and body | Useful for debugging |
| `output/results.jsonl` | One line per analysed call, including what was sent to the lead API | **Contains personal data** (names, emails, phone numbers) |

These files are optional to keep. Leads are delivered to the customer's API, so losing them on redeploy is
acceptable. If you keep them, mount volumes on `/app/logs` and `/app/output`, restrict access (personal data),
and set a retention policy.

---

## 5. Important

- **One instance, one worker.** Duplicate-webhook detection and background jobs are held in process memory.
  Two workers or replicas could analyse the same call twice and send duplicate leads to the customer.
- **Restarts lose calls in progress.** Each call is processed for ~1–6 minutes after it ends (waiting for
  the transcript). Deploy or restart outside calling hours where possible.
- **Secrets** must not be logged or committed. `.env` is git-ignored and excluded from the Docker image.

---

## 6. After deployment (handover back to Abhijeet)

1. Share the public URL, e.g. `https://<host>/webhooks/call-completed`.
2. Abhijeet sets it in the Astra dashboard (outbound API → Webhook URL). The dashboard then shows a new
   **signing secret**.
3. Set that value as `WEBHOOK_SIGNING_SECRET` and restart the service.
4. Abhijeet places a test call and confirms the lead arrives in the customer's system.

When the customer moves to production, only `LEAD_API_URL` and `LEAD_API_KEY` change (and the production
host must be allowed for outbound traffic). No code changes.