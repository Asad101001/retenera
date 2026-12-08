# n8n Workflows

n8n owns **time, people, and routing** — never business rules. Workflows are versioned in `n8n/workflows/`.

## Phase 1: W1 Doc Ready (`w1_doc_ready.json`)

1. Start the Compose core stack (`make up` or `docker compose --env-file .env -f infra/compose/docker-compose.yml up -d --build --wait`).
2. Open n8n at `http://localhost:5678` and import `n8n/workflows/w1_doc_ready.json` (or via CLI: `docker compose --env-file .env -f infra/compose/docker-compose.yml exec n8n n8n import:workflow --input=/workflows/w1_doc_ready.json`).
3. Configure a **Telegram API** credential (`Retenera Telegram Bot`) and set `TELEGRAM_CHAT_ID` and `N8N_HMAC_SECRET` in `.env` (leave empty to bypass Telegram/HMAC locally).
4. Set `N8N_DOC_READY_WEBHOOK_URL=http://n8n:5678/webhook/doc-ready` in `.env` and activate the workflow in n8n.
