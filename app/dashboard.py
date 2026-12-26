"""Dashboard/demo page. Self-contained HTML/CSS/JS, no CDN, works offline.
Every control is wired to a real API endpoint — no fake buttons."""

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CI/CD Failure Triager</title>
<style>
  :root { --bg:#0b1020; --card:#141b33; --card2:#1a2342; --text:#e8ecf8; --muted:#9aa6c7;
          --accent:#5eead4; --accent2:#818cf8; --border:#26315c; --bad:#fda4af; --good:#6ee7b7; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
         background:linear-gradient(160deg,var(--bg),#101736); color:var(--text); min-height:100vh; }
  header { padding:28px 20px 8px; max-width:1100px; margin:0 auto; }
  h1 { margin:0 0 6px; font-size:clamp(24px,4vw,36px); }
  h1 .grad { background:linear-gradient(90deg,var(--accent),var(--accent2));
             -webkit-background-clip:text; background-clip:text; color:transparent; }
  .sub { color:var(--muted); max-width:720px; line-height:1.5; margin:0; }
  main { max-width:1100px; margin:0 auto; padding:18px 20px 48px; display:grid; gap:18px; }
  .card { background:var(--card); border:1px solid var(--border); border-radius:16px; padding:18px; }
  .card h2 { margin:0 0 12px; font-size:17px; }
  .stats { display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:12px; }
  .stat { background:var(--card2); border:1px solid var(--border); border-radius:12px; padding:14px; }
  .stat .num { font-size:26px; font-weight:700; }
  .stat .lbl { color:var(--muted); font-size:13px; margin-top:2px; }
  .samples { display:flex; flex-wrap:wrap; gap:8px; }
  button { background:var(--card2); color:var(--text); border:1px solid var(--border);
           border-radius:999px; padding:8px 14px; cursor:pointer; font-size:14px; }
  button:hover, button:focus-visible { border-color:var(--accent); outline:none; }
  button.primary { background:linear-gradient(90deg,#0d9488,#4f46e5); border:none; font-weight:600; }
  textarea { width:100%; min-height:120px; background:#0d1430; color:var(--text);
             border:1px solid var(--border); border-radius:12px; padding:12px; font-family:ui-monospace,monospace; }
  .grid { display:grid; grid-template-columns:1fr 1fr; gap:18px; }
  @media (max-width:800px){ .grid{ grid-template-columns:1fr; } }
  .run { padding:10px 12px; border:1px solid var(--border); border-radius:12px; margin-bottom:8px;
         cursor:pointer; background:var(--card2); width:100%; text-align:left; }
  .run:hover { border-color:var(--accent); }
  .badge { display:inline-block; padding:2px 9px; border-radius:999px; font-size:12px; font-weight:600;
           background:#134e4a; color:var(--accent); }
  .badge.unknown { background:#4c0519; color:var(--bad); }
  .muted { color:var(--muted); font-size:13px; }
  pre { background:#0d1430; border:1px solid var(--border); border-radius:12px; padding:12px;
        overflow:auto; font-size:13px; line-height:1.45; white-space:pre-wrap; word-break:break-word; }
  .conf { height:8px; background:#0d1430; border-radius:99px; overflow:hidden; margin:6px 0 12px; }
  .conf > div { height:100%; background:linear-gradient(90deg,var(--accent),var(--accent2)); }
  .empty { color:var(--muted); padding:14px 0; }
</style>
</head>
<body>
<header>
  <h1>CI/CD <span class="grad">Failure Triager</span></h1>
  <p class="sub">When GitHub Actions fails, this bot reads the logs, extracts the exact
  error, asks the AI model what the problem was, and reports the diagnosis +
  suggested fix. Small lint/compile/dependency/config failures get an auto-fix PR via the YAML path; coding errors are diagnosis-only.</p>
</header>
<main>
  <section class="stats" id="stats" aria-label="Metrics"></section>

  <section class="card">
    <h2>Triage a sample failure</h2>
    <div class="samples" id="samples"></div>
    <h2 style="margin-top:20px">…or paste a CI log</h2>
    <label class="muted" for="log">Log text</label>
    <textarea id="log" placeholder="Paste GitHub Actions log output here"></textarea>
    <p><button class="primary" id="triageBtn">Triage this log</button>
       <span class="muted" id="triageMsg" role="status"></span></p>
  </section>

  <div class="grid">
    <section class="card">
      <h2>Recent runs</h2>
      <div id="runs"><p class="empty">Loading…</p></div>
    </section>
    <section class="card">
      <h2>Run detail</h2>
      <div id="detail"><p class="empty">Pick a sample above or click a run.</p></div>
    </section>
  </div>

  <section class="card">
    <h2>Phone notifications</h2>
    <p class="muted">Big issues and every solved fix can message you on Telegram
    (recommended, free) or WhatsApp. Dry-run is the default: messages are
    recorded here exactly as they would be sent, and nothing leaves the bot.</p>
    <div id="channels"><p class="empty">Loading…</p></div>
    <p><button class="primary" id="testNotifyBtn">Send test notification (dry-run)</button>
       <span class="muted" id="testNotifyMsg" role="status"></span></p>
    <div id="notifications"><p class="empty">Loading…</p></div>
  </section>
</main>
<script>
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));

async function loadMetrics() {
  const m = await (await fetch("/api/metrics")).json();
  const cards = [
    [m.total_runs, "runs triaged"],
    [Math.round(m.diagnosis_rate * 100) + "%", "diagnosed (not unknown)"],
    [m.patches_proposed, "safe-fix patches proposed"],
    [m.prs_created_or_dry_run, "fix PRs (incl. dry-run)"],
    [m.llm_estimated_tokens, "model tokens used (est., rules = 0)"],
  ];
  $("stats").innerHTML = cards.map(([n, l]) =>
    `<div class="stat"><div class="num">${esc(n)}</div><div class="lbl">${esc(l)}</div></div>`).join("");
}

function showDetail(run) {
  const pct = Math.round(run.confidence * 100);
  $("detail").innerHTML = `
    <p><span class="badge ${run.category === "unknown" ? "unknown" : ""}">${esc(run.category)}</span>
       <span class="muted">run #${run.id} · ${esc(run.source)} · via ${esc(run.diagnosis_source)}</span></p>
    <div class="muted">Confidence ${pct}%</div>
    <div class="conf"><div style="width:${pct}%"></div></div>
    <p><strong>Root cause:</strong> ${esc(run.root_cause)}</p>
    <p><strong>Suggested fix:</strong> ${esc(run.suggested_fix)}</p>
    ${run.patch_description ? `<p><strong>Safe-fix plan:</strong> ${esc(run.patch_description)}
       <span class="muted">(${esc(run.patch_status)}, PR: ${esc(run.pr_status)})</span></p>` : ""}
    ${run.patch ? `<pre>${esc(run.patch)}</pre>` : ""}
    ${(run.notifications && run.notifications.length) ? `<p class="muted">Notifications for this run</p>` +
      run.notifications.map(n => `<pre>${esc(n.event)} via ${esc(n.channel)} (${esc(n.status)})\n${esc(n.message)}</pre>`).join("") : ""}
    <p class="muted">Exact error lines</p>
    <pre>${esc((run.error_lines || []).join("\\n") || "(none extracted)")}</pre>`;
}

async function loadRuns() {
  const runs = await (await fetch("/api/runs?limit=20")).json();
  $("runs").innerHTML = runs.length ? runs.map(r => `
    <button class="run" data-id="${r.id}">
      <span class="badge ${r.category === "unknown" ? "unknown" : ""}">${esc(r.category)}</span>
      <strong>#${r.id}</strong> <span class="muted">${esc(r.repo || r.source)} · ${Math.round(r.confidence * 100)}%</span>
      <div class="muted">${esc(r.root_cause)}</div>
    </button>`).join("")
    : '<p class="empty">No runs yet — triage a sample failure above.</p>';
  document.querySelectorAll(".run").forEach(el =>
    el.addEventListener("click", async () => {
      showDetail(await (await fetch("/api/runs/" + el.dataset.id)).json());
    }));
}

async function loadNotifications() {
  const data = await (await fetch("/api/notifications?limit=20")).json();
  $("channels").innerHTML = data.channels.map(c => `
    <p class="muted"><span class="badge">${esc(c.channel)}</span>
      ${c.selected ? "selected" : "not selected"} ·
      ${c.configured ? "configured" : "not configured"} ·
      ${c.dry_run ? "dry-run" : "live"}</p>`).join("");
  const items = data.notifications;
  $("notifications").innerHTML = items.length ? items.map(n => `
    <div class="run" style="cursor:default">
      <span class="badge">${esc(n.event)}</span>
      <strong>${esc(n.channel)}</strong>
      <span class="muted">${esc(n.status)}${n.run_id ? " · run #" + n.run_id : ""} · ${esc(n.created_at)}</span>
      <pre>${esc(n.message)}</pre>
      <div class="muted">${esc(n.detail)}</div>
    </div>`).join("")
    : '<p class="empty">No notifications yet — triage a sample failure above.</p>';
}

async function refresh(run) {
  if (run) showDetail(run);
  await Promise.all([loadMetrics(), loadRuns(), loadNotifications()]);
}

$("testNotifyBtn").addEventListener("click", async () => {
  $("testNotifyMsg").textContent = "Sending dry-run…";
  const res = await fetch("/api/notifications/test", { method: "POST" });
  $("testNotifyMsg").textContent = res.ok
    ? "Recorded below — nothing was sent to Telegram/WhatsApp."
    : "Test notification failed.";
  if (res.ok) await loadNotifications();
});

async function loadSamples() {
  const samples = await (await fetch("/api/samples")).json();
  $("samples").innerHTML = samples.map(s =>
    `<button data-sample="${esc(s.name)}">${esc(s.label)}</button>`).join("");
  document.querySelectorAll("[data-sample]").forEach(el =>
    el.addEventListener("click", async () => {
      const res = await fetch("/api/samples/" + el.dataset.sample + "/triage", { method: "POST" });
      await refresh(await res.json());
    }));
}

$("triageBtn").addEventListener("click", async () => {
  const log = $("log").value.trim();
  if (!log) { $("triageMsg").textContent = "Paste a log first."; return; }
  $("triageMsg").textContent = "Triaging…";
  const res = await fetch("/api/triage", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ log_text: log }),
  });
  $("triageMsg").textContent = res.ok ? "Done." : "Triage failed.";
  if (res.ok) await refresh(await res.json());
});

loadSamples();
refresh(null);
</script>
</body>
</html>
"""
