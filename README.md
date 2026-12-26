# CI/CD Failure Triager — Auto-Fix PR + AI Diagnosis Bot

When a GitHub Actions run fails, this bot extracts the exact error, asks
the configured AI model what the problem was, and — for small fixable
failures — returns a validated fix so the workflow itself opens an
auto-fix PR for a human to review and merge. All Telegram messages are
in English.

**Auto-fix + PR:** lint/unused import/formatting, compile errors
(missing import, typo, small syntax), dependency issues (missing
package, version, lockfile), small config typo.
**Diagnosis only, no code change:** coding errors (test failure /
logic) — the Telegram message says it is a coding-related error — and
any low-confidence case. One attempt, single file, the bot never
touches `main` and never merges.

Built as a resume project: small enough to study completely, real enough to
demo end to end.

## How the loop works

```mermaid
flowchart LR
    A[Push code] --> B[GitHub Actions runs]
    B -->|fails| C[workflow_run webhook]
    C --> D[FastAPI service on EC2]
    D --> E[Fetch job logs via GitHub API]
    E --> F[Parse: extract exact error blocks<br/>+ redact secrets]
    F --> G[Rules-first classifier]
    G -->|every failure, LLM_ALWAYS| H[AI model adapter<br/>Ollama / OpenAI-compatible / Gemini / Anthropic]
    G --> I[Diagnosis stored + dashboard]
    H --> I
    I --> M[Diagnosis: problem + suggested fix]
    I -.->|small fixable failure| J[Validated single-file fix]
    J -.-> K[Fix PR opened]
    K -.-> L[Human reviews and merges]
    I --> N[Phone notification<br/>Telegram / WhatsApp, dry-run default]
    K --> N
```

1. You push; GitHub Actions runs your CI.
2. On failure, GitHub sends a `workflow_run` webhook to this service
   (HMAC-verified, deduplicated by delivery id).
3. The service fetches the failed job logs through the GitHub API.
4. The parser keeps only the error blocks (±2 lines of context) and redacts
   anything that looks like a secret. Whole logs are never stored or sent
   to a model.
5. Rules classify the failure: `lint_format`, `compile_type`,
   `test_failure`, `dependency`, `config`, `flaky_network`, or `unknown` —
   with a confidence score, root cause, exact error lines, suggested fix.
6. If a model provider is configured, the AI is called on **every**
   failure (`LLM_ALWAYS=true` default) with the redacted extract — one
   call, hard cap 4,000 tokens/run. Rules are the fallback if the provider
   is down or unconfigured. Successful pipelines cost 0 tokens.
7. On the YAML path (next section), small lint/compile/dependency/config
   failures return a validated single-file fix and the workflow opens an
   auto-fix PR; coding errors and low-confidence cases are diagnosis-only.
   The webhook path's older safe-fix planner remains behind
   `ENABLE_AUTO_FIX=true`.
8. The run is stored (SQLite) and shown on the dashboard with metrics.
9. Phone notifications (next section): every failure sends a diagnosis
   message — problem, likely cause, suggested fix, exact error line.
   Dry-run by default.

## Use it in your repo (YAML — anyone, no personal token)

No GitHub webhook and no personal GitHub token: your own workflow
reports its log + the source file named in the error to the bot. If the
failure is small and fixable, the bot returns the corrected file and
the workflow opens an `autofix/...` PR using the temporary per-run
`GITHUB_TOKEN` (the `permissions:` block below). Coding errors get an
English Telegram diagnosis and no code change. Add this as
`.github/workflows/ci.yml`, replace `YOUR_TEST_COMMAND` and
`YOUR_TELEGRAM_CHAT_ID`:

```yaml
name: CI
on: [push]
permissions:
  contents: write
  pull-requests: write
jobs:
  build:
    runs-on: ubuntu-latest
    env:
      BOT: https://3-108-235-23.sslip.io
      CHAT_ID: "YOUR_TELEGRAM_CHAT_ID"
    steps:
      - uses: actions/checkout@v4
      - name: Run tests
        run: |
          set -o pipefail
          YOUR_TEST_COMMAND 2>&1 | tee ci.log
      - name: Report failure / auto-fix PR
        if: failure()
        env:
          GH_TOKEN: ${{ github.token }}
        run: curl -fsSL "$BOT/autofix-client.py" | python3 -
      - name: Report success to CI/CD bot
        if: success()
        run: |
          curl -s "$BOT/api/report" \
            -F status=passed -F chat_id=$CHAT_ID \
            -F repo=$GITHUB_REPOSITORY -F workflow=$GITHUB_WORKFLOW \
            -F branch=$GITHUB_REF_NAME \
            -F run_url=$GITHUB_SERVER_URL/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID
```

The failure step downloads the small stdlib-only client script from
the bot (`app/autofix_client.py` in this repo — read it before trusting
it, like any script you pipe to a shell). It finds the source file
named in `ci.log` (or `package.json` for missing-package errors),
sends log + that one file to `POST /api/report`, and only when the bot
returns `fixable: true` does it write the corrected file on a new
`autofix/<category>-<run_id>` branch, push, open the PR with
`gh pr create`, and report the PR link back so the bot sends one
English "✅ Fix ready — please review and merge" Telegram message.
Auto-fix never runs on an `autofix/` branch (loop guard), and GitHub
itself does not trigger workflows for pushes/PRs made with
`GITHUB_TOKEN`, so PR checks may need a manual re-run (close/reopen
the PR or push an empty commit) — the human merge is the real gate.

Fix generation on the bot: deterministic mechanical fixes first
(unused import, missing stdlib import, config typo, formatting — zero
AI tokens), then one capped LLM call for other compile/dependency/
config/lint cases. A fix is returned only if confidence is at least
`AUTOFIX_CONFIDENCE_THRESHOLD` (0.8), the diff is small (at most
`AUTOFIX_MAX_CHANGED_LINES` lines and 30% of the file), the path is a
safe relative path (never `.env`/key files), the content has no
secret-looking text, and Python/JSON still parses. Multi-file fixes,
files over `AUTOFIX_MAX_SOURCE_CHARS`, and anything needing a logic
change are diagnosis-only. Set `REPORT_AUTO_FIX=false` on the server
to disable the feature entirely. Self-hosting? Point `BOT` at your
own deployment and set your own bot token/AI key in its `.env`.

> Hosted-demo caveat: reports to the demo URL above spend the host's AI
> tokens (one capped diagnosis call per failure, plus one capped fix
> call only for fixable failures with a source file), so it is a demo,
> not a free public service — self-host for real use.


## Quick start (local, zero keys)

```bash
cd cicd-failure-triager-bot
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/uvicorn app.main:app --reload --port 8000
# open http://127.0.0.1:8000
```

Click any **sample failure** button on the dashboard — one per category —
or paste a real CI log. No GitHub account, token or API key needed.

CLI version of the same pipeline:

```bash
.venv/bin/python -m app.cli demo/sample_logs/test_failure.log
.venv/bin/python -m app.cli demo/sample_logs/lint_format.log --json
```

Tests:

```bash
.venv/bin/python -m pytest -q
```

## API

| Method | Path | What it does |
|---|---|---|
| GET | `/` | Dashboard / demo page |
| GET | `/health` | Status, provider, dry-run flags |
| GET | `/api/samples` | Bundled sample failures |
| POST | `/api/samples/{name}/triage` | Triage a bundled sample |
| POST | `/api/triage` | Triage a pasted log (`log_text`, optional `source_files`) |
| GET | `/api/runs` | Recent triage runs |
| GET | `/api/runs/{id}` | One run with diagnosis + patch |
| GET | `/api/metrics` | Runs by category, diagnosis rate, fix-proposed rate, notifications by status |
| GET | `/api/notifications` | Recent notification attempts + channel status (never credential values) |
| POST | `/api/notifications/test` | Record a test notification (always dry-run, sends nothing) |
| POST | `/api/report` | YAML path: multipart `status` (`failed`/`passed`/`fix_pr`/`fix_failed`), `chat_id`, `repo`, `workflow`, `branch`, `run_url`, `log` file, optional `source_path` + `source_file` for auto-fix; returns `autofix` JSON with corrected file (base64) when fixable |
| GET | `/autofix-client.py` | Workflow-side auto-fix client script (stdlib only) |
| POST | `/webhooks/github` | GitHub `workflow_run` webhook (HMAC-verified) |

## Configuration

Copy `.env.example` to `.env`. Everything works empty. Key variables:

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_PATH` | `data/triager.db` | SQLite file |
| `GITHUB_WEBHOOK_SECRET` | *(empty)* | Must match the repo webhook secret; always set when deployed |
| `GITHUB_TOKEN` | *(empty)* | For fetching logs / opening PRs (env only, never commit) |
| `REPORT_AUTO_FIX` | `true` | YAML auto-fix PR feature; `false` = diagnosis-only for `/api/report` |
| `AUTOFIX_CONFIDENCE_THRESHOLD` | `0.8` | Below this fix confidence: diagnosis only |
| `AUTOFIX_MAX_SOURCE_CHARS` | `12000` | Largest source file eligible for auto-fix |
| `AUTOFIX_MAX_OUTPUT_TOKENS` | `4000` | Output cap for the one fix-generation model call |
| `AUTOFIX_MAX_CHANGED_LINES` | `60` | Largest accepted fix diff (also at most 30% of the file) |
| `ENABLE_AUTO_FIX` | `false` | Older webhook-path safe-fix planner; off by default |
| `ENABLE_PR_CREATION` | `false` | Allow real PR/comment writes |
| `PR_DRY_RUN` | `true` | Log what *would* happen instead of writing |
| `ENABLE_SANDBOX_FIX` | `false` | Allow applying patches + running tests in a temp sandbox |
| `PATCH_CONFIDENCE_THRESHOLD` | `0.75` | Below this: diagnose only, never patch |
| `LLM_ALWAYS` | `true` | Call the AI on every failure (provider must be configured) |
| `LLM_PROVIDER` | `none` | `none` \| `ollama` \| `openai-compatible` \| `gemini` \| `anthropic` (alias `claude`) |
| `LLM_BASE_URL` / `LLM_MODEL` / `LLM_API_KEY` | *(empty)* | Provider endpoint, model, key (key only in `.env`) |
| `LLM_MAX_CALLS_PER_RUN` | `1` | Hard cap on model calls per triage |
| `LLM_MAX_INPUT_CHARS` | `6000` | Hard cap on extract size sent to the model |
| `LLM_MAX_TOKENS_PER_RUN` | `4000` | Hard per-run token cap (prompt truncated to fit) |
| `LLM_MAX_OUTPUT_TOKENS` | `500` | Reply allowance reserved inside the cap |
| `LLM_MAX_RETRIES` | `1` | Max retries on a transient provider error |
| `NOTIFY_CHANNELS` | `dry-run` | Comma list: `dry-run`, `telegram`, `whatsapp`; empty = off |
| `NOTIFY_DRY_RUN` | `true` | Force dry-run even with credentials present; `false` to really send |
| `NOTIFY_ON_SUCCESS` | `true` | Also message on every successful build (no AI/tokens); `false` keeps only green-again after a failure |
| `NOTIFY_COOLDOWN_MINUTES` | `30` | Suppress repeat diagnosis/big-issue alerts for same repo+workflow+category |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | *(empty)* | Telegram bot credentials (env only) |
| `WHATSAPP_ACCESS_TOKEN` / `WHATSAPP_PHONE_NUMBER_ID` / `WHATSAPP_TO` | *(empty)* | Meta WhatsApp Cloud API settings (env only) |
| `DASHBOARD_BASE_URL` | *(empty)* | Public dashboard URL used for run links in messages |

### Plugging in an AI API key you already have

No code changes — just `.env`. **Never paste the key in chat or commit it.**

- **OpenAI-compatible** (OpenAI, DeepSeek, Groq, OpenRouter, …):
  `LLM_PROVIDER=openai-compatible`, `LLM_BASE_URL=https://api.openai.com/v1`
  (or your provider's base URL), `LLM_MODEL=<their model name>`,
  `LLM_API_KEY=<your key>`.
- **Google Gemini (AI Studio key):** `LLM_PROVIDER=gemini`,
  `LLM_MODEL=gemini-2.0-flash-lite`, `LLM_API_KEY=<your key>`.
  (Or use the OpenAI-compatible route with
  `LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai`.)
- **Anthropic / Claude (e.g. Haiku):** `LLM_PROVIDER=anthropic`,
  `LLM_BASE_URL=https://api.anthropic.com`,
  `LLM_MODEL=<your exact Claude Haiku model id>`, `LLM_API_KEY=<your key>`.
  Uses the Messages API (`/v1/messages`); reported input/output token usage
  is recorded per run like every other provider.
- **Ollama on the EC2 box:** `LLM_PROVIDER=ollama`,
  `LLM_BASE_URL=http://localhost:11434`, `LLM_MODEL=llama3.1`, no key.
  No per-call cost, but needs a larger instance (RAM) and CPU inference is
  slow; fine here because the model only sees short extracts.

Cost guardrails: the model is asked once per failure (plus bounded
retries), on a capped, redacted extract — hard cap 4,000 tokens/run.
Successful pipelines never call it. Actual provider-reported usage and
a chars/4 estimate are recorded per run and totalled in `/api/metrics`.
Set a budget/alert on the provider side too.

**Token budget math (estimate):** with roughly **1.5 million tokens**
available on the main key, a model-assisted triage costs only the extracted
error block — at most ~6,000 chars (~1,500 tokens) in, plus a short JSON
reply (capped at 500 tokens) — so roughly **1,000–2,000 tokens per failure**
(worst case the 4,000 cap, i.e. at least ~375 failures on 1.5M tokens).
That is on the
order of **several hundred to ~1,000+ model-assisted triage runs** before
the budget is a concern; normal demo/personal use will not come close.
The separate **~204k Claude Haiku tokens** work the same way as a
backup/escalation budget: at the same estimated 1,000–2,000 tokens per
failure, that alone is roughly **100–200 model-assisted runs** —
plenty for demos and occasional hard cases, with the main key for volume.
(Estimates only; actual usage is recorded per run in `/api/metrics`.)

## Phone notifications (Telegram / WhatsApp)

Requested behaviour: **small fixable failures get an auto-fix PR +
English fix-ready message with the PR link; coding errors get an
English diagnosis saying no auto-fix was attempted; successful builds
also message**; big issues get the urgent header. Implemented in `app/notifications.py`, wired into the
same triage path for webhooks, API and dashboard samples. Everything is
**dry-run by default** (`NOTIFY_CHANNELS=dry-run`, `NOTIFY_DRY_RUN=true`):
the exact messages are recorded and shown in the dashboard's *Phone
notifications* card, and nothing is sent anywhere. The dashboard also has
a working **Send test notification (dry-run)** button.

### When you get a message

| Event | Fires when |
|---|---|
| 🚨 Pipeline failed | Every triaged failure: problem, likely cause, suggested fix, exact error line |
| 🚨 Big CI issue | Unknown failure; confidence below `NOTIFY_BIG_CONFIDENCE_THRESHOLD` (0.6); test or dependency failure; config/compile failure with no safe auto-fix; or the same repo+workflow+category fails `NOTIFY_REPEAT_THRESHOLD` (3) times within `NOTIFY_REPEAT_WINDOW_HOURS` (24h) |
| ✅ Fix ready — please review and merge | The workflow opened the auto-fix PR and reported it back (`status=fix_pr`); message contains the PR link. The bot never merges |
| ⚠️ Fix attempt failed | A proposed patch failed its sandbox tests (`ENABLE_SANDBOX_FIX` + `SANDBOX_TEST_COMMAND`); no PR is opened |
| ✅ CI green again | A `workflow_run` success arrives for a repo+workflow+branch that previously had a triaged failure (once per failure) |
| ✅ Pipeline passed | A `workflow_run` success with no unresolved prior failure (`NOTIFY_ON_SUCCESS=true`, default; no AI call/tokens). One success run sends exactly one message — green-again wording after a failure, plain passed otherwise, deduped per GitHub run id |

A single small lint/format (or flaky) failure is **not** a big issue — you
get the 🚨 Pipeline failed diagnosis message. Anti-spam: never twice for
the same run+event+channel, and repeat diagnosis/big-issue alerts for the same
repo+workflow+category are suppressed for `NOTIFY_COOLDOWN_MINUTES`
(fix-ready messages are never suppressed). Every attempt is recorded with
channel, event, status (`sent` / `dry_run` / `failed` /
`skipped_cooldown` / `skipped_duplicate` / `skipped_unconfigured`) and
shown on the dashboard. A notification failure never breaks triage.
Messages contain no secrets and no raw logs — at most one redacted,
truncated error line.

Example messages:

```text
🚨 Big CI issue — needs you
demo/sample-repo · CI
dependency · 80% confidence
Problem: pip could not find the requested package/version …
Error: ERROR: Could not find a version that satisfies the requirement …
Why big: dependency needs human judgement
Suggested: Check the package name and version pin …
Run #12 on the triager dashboard
```

```text
✅ Fix ready
demo/sample-repo · CI
lint format · 86% confidence
Root cause: An imported name is never used (ruff/flake8 F401).
Fix: Remove unused import `os` from app/main.py:3.
PR: dry-run only — would open a fix PR for your review.
Run #13 on the triager dashboard
```

### Going live on Telegram (recommended, free)

1. On Telegram, message **@BotFather**, send `/newbot`, follow the prompts,
   copy the bot token.
2. Message your new bot once (say "hi") so it is allowed to reply to you.
3. Open `https://api.telegram.org/bot<TOKEN>/getUpdates` in a browser and
   copy `result[0].message.chat.id`.
4. In `.env` (never in chat, never committed): `TELEGRAM_BOT_TOKEN=…`,
   `TELEGRAM_CHAT_ID=…`, `NOTIFY_CHANNELS=telegram`,
   `NOTIFY_DRY_RUN=false`. Restart the service and use the dashboard test
   button first while still in dry-run to preview the message.

### WhatsApp (implemented, more setup)

The WhatsApp adapter uses the Meta WhatsApp Cloud API
(`WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_TO` =
your number in international format without `+`;
`NOTIFY_CHANNELS=whatsapp` or `telegram,whatsapp`). Honest caveats: it
needs a Meta developer app and a WhatsApp **business** number, free-form
text only works inside the 24-hour customer-service window after you
message that number, and outside that window Meta requires a
pre-approved **template** message — set `WHATSAPP_TEMPLATE_NAME` to an
approved template with one body parameter `{{1}}` and the adapter sends
that instead. That is why Telegram is the practical first channel.

## Deploying on AWS EC2 (documented, not done)

Target: a small EC2 instance using free credits. Deployment is a manual,
approved step — nothing here deploys itself.

1. Launch a small Ubuntu EC2 instance; open ports 22 (your IP only) and
   8000 (or 443 behind a reverse proxy with HTTPS — GitHub webhooks should
   use HTTPS).
2. Install Docker, clone/copy this repo, `cp .env.example .env`, fill in
   `GITHUB_WEBHOOK_SECRET` and `GITHUB_TOKEN`.
3. `docker compose up -d --build` (see `Dockerfile` / `docker-compose.yml`).
4. In the demo repo: Settings → Webhooks → add
   `https://<your-host>/webhooks/github`, content type `application/json`,
   the same secret, event: **Workflow runs**.
5. Push to a broken demo branch (see `demo/README.md`) and watch the
   dashboard; flip `ENABLE_PR_CREATION=true` + `PR_DRY_RUN=false` only when
   you want real PRs.

## Demo

`demo/sample_logs/` has one intentionally broken log per category;
`demo/README.md` explains the public demo-repo plan (broken branches whose
failures the bot diagnoses / fixes via PR — the PRs *are* the demo).

## Limitations (honest list)

- Auto-fix is single-file only and needs the workflow to send that file
  (the client script guesses it from the log; if it guesses wrong or the
  fix needs several files, you get a diagnosis instead). The webhook
  path still does not fetch repo files.
- PRs opened with the temporary `GITHUB_TOKEN` do not trigger PR
  workflows (GitHub anti-recursion), so checks on the fix PR may need a
  manual re-run; human review + merge is the gate either way.
- The older webhook-path PR creation still assumes the fix branch
  already exists; the YAML path above is the supported auto-fix route.
- Rules cover common Python/JS CI failures, not every toolchain. Unknown
  failures stay `unknown` unless a model provider is configured.
- SQLite is fine for one instance; the repository layer (`app/storage.py`)
  is the single file to swap for Postgres.
- The sandbox test runner is off by default and only runs a configured
  command in a temp dir; it is not a hardened multi-tenant sandbox.

## Roadmap

- **V2:** fetch source files + push fix branch via GitHub API, diagnosis
  comments on the failing commit, more deterministic fixers
  (formatter runs, lockfile regeneration), Postgres option.
- **V3:** model-proposed patches for test/dependency failures gated by
  confidence + sandbox tests passing before a PR is opened; flaky-test
  detection across run history; metrics over time.

## Resume bullet (use only after it works end to end — no invented metrics)

> Built a CI/CD failure triager + auto-fix PR bot (Python, FastAPI):
> a copy-paste GitHub Actions YAML reports failures to the bot, which
> redacts and classifies the error, auto-fixes small lint/compile/
> dependency/config failures as a human-merged PR opened by the
> workflow's temporary token (no personal token), and sends English
> Telegram diagnoses for coding errors; includes metrics, dashboard,
> CLI and a pytest suite.

Add measured numbers (test count, categories, sample scenarios passed)
only from actual runs. See `PLAN.md` for the design decisions in plain
language.
