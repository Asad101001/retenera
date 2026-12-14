# n8n Workflows

n8n owns **time, people, and routing** — never Retenera's business rules. The seven workflow exports are versioned in `n8n/workflows/`.

## Requirements

1. Start the core stack with `make up`.
2. Set a strong, persistent `N8N_ENCRYPTION_KEY`, `INTERNAL_API_TOKEN`, and `N8N_HMAC_SECRET` in `.env`. Do not leave the example values in place for a shared or exposed deployment.
3. Set `NTFY_URL` to the full ntfy topic publish URL (for example, your own private topic URL). Workflows W1, W3, W4, W5, and W7 use ntfy; they do not use a Telegram credential.
4. Restart n8n after changing environment variables: `docker compose --env-file .env -f infra/compose/docker-compose.yml up -d n8n`.

The Compose file binds n8n to localhost. Keep it that way unless you have added authentication and network controls appropriate for an exposed deployment.

## Import and activate

Workflow JSON exports are intentionally stored with `"active": false`. Importing an export does not automatically activate it. Import each workflow, inspect its nodes and environment expressions, then activate it in the n8n UI.

Open `http://localhost:5678`. Import using the UI, or run the CLI command below for each file:

```bash
docker compose --env-file .env -f infra/compose/docker-compose.yml exec n8n \
  n8n import:workflow --input=/workflows/w1_doc_ready.json
```

Repeat for `w2_nightly_tick.json` through `w7_weekly_retro.json`. After import, activate only the workflows you intend to run.

## Workflow responsibilities

| Export | Purpose | External configuration |
|---|---|---|
| W1 Doc Ready | Notify after durable document-extracted webhook delivery | `N8N_DOC_READY_WEBHOOK_URL=http://n8n:5678/webhook/doc-ready`, `N8N_HMAC_SECRET`, `NTFY_URL` |
| W2 Nightly Tick | Run the nightly learner tick | `INTERNAL_API_TOKEN` |
| W3 Reminder Dispatch | Generate and send pending reminders | `INTERNAL_API_TOKEN`, `NTFY_URL` |
| W4 Agent Approvals | Notify about pending Tier 1 approvals and forward decisions | `INTERNAL_API_TOKEN`, `NTFY_URL`; callback must send the internal-token header |
| W5 Daily Digest | Send the daily study digest | `NTFY_URL` |
| W6 Capture Feed | Accept captured text and forward it to Retenera | Keep the webhook endpoint private or put authenticated ingress in front of it |
| W7 Weekly Retrospective | Send weekly learning metrics | `NTFY_URL` |

## W1 webhook security

W1 rejects requests when `N8N_HMAC_SECRET` is missing, the timestamp is more than five minutes old, or the SHA-256 HMAC is invalid. The relay signs the exact JSON body with the timestamp header. Keep the same secret in the relay and n8n environments.

## Operational notes

- n8n workflow state and credentials live in the persistent `n8n_data` volume; JSON files mounted at `/workflows` are exports, not live workflow synchronization.
- Re-importing an export does not necessarily update an existing workflow. Review changes in the UI and update the existing workflow deliberately.
- Schedule triggers run only after their workflows are active.
- Do not expose W4/W6 webhook endpoints publicly without adding authentication and appropriate rate limiting.
