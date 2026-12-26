# PLAN — design decisions in plain language

This file is for studying the project: what each part does, why it is built
that way, and the questions an interviewer is likely to ask.

## The one-sentence version

GitHub tells the bot "CI failed" (webhook) → bot downloads the logs → cuts
out just the error → AI model diagnoses the problem → bot messages Vishal
the problem + suggested fix on Telegram. The bot does not fix by itself
(safe-fix PRs are opt-in via ENABLE_AUTO_FIX, off by default).

## Pipeline, file by file

| File | Job |
|---|---|
| `app/main.py` | FastAPI routes: dashboard, triage API, metrics, webhook |
| `app/service.py` | Orchestrates one triage end to end |
| `app/parser.py` | Extracts error blocks from raw logs (never whole logs) |
| `app/redaction.py` | Masks secrets before storage or any model call |
| `app/classifier.py` | Rules-first category + confidence |
| `app/llm.py` | AI diagnosis adapter, called every failure when configured (LLM_ALWAYS) |
| `app/fixer.py` | Opt-in safe-fix planner (ENABLE_AUTO_FIX, off by default) |
| `app/sandbox.py` | Optional isolated patch+test run (off by default) |
| `app/github_client.py` | GitHub API: signature check, log fetch, PR/comment (dry-run default) |
| `app/storage.py` | SQLite run repository + metrics (swap point for Postgres) |
| `app/notifications.py` | Telegram/WhatsApp diagnosis alerts on every failure, anti-spam |
| `app/samples.py` + `demo/sample_logs/` | One broken log per category for the demo |
| `app/cli.py` | Same pipeline from the terminal |

## Decisions and why

**AI on every failure, rules as fallback (final design, 2026-12-24).**
Vishal chose: when a pipeline problem occurs, the bot calls the AI model
and does not try to fix by itself — it reports what the problem was.
`LLM_ALWAYS=true` (default) makes one capped call per failure (4,000
tokens max, redacted extract only); rules classify first and remain the
fallback if the provider is unconfigured/down, so the demo works with
zero keys. `LLM_ALWAYS=false` restores low-confidence-only calling.

**Only the error extract moves.** Whole CI logs are huge and may contain
secrets. The parser keeps error lines ±2 context lines; redaction runs
before storage and before any model call. Smaller input = cheaper, safer,
and the diagnosis shows the *exact* lines, which is what a human wants.

**Diagnosis-only by default.** `ENABLE_AUTO_FIX=false` means no patch
planning, no sandbox, no PR — regardless of category/confidence. The
deterministic fixer remains behind that opt-in gate for later.

**Deterministic fixes only in V1.** Removing an unused import, adding a
missing stdlib import, renaming a typo'd config key, formatting — these
edits are mechanical and reviewable as a small diff. Test failures and
dependency problems need judgement, so V1 only explains them.

**Human merges, always.** The bot opens PRs; it has no merge path at all.
Dry-run is the default for every write to GitHub, and sandbox execution is
off by default. Safety gates are config, not code comments.

**Idempotent webhook.** GitHub retries deliveries. The delivery id is a
unique column; a redelivery returns the existing run instead of triaging
twice. Signature verification is HMAC-SHA256 with constant-time compare.

**SQLite behind a repository.** One small instance doesn't need Postgres
yet. All SQL lives in `storage.py`, so the swap is one file. Every run is
stored — that history is what powers metrics and, later, flaky detection.

**Phone notifications, dry-run first.** Every triaged failure sends a
diagnosis message (problem, cause, suggested fix, exact error line);
"big" issues (unknown, low confidence, test/dependency, config/compile
with no safe fix, or repeats) get the urgent header instead. Telegram is the primary channel (free
Bot API, two-minute setup); WhatsApp is a real Meta Cloud API adapter but
needs a business number and template messages outside the 24h window, so
it is the optional second channel. Both sit behind one interface, are
selected by `NOTIFY_CHANNELS`, and default to a dry-run/log channel that
records the exact message on the dashboard — so the demo shows real
messages with zero accounts. Anti-spam is dedup per run+event+channel
(database-enforced for actual sends) plus a cooldown on repeat big-issue
alerts; fix-ready messages are never cooled down. A later
`workflow_run` success sends exactly one message per GitHub run id:
"green again" tied to the earlier failure when it follows one, otherwise
a plain "Pipeline passed" (`NOTIFY_ON_SUCCESS`, default on; no AI call).
Notification failures
are recorded and swallowed — alerting must never break triage, and
messages carry no secrets or raw logs.

**Provider-independent model layer.** Ollama on EC2 vs a cloud API key was
an open decision, so neither is baked in: `LLM_PROVIDER` + base URL +
model + key in `.env` covers Ollama, any OpenAI-compatible API, Gemini, and
Anthropic/Claude (Messages API; the ~204k Haiku tokens are the
backup/escalation budget next to the ~1.5M-token main key).
Changing provider is a config edit, not a rewrite.

## Interview questions to be ready for

- *Why not just send the whole log to an LLM?* Cost, latency, secrets.
  Only the redacted error extract is sent, capped at 4,000 tokens/run.
- *How do you stop the bot from making a bad fix?* Category allowlist +
  confidence threshold + small diffs + PR review + never merges + dry-run
  defaults.
- *What if GitHub sends the webhook twice?* Delivery-id dedup in storage.
- *How do you verify webhooks are really from GitHub?* HMAC signature with
  a shared secret, constant-time comparison, reject with 401.
- *Where can this break?* New toolchains (unknown category), logs without
  the source file (described fix instead of patch), model provider down
  (falls back to rules), GitHub API limits (log fetch failure → triage
  with what we have).
- *How do you avoid notification spam?* One message per
  run+event+channel, plus a cooldown on repeats of the same
  repo+workflow+category.
- *How would you scale it?* Queue between webhook and triage, Postgres,
  per-repo config, caching log fetches, horizontal workers — the pipeline
  stages are already separate functions.

## V1 / V2 / V3

- **V1 (this build):** webhook → parse → classify → AI diagnosis on every
  failure → Telegram/dashboard report; diagnosis-only by default
  (ENABLE_AUTO_FIX opt-in); CLI; samples; dry-run notifications default.
- **V2:** fetch source files and push the fix branch via GitHub API so PRs
  are fully real; diagnosis comments; more fixers; Postgres option.
- **V3:** model-proposed patches for harder categories, gated by confidence
  *and* sandbox tests passing; flaky detection from run history.
