# Deploy the CI/CD Triager Bot on AWS EC2 — full steps

Goal: the bot runs 24x7 on a small EC2 instance, GitHub sends it CI
failures over HTTPS, and it messages you on Telegram for big issues and
after every fix. Your AI key (main ~1.5M-token key or Claude Haiku
~204k) is only called for unclear failures; clear ones cost 0 tokens.

Keep every secret in `.env` on the server only. Never paste a key or
token in chat, and never commit `.env`.

## Phase 0 — Before EC2 (15 minutes)

1. Push this code to a GitHub repo (for example `cicd-failure-triager-bot`).
   The bot code repo and the demo repo that breaks CI can be the same repo
   at first, or separate — separate is cleaner for the demo.
2. Create your Telegram bot: message **@BotFather** → `/newbot` → copy the
   bot token. Message your new bot "hi" once. Then open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy
   `result[0].message.chat.id`.
3. Decide your AI provider for `.env` (main key or Claude Haiku). You only
   need the provider name, model id and key — they go in `.env` in Phase 4.
4. Get a domain/subdomain you control (for example `bot.yourdomain.com`).
   GitHub webhooks should use HTTPS, and HTTPS needs a domain. A free
   subdomain from a DNS provider you already use is fine.
5. In AWS Billing, set a budget alert (for example $10) so your $120
   credits can never drain silently.

## Phase 1 — Launch the EC2 instance

1. AWS Console → EC2 → region **Asia Pacific (Mumbai) ap-south-1**.
2. Launch instance: name `cicd-triager`, AMI **Ubuntu Server 24.04 LTS**,
   instance type **t3.small** (2 GB RAM is plenty — the AI runs via API,
   not on the box; do not pick a big instance unless you later run Ollama).
3. Create/download a key pair (`.pem`) and keep it safe.
4. Storage: 20 GB gp3 is enough.
5. Security group inbound rules:
   - SSH 22 — **My IP only**
   - HTTP 80 — anywhere (needed for the HTTPS certificate)
   - HTTPS 443 — anywhere (GitHub webhook + dashboard)
   - Do **not** open port 8000 to the internet; the reverse proxy in
     Phase 5 is the only public door.
6. Launch, then EC2 → Elastic IPs → allocate and associate one with the
   instance, so the public IP never changes on restart.
7. In your DNS, add an **A record**: `bot.yourdomain.com` → Elastic IP.

## Phase 2 — Connect and install Docker

```bash
chmod 400 your-key.pem
ssh -i your-key.pem ubuntu@<ELASTIC_IP>

sudo apt update && sudo apt upgrade -y
sudo apt install -y docker.io docker-compose-v2 git
sudo usermod -aG docker ubuntu
exit
```

SSH back in (so the docker group applies), then check:

```bash
ssh -i your-key.pem ubuntu@<ELASTIC_IP>
docker --version && docker compose version
```

## Phase 3 — Get the code

```bash
git clone https://github.com/<your-username>/cicd-failure-triager-bot.git
cd cicd-failure-triager-bot
cp .env.example .env
```

## Phase 4 — Fill in `.env`

Generate a webhook secret first:

```bash
openssl rand -hex 32
```

Then edit `.env` (`nano .env`) and set at least:

```ini
# GitHub
GITHUB_WEBHOOK_SECRET=<the openssl output>
GITHUB_TOKEN=<fine-grained PAT: Actions read; Contents + Pull requests
              write only when you enable real fix PRs>

# AI model — pick ONE provider block, delete/comment the others
# Claude Haiku example:
LLM_PROVIDER=anthropic
LLM_BASE_URL=https://api.anthropic.com
LLM_MODEL=<your exact Claude Haiku model id>
LLM_API_KEY=<your key>

# Telegram notifications (live)
NOTIFY_CHANNELS=telegram
NOTIFY_DRY_RUN=false
TELEGRAM_BOT_TOKEN=<BotFather token>
TELEGRAM_CHAT_ID=<your chat id>
DASHBOARD_BASE_URL=https://bot.yourdomain.com

# Safety gates — keep these for the first live test
ENABLE_PR_CREATION=false
PR_DRY_RUN=true
ENABLE_SANDBOX_FIX=false
```

Token caps (`LLM_MAX_TOKENS_PER_RUN=4000` etc.) stay as they are — they
protect your 1.5M / 204k balances.

## Phase 5 — Run it + HTTPS

```bash
docker compose up -d --build
docker compose ps
curl http://127.0.0.1:8000/health
```

You should see a healthy JSON response. Then install Caddy as the HTTPS
reverse proxy (it gets the Let's Encrypt certificate automatically):

```bash
sudo apt install -y caddy
sudo tee /etc/caddy/Caddyfile > /dev/null <<'EOF'
bot.yourdomain.com {
    reverse_proxy 127.0.0.1:8000
}
EOF
sudo systemctl restart caddy
curl https://bot.yourdomain.com/health
```

Open `https://bot.yourdomain.com` in your browser — the dashboard should
load. Click a sample failure and the **Send test notification** button;
with live Telegram settings you should get a message on your phone.

## Phase 6 — Connect GitHub

In the repo whose CI the bot watches (your demo repo):

1. Make sure it has a GitHub Actions workflow (`.github/workflows/ci.yml`)
   that runs on push — even a simple lint/test job is enough to start.
2. Repo → Settings → Webhooks → Add webhook:
   - Payload URL: `https://bot.yourdomain.com/webhooks/github`
   - Content type: `application/json`
   - Secret: the same `GITHUB_WEBHOOK_SECRET` from `.env`
   - Events: **Workflow runs** only
3. GitHub sends a ping; the webhook page should show a green tick.

## Phase 7 — End-to-end test (the demo)

1. Push a small broken change on a demo branch (for example an unused
   import that fails lint, or a failing test — see `demo/README.md`).
2. GitHub Actions fails → webhook fires → dashboard shows the run with
   category, confidence and root cause.
3. Big issue (test/dependency/unknown) → 🚨 Telegram message.
   Small safe fix → ✅ Fix ready message (dry-run PR at first).
4. Push the real fix → CI passes → ✅ CI green again message.
5. Only after all that works, enable real fix PRs in `.env`:
   `ENABLE_PR_CREATION=true`, `PR_DRY_RUN=false`, then
   `docker compose up -d` to restart. The bot still never merges —
   you review and merge every PR.

## Phase 8 — Day-to-day

```bash
docker compose logs -f triager     # watch logs
docker compose restart triager     # after editing .env
git pull && docker compose up -d --build   # deploy an update
```

- Data (runs + notifications) lives in the `triager-data` Docker volume
  and survives restarts/rebuilds.
- To save credits when you are not demoing: stop the instance in the EC2
  console (Elastic IP stays attached; check AWS pricing for idle IPs).
  Start it again before a demo and everything comes back as-is.
- Check `/api/metrics` occasionally for token usage per run.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Webhook delivery shows 401 | `GITHUB_WEBHOOK_SECRET` in `.env` ≠ secret in GitHub webhook settings |
| Webhook never arrives | DNS not pointing at Elastic IP, Caddy down (`sudo systemctl status caddy`), or security group missing 443 |
| Dashboard loads, no Telegram | `NOTIFY_DRY_RUN` still `true`, wrong chat id, or you never messaged the bot first |
| Bot diagnoses but no fix PR | Expected in dry-run; real PRs need the Phase 7 step 5 flags + token write permissions |
| `permission denied` on docker | You skipped re-login after `usermod -aG docker` |
| AI never called | Normal for clear failures (rules handle them, 0 tokens); model is only for low-confidence cases |
