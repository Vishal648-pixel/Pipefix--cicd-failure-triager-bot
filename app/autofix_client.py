"""The workflow-side auto-fix client script.

Served by GET /autofix-client.py so the YAML a user pastes into their
repo stays tiny:

    - if: failure()
      env: {GH_TOKEN: "${{ github.token }}"}
      run: curl -fsSL "$BOT/autofix-client.py" | python3 -

The script (stdlib only) reads ci.log, finds the source file named in
the error, reports log + source to the bot, and — only when the bot
returns a validated fix — applies it on an autofix/... branch, pushes
with the temporary GITHUB_TOKEN, opens a PR with the gh CLI, and asks
the bot to send the English "fix ready" Telegram message with the PR
link. Coding errors / low confidence: the bot has already sent the
diagnosis message, and this script changes nothing.
"""

CLIENT_SCRIPT = r'''#!/usr/bin/env python3
"""CI/CD triager auto-fix client: report failure, apply fix PR if offered."""
import base64, json, os, re, subprocess, sys, urllib.request, uuid

BOT = os.environ.get("BOT", "").rstrip("/")
CHAT_ID = os.environ.get("CHAT_ID", "")
REPO = os.environ.get("GITHUB_REPOSITORY", "")
WORKFLOW = os.environ.get("GITHUB_WORKFLOW", "CI")
BRANCH = os.environ.get("GITHUB_REF_NAME", "")
RUN_ID = os.environ.get("GITHUB_RUN_ID", "")
ACTOR = os.environ.get("GITHUB_ACTOR", "")
FIX_MODE = os.environ.get("FIX_MODE", "direct")  # direct | pr
RUN_URL = "%s/%s/actions/runs/%s" % (
    os.environ.get("GITHUB_SERVER_URL", "https://github.com"), REPO, RUN_ID)
MAX_SOURCE = 12000


def post(fields, files=None):
    boundary = uuid.uuid4().hex
    body = b""
    for name, value in fields.items():
        body += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                 % (boundary, name, value)).encode()
    for name, (filename, data) in (files or {}).items():
        body += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"; "
                 "filename=\"%s\"\r\nContent-Type: text/plain\r\n\r\n"
                 % (boundary, name, filename)).encode() + data + b"\r\n"
    body += ("--%s--\r\n" % boundary).encode()
    req = urllib.request.Request(
        BOT + "/api/report", data=body, method="POST",
        headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.loads(resp.read().decode() or "{}")


def base_fields(status):
    return {"status": status, "chat_id": CHAT_ID, "repo": REPO,
            "workflow": WORKFLOW, "branch": BRANCH, "run_url": RUN_URL}


def usable(path):
    if (not path or path == "ci.log" or "node_modules/" in path
            or ".test." in path or ".spec." in path
            or path.startswith(("tests/", "test/"))
            or path.endswith(("-lock.json", ".lock", ".lockb"))):
        return False
    return os.path.isfile(path) and os.path.getsize(path) <= MAX_SOURCE


def find_source(log):
    # Bare package import / install failure -> the manifest is the fix target.
    if re.search(r"(Cannot find module|Module not found|Failed to resolve "
                 r"import)\s+['\"](?!\.)", log) and usable("package.json"):
        return "package.json"
    if re.search(r"ETARGET|No matching version|Could not find a version|"
                 r"is not in this registry|404.*Not Found", log):
        for manifest in ("package.json", "requirements.txt"):
            if usable(manifest):
                return manifest
    for match in re.finditer(
            r"[\w@./-]+\.(?:tsx?|jsx?|py|json|ya?ml|toml|css|html|txt)\b", log):
        raw = match.group(0).lstrip("/")
        parts = raw.split("/")
        # Log paths may be absolute runner paths; try every suffix.
        for i in range(len(parts)):
            candidate = "/".join(parts[i:])
            if usable(candidate):
                return candidate
    return ""


def run(cmd):
    print("+", " ".join(cmd))
    return subprocess.run(cmd, capture_output=True, text=True)


def notify(status, **extra):
    try:
        fields = base_fields(status)
        fields.update(extra)
        post(fields)
    except Exception as exc:  # PR link is still in the Actions log
        print("Could not notify bot (%s): %s" % (status, exc))


def main():
    if not BOT or not CHAT_ID:
        print("BOT/CHAT_ID env missing; skipping triager report.")
        return 0
    log = ""
    if os.path.exists("ci.log"):
        log = open("ci.log", errors="replace").read()
    source = find_source(log)
    fields = base_fields("failed")
    # Loop guard: never auto-fix an autofix branch (diagnosis still sent).
    # Loop guard: never auto-fix an autofix branch or the bot's own commit.
    fields["autofix"] = "0" if (BRANCH.startswith("autofix/")
                                or ACTOR == "github-actions[bot]") else "1"
    files = {"log": ("ci.log", log.encode())}
    if source:
        fields["source_path"] = source
        files["source_file"] = (os.path.basename(source),
                                open(source, "rb").read())
        print("Sending log + source file to triager bot:", source)
    try:
        result = post(fields, files)
    except Exception as exc:
        print("Triager bot unreachable:", exc)
        return 0
    fix = result.get("autofix") or {}
    print("Bot reply:", fix.get("message") or result.get("status"))
    if not fix.get("fixable"):
        return 0  # diagnosis/coding-error message already sent by the bot
    path = fix.get("file") or ""
    if not path or path.startswith("/") or ".." in path.split("/"):
        print("Refusing unsafe fix path:", path)
        return 0
    try:
        content = base64.b64decode(fix["content_b64"])
        with open(path, "wb") as fh:
            fh.write(content)
        if run(["git", "diff", "--quiet", "--", path]).returncode == 0:
            print("Fix produced no change; no PR opened.")
            notify("fix_failed", fix_description="Fix produced no change.")
            return 0
        description = fix.get("description") or "Automated small CI fix."
        run(["git", "config", "user.name", "github-actions[bot]"])
        run(["git", "config", "user.email",
             "41898282+github-actions[bot]@users.noreply.github.com"])
        if FIX_MODE == "direct":
            # Commit the small fix straight to the failing branch so the
            # pipeline itself goes green. Coding errors never reach here.
            run(["git", "add", "--", path])
            if run(["git", "commit", "-m",
                    "fix(ci): " + description]).returncode != 0:
                raise RuntimeError("git commit failed")
            if run(["git", "push", "origin",
                    "HEAD:refs/heads/" + (BRANCH or "main")]).returncode != 0:
                raise RuntimeError("git push failed (check workflow "
                                   "permissions: contents: write)")
            sha = run(["git", "rev-parse", "HEAD"]).stdout.strip()
            # GITHUB_TOKEN pushes do not trigger workflows; dispatch one.
            run(["gh", "workflow", "run", WORKFLOW,
                 "--ref", BRANCH or "main"])
            commit_url = "https://github.com/%s/commit/%s" % (REPO, sha)
            print("Fix committed directly:", commit_url)
            notify("fix_pr", pr_url=commit_url,
                   category=fix.get("category", ""),
                   confidence=str(fix.get("confidence", "")),
                   fix_description=description +
                   " (committed directly; pipeline re-running)")
            return 0
        branch = "autofix/%s-%s" % (fix.get("category", "ci"), RUN_ID or "run")
        if run(["git", "checkout", "-b", branch]).returncode != 0:
            raise RuntimeError("could not create branch " + branch)
        run(["git", "add", "--", path])
        if run(["git", "commit", "-m", "fix(ci): " + description]).returncode != 0:
            raise RuntimeError("git commit failed")
        if run(["git", "push", "origin", "HEAD:refs/heads/" + branch]).returncode != 0:
            raise RuntimeError("git push failed (check workflow permissions)")
        body = ("Automated auto-fix by the CI/CD triager bot.\n\n"
                "Category: %s (confidence %s)\nFix: %s\nFailed run: %s\n\n"
                "Human review required - the bot never merges. "
                "Please review and merge this PR yourself."
                % (fix.get("category"), fix.get("confidence"),
                   description, RUN_URL))
        pr = run(["gh", "pr", "create", "--base", BRANCH or "main",
                  "--head", branch, "--title", "fix(ci): " + description,
                  "--body", body])
        pr_url = (pr.stdout or "").strip().splitlines()[-1] if pr.stdout else ""
        if pr.returncode != 0 or not pr_url.startswith("http"):
            # Branch is pushed; GitHub blocks Actions from opening PRs
            # unless a repo setting allows it. Send a one-click compare
            # link instead of a failure: YAML-only, zero setup.
            compare = "https://github.com/%s/compare/%s...%s?expand=1" % (
                REPO, BRANCH or "main", branch)
            print("PR creation blocked; fix branch pushed:", compare)
            notify("fix_pr", pr_url=compare,
                   category=fix.get("category", ""),
                   confidence=str(fix.get("confidence", "")),
                   fix_description=description +
                   " (one click on the link opens the PR)")
            return 0
        print("Auto-fix PR opened:", pr_url)
        notify("fix_pr", pr_url=pr_url, category=fix.get("category", ""),
               confidence=str(fix.get("confidence", "")),
               fix_description=description)
    except Exception as exc:
        print("Auto-fix PR step failed:", exc)
        notify("fix_failed", fix_description=str(exc)[:300])
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''
