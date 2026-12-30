#!/usr/bin/env bash
# Simulate Wati's post-call webhook against the local server.
#   ./scripts/send_sample_webhook.sh                  # uses scripts/sample_payload.json
#   ./scripts/send_sample_webhook.sh my_payload.json  # any other payload
set -euo pipefail
cd "$(dirname "$0")/.."

PAYLOAD="${1:-scripts/sample_payload.json}"
URL="${WEBHOOK_URL:-http://localhost:8000/webhooks/call-completed}"

curl -sS -X POST "$URL" \
  -H "Content-Type: application/json" \
  ${WEBHOOK_SECRET:+-H "X-Webhook-Secret: $WEBHOOK_SECRET"} \
  --data @"$PAYLOAD"
echo
