# Demo plan

Two ways to demo, neither needs a phone number, a paid account, or a key:

## 1. Local demo (works today)

```bash
.venv/bin/uvicorn app.main:app --port 8000   # http://127.0.0.1:8000
```

Click the sample-failure buttons (one per category) or paste a real log.
`sample_logs/` holds the intentionally broken logs; the deterministic ones
(lint, missing import, config typo) also show the generated patch and the
dry-run PR.

## 2. Public demo repo (the resume demo, later)

Create a small public repo (e.g. `cicd-triager-demo`) with a CI workflow and
one intentionally broken branch per failure type:

| Branch | Breakage | Expected bot behaviour |
|---|---|---|
| `demo/unused-import` | unused import, ruff in CI | diagnosis + fix PR removing the import |
| `demo/missing-import` | `NameError: name 'os' is not defined` | diagnosis + fix PR adding `import os` |
| `demo/config-typo` | `pythn-version` in workflow YAML | diagnosis + fix PR renaming the key |
| `demo/failing-test` | one failing pytest | diagnosis comment, no patch |
| `demo/bad-pin` | nonexistent package version | diagnosis comment, no patch |

Point the demo repo's webhook at the deployed bot (EC2). Each push to a
broken branch produces a diagnosis on the dashboard and, for the safe
categories, a fix PR. **The PRs are the demo** — a recruiter can open the
repo and see the bot's work without running anything. Record a 60-second
video of push → failure → diagnosis → PR as the permanent fallback.
