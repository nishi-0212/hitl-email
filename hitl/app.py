"""Flask UI + JSON API for the approval workflow."""
import hmac
import json
import os
import time

from flask import Flask, Response, abort, flash, jsonify, redirect, render_template_string, request, url_for

from .db import DB
from .llm import make_llm
from .sender import make_sender
from .workflow import FAILED, PENDING, Worker, Workflow, WorkflowError

BASE = """<!doctype html><html><head><meta charset="utf-8"><title>HITL Email · {{ title }}</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#f6f7f9;--card:#fff;--ink:#1d2330;--mute:#6b7280;--line:#e3e6eb;--acc:#2f5bea;
--ok:#18794e;--warn:#a35200;--bad:#c0262d}
*{box-sizing:border-box}body{margin:0;font:14px/1.5 system-ui,-apple-system,Segoe UI,sans-serif;background:var(--bg);color:var(--ink)}
nav{background:#141a29;color:#fff;padding:10px 24px;display:flex;gap:20px;align-items:center}
nav a{color:#c9d2ff;text-decoration:none}nav a.on{color:#fff;font-weight:600}nav b{margin-right:12px}
nav .badge{background:var(--acc);color:#fff;border-radius:10px;padding:0 7px;font-size:12px;margin-left:4px}
main{max-width:1100px;margin:24px auto;padding:0 20px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:18px;margin-bottom:16px}
h1{font-size:20px;margin:0 0 14px}h2{font-size:16px;margin:0 0 10px}
label{display:block;font-weight:600;margin:10px 0 4px}
input,textarea{width:100%;padding:8px;border:1px solid var(--line);border-radius:6px;font:inherit}
textarea{min-height:110px}
button{border:0;border-radius:6px;padding:8px 14px;font:inherit;font-weight:600;cursor:pointer;color:#fff;background:var(--acc)}
button.ok{background:var(--ok)}button.bad{background:var(--bad)}button.warn{background:var(--warn)}button.ghost{background:#e8ebf2;color:var(--ink)}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:7px 8px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--mute);font-weight:600;font-size:12px;text-transform:uppercase}
.pill{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;font-weight:600;background:#eef0f4}
.s-SENT{background:#dcf5e7;color:var(--ok)}.s-REJECTED,.s-FAILED{background:#fde2e2;color:var(--bad)}
.s-PENDING_APPROVAL{background:#fff1d6;color:var(--warn)}.s-DRAFT_RETRY,.s-SEND_RETRY{background:#ffe9d6;color:var(--warn)}
.r-low{background:#dcf5e7;color:var(--ok)}.r-medium{background:#fff1d6;color:var(--warn)}.r-high,.r-unknown{background:#fde2e2;color:var(--bad)}
.mute{color:var(--mute)}.row{display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end}.row>*{flex:1}
.flash{padding:10px 14px;border-radius:8px;margin-bottom:14px;background:#e6edff}.flash.error{background:#fde2e2}
pre{white-space:pre-wrap;background:#f3f4f7;padding:10px;border-radius:6px;margin:0}
ul.issues{margin:6px 0;padding-left:18px}code{font-size:12px}
</style></head><body>
<nav><b>✉ HITL Email</b>
{% for ep,lbl in [('index','Submit'),('queue','Approval queue'),('requests','All requests'),('failures','Failures'),('audit','Audit log')] %}
<a href="{{ url_for(ep) }}" class="{{ 'on' if request.endpoint==ep }}">{{ lbl }}{% if ep=='queue' and counts.pending %}<span class="badge">{{ counts.pending }}</span>{% endif %}{% if ep=='failures' and counts.failed %}<span class="badge" style="background:#c0262d">{{ counts.failed }}</span>{% endif %}</a>
{% endfor %}<span style="margin-left:auto" class="mute">LLM: {{ llm }} · delivery: {{ sender }}</span></nav>
<main>{% with msgs = get_flashed_messages(with_categories=true) %}{% for cat,m in msgs %}<div class="flash {{cat}}">{{ m }}</div>{% endfor %}{% endwith %}
{{ content|safe }}</main>
{% if refresh %}<script>setTimeout(()=>{if(!document.activeElement||!['TEXTAREA','INPUT'].includes(document.activeElement.tagName))location.reload()},{{refresh}})</script>{% endif %}
</body></html>"""

INDEX = """<div class="card"><h1>1 · Submit an email request</h1>
<p class="mute">Claude drafts the email and an evaluator checks it. Nothing is sent until a human approves it.</p>
<form method="post" action="{{ url_for('submit') }}">
<div class="row"><div><label>Your name / email (requester)</label><input name="requester" required value="Alex Rivera <alex@acme.example>"></div>
<div><label>Recipient email</label><input name="recipient" required placeholder="jordan@client.example"></div></div>
<label>What should the email say?</label>
<textarea name="instructions" required placeholder="Thank Jordan for yesterday's call, confirm we'll send the proposal by Friday, and ask who else should be on the review."></textarea>
<p><button>Submit request</button></p></form>
<details class="mute"><summary>Demo failure-injection tricks</summary><ul>
<li>Recipient <code>name+flaky@x.com</code> → first 2 send attempts fail (watch retries)</li>
<li>Recipient <code>name+bounce@x.com</code> → permanent bounce → Failures page</li>
<li>Recipient domain <code>competitor.example</code> → high risk by policy</li>
<li>Mock LLM only: <code>#llm-flaky</code> / <code>#llm-broken</code> in instructions → transient / permanent draft failures</li></ul></details></div>
<div class="card"><h2>Recent requests</h2>{{ table|safe }}</div>"""

TABLE = """{% if rows %}<table><tr><th>#</th><th>Recipient</th><th>Subject</th><th>Status</th><th>Risk</th><th>Attempts d/s</th><th>Updated</th></tr>
{% for r in rows %}<tr><td><a href="{{ url_for('detail', rid=r.id) }}">{{ r.id }}</a></td><td>{{ r.recipient }}</td>
<td>{{ r.subject or '—' }}</td><td><span class="pill s-{{r.status}}">{{ r.status }}</span>{% if r.last_error %}<div class="mute" style="font-size:12px">{{ r.last_error[:90] }}</div>{% endif %}</td>
<td>{% if r.risk %}<span class="pill r-{{r.risk}}">{{ r.risk }}</span>{% endif %}</td><td>{{ r.draft_attempts }}/{{ r.send_attempts }}</td><td class="mute">{{ ago(r.updated_at) }}</td></tr>{% endfor %}</table>
{% else %}<p class="mute">Nothing here.</p>{% endif %}"""

QUEUE = """<h1>2 · Approval queue <span class="mute" style="font-weight:400">({{ rows|length }} awaiting review)</span></h1>
{% for r in rows %}{% set ev = r.evaluation or {} %}<div class="card">
<div class="row" style="align-items:center"><h2 style="flex:3">#{{ r.id }} → {{ r.recipient }} <span class="mute" style="font-weight:400">from {{ r.requester }}{% if r.revision %} · revision {{ r.revision }}{% endif %}</span></h2>
<div style="text-align:right"><span class="pill r-{{ r.risk }}">risk: {{ r.risk }}</span> {% if ev.score %}<span class="pill">score {{ ev.score }}/10</span>{% endif %}</div></div>
<p class="mute" style="margin:4px 0"><b>Request:</b> {{ r.instructions }}</p>
<div style="background:#f8f9fb;border:1px solid var(--line);border-radius:8px;padding:10px;margin:10px 0">
<b>Evaluation</b> <span class="mute">({{ ev.source }})</span>: {{ ev.summary }}
{% if ev.issues or ev.policy_issues %}<ul class="issues">{% for i in ev.issues %}<li>{{ i }}</li>{% endfor %}{% for i in ev.policy_issues %}<li><b>Policy:</b> {{ i }}</li>{% endfor %}</ul>{% else %}<div class="mute">No issues flagged.</div>{% endif %}</div>
<form method="post" action="{{ url_for('decide', rid=r.id) }}">
<label>Subject</label><input name="subject" value="{{ r.subject }}">
<label>Body <span class="mute" style="font-weight:400">(edits are recorded in the audit log)</span></label><textarea name="body" style="min-height:200px">{{ r.body }}</textarea>
<div class="row"><div><label>Reviewer</label><input name="reviewer" required placeholder="your name"></div>
<div style="flex:2"><label>Note / reason / feedback {% if r.risk=='high' %}<span style="color:var(--bad)">(required to approve high-risk)</span>{% endif %}</label><input name="note"></div></div>
<p class="row" style="flex-wrap:nowrap"><button class="ok" name="action" value="approve">✓ Approve &amp; send</button>
<button class="warn" name="action" value="revise">↻ Request revision</button>
<button class="bad" name="action" value="reject">✗ Reject</button><span style="flex:3"></span></p></form></div>
{% else %}<div class="card mute">Queue is empty. 🎉</div>{% endfor %}"""

DETAIL = """<div class="card"><h1>Request #{{ r.id }} <span class="pill s-{{r.status}}">{{ r.status }}</span>
{% if r.risk %}<span class="pill r-{{r.risk}}">risk: {{ r.risk }}</span>{% endif %}</h1>
<table><tr><th>Requester</th><td>{{ r.requester }}</td><th>Recipient</th><td>{{ r.recipient }}</td></tr>
<tr><th>Reviewer</th><td>{{ r.reviewer or '—' }}</td><th>Message-ID</th><td><code>{{ r.provider_msg_id or '—' }}</code></td></tr>
<tr><th>Draft attempts</th><td>{{ r.draft_attempts }}</td><th>Send attempts</th><td>{{ r.send_attempts }}</td></tr>
<tr><th>Next attempt</th><td>{{ ago(r.next_attempt_at, future=True) if r.next_attempt_at else '—' }}</td><th>Last error</th><td>{{ r.last_error or '—' }}</td></tr></table>
<label>Instructions</label><pre>{{ r.instructions }}</pre>
{% if r.subject %}<label>Subject</label><pre>{{ r.subject }}</pre><label>Body</label><pre>{{ r.body }}</pre>{% endif %}
{% if r.status=='FAILED' %}<form method="post" action="{{ url_for('retry', rid=r.id) }}" style="margin-top:12px"><input type="hidden" name="actor" value="operator"><button class="warn">↻ Retry now</button></form>{% endif %}
{% if r.status=='PENDING_APPROVAL' %}<p><a href="{{ url_for('queue') }}">→ Review in approval queue</a></p>{% endif %}</div>
<div class="card"><h2>Audit trail</h2>{{ audit|safe }}</div>"""

AUDIT_TABLE = """<table><tr><th>Seq</th><th>When</th><th>Req</th><th>Actor</th><th>Action</th><th>Transition</th><th>Details</th></tr>
{% for a in rows %}<tr><td>{{ a.seq }}</td><td class="mute">{{ ts(a.ts) }}</td><td><a href="{{ url_for('detail', rid=a.request_id) }}">{{ a.request_id }}</a></td>
<td>{{ a.actor }}</td><td><b>{{ a.action }}</b></td><td class="mute">{{ a.from_state or '∅' }} → {{ a.to_state }}</td>
<td><code>{{ short(a.details) }}</code></td></tr>{% endfor %}</table>"""

AUDIT = """<div class="card"><h1>Audit log</h1>
<p>Append-only (DB triggers block UPDATE/DELETE) and SHA-256 hash-chained.
Chain check: {% if ok %}<span class="pill s-SENT">✓ intact — {{ n }} entries verified</span>{% else %}<span class="pill s-FAILED">✗ broken at seq {{ bad }}</span>{% endif %}
· <a href="{{ url_for('api_audit') }}">JSON export</a></p>{{ table|safe }}</div>"""

FAILURES = """<div class="card"><h1>Failures (dead-letter)</h1>
<p class="mute">Requests that hit a permanent error or exhausted automatic retries. Retrying resumes at the failed phase
(an already-approved email goes straight back to sending — delivery is idempotent, so it can't double-send).</p>
{% if rows %}<table><tr><th>#</th><th>Recipient</th><th>Phase</th><th>Error</th><th>Attempts d/s</th><th></th></tr>
{% for r in rows %}<tr><td><a href="{{ url_for('detail', rid=r.id) }}">{{ r.id }}</a></td><td>{{ r.recipient }}</td>
<td>{{ 'send' if r.decided_at else 'draft' }}</td><td>{{ r.last_error }}</td><td>{{ r.draft_attempts }}/{{ r.send_attempts }}</td>
<td><form method="post" action="{{ url_for('retry', rid=r.id) }}"><input type="hidden" name="actor" value="operator"><button class="warn">Retry</button></form></td></tr>{% endfor %}</table>
{% else %}<p class="mute">No failures.</p>{% endif %}</div>
<div class="card"><h2>Currently retrying</h2>{{ retrying|safe }}</div>"""


def create_app(db_path=None, outbox=None, start_worker=True, llm=None, sender=None):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    db = DB(db_path or os.environ.get("HITL_DB") or os.path.join(root, "hitl.db"))
    wf = Workflow(db, llm or make_llm(),
                  sender or make_sender(outbox or os.environ.get("HITL_OUTBOX") or os.path.join(root, "outbox")))
    app = Flask(__name__)
    app.secret_key = os.environ.get("HITL_SECRET") or os.urandom(16).hex()
    app.wf = wf

    # HTTP Basic auth for every page and API call, enabled when HITL_PASSWORD is set.
    auth_user = os.environ.get("HITL_USERNAME") or "admin"
    auth_pass = os.environ.get("HITL_PASSWORD") or ""

    @app.before_request
    def require_login():
        if not auth_pass or request.path == "/healthz":
            return None
        a = request.authorization
        if a and hmac.compare_digest(a.username or "", auth_user) \
                and hmac.compare_digest(a.password or "", auth_pass):
            return None
        return Response("Login required", 401, {"WWW-Authenticate": 'Basic realm="HITL Email"'})

    @app.get("/healthz")
    def healthz():
        return jsonify(ok=True, worker=getattr(app, "worker", None) is not None
                       and app.worker.is_alive())
    if start_worker:
        app.worker = Worker(wf, interval=float(os.environ.get("HITL_WORKER_INTERVAL", 1.0)))
        app.worker.start()

    def ago(t, future=False):
        if not t:
            return "—"
        d = (t - time.time()) if future else (time.time() - t)
        if future and d <= 0:
            return "due now"
        s = f"{int(d)}s" if d < 90 else f"{int(d / 60)}m" if d < 5400 else f"{int(d / 3600)}h"
        return f"in {s}" if future else f"{s} ago"

    helpers = dict(ago=ago, ts=lambda t: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)),
                   short=lambda d: (d if len(d) < 160 else d[:157] + "…"))

    def page(title, tpl, refresh=None, **ctx):
        counts = {"pending": db.one("SELECT COUNT(*) n FROM requests WHERE status=?", (PENDING,))["n"],
                  "failed": db.one("SELECT COUNT(*) n FROM requests WHERE status=?", (FAILED,))["n"]}
        content = render_template_string(tpl, **ctx, **helpers)
        return render_template_string(BASE, title=title, content=content, counts=counts, refresh=refresh,
                                      llm=wf.llm.name, sender=wf.sender.name)

    def req_table(where="1=1", args=(), limit=50):
        rows = db.query(f"SELECT * FROM requests WHERE {where} ORDER BY id DESC LIMIT {int(limit)}", args)
        return render_template_string(TABLE, rows=rows, **helpers)

    # ---------------------------------------------------------------- HTML
    @app.get("/")
    def index():
        return page("Submit", INDEX, refresh=4000, table=req_table(limit=10))

    @app.post("/submit")
    def submit():
        try:
            rid = wf.submit(request.form["requester"], request.form["recipient"], request.form["instructions"])
            flash(f"Request #{rid} submitted — Claude is drafting it now.")
        except WorkflowError as e:
            flash(str(e), "error")
        return redirect(url_for("index"))

    @app.get("/queue")
    def queue():
        rows = [wf.get(r["id"]) for r in db.query(
            "SELECT id FROM requests WHERE status=? ORDER BY updated_at", (PENDING,))]
        return page("Queue", QUEUE, rows=rows)

    @app.post("/requests/<int:rid>/decide")
    def decide(rid):
        f, action = request.form, request.form.get("action")
        try:
            if action == "approve":
                wf.approve(rid, f["reviewer"], f.get("note", ""), f.get("subject"), f.get("body"))
                flash(f"#{rid} approved — queued for sending.")
            elif action == "reject":
                wf.reject(rid, f["reviewer"], f.get("note", ""))
                flash(f"#{rid} rejected.")
            elif action == "revise":
                wf.request_revision(rid, f["reviewer"], f.get("note", ""))
                flash(f"#{rid} sent back to Claude for revision.")
            else:
                abort(400)
        except WorkflowError as e:
            flash(f"#{rid}: {e}", "error")
        return redirect(url_for("queue"))

    @app.post("/requests/<int:rid>/retry")
    def retry(rid):
        try:
            wf.manual_retry(rid, request.form.get("actor", "operator"))
            flash(f"#{rid} re-queued.")
        except WorkflowError as e:
            flash(str(e), "error")
        return redirect(request.referrer or url_for("failures"))

    @app.get("/requests")
    def requests():
        return page("Requests", "<div class='card'><h1>All requests</h1>{{ t|safe }}</div>",
                    refresh=4000, t=req_table(limit=500))

    @app.get("/requests/<int:rid>")
    def detail(rid):
        r = wf.get(rid) or abort(404)
        audit = render_template_string(AUDIT_TABLE, rows=db.query(
            "SELECT * FROM audit_log WHERE request_id=? ORDER BY seq", (rid,)), **helpers)
        return page(f"#{rid}", DETAIL, refresh=None if r["status"] in ("SENT", "REJECTED") else 3000,
                    r=r, audit=audit)

    @app.get("/failures")
    def failures():
        rows = db.query("SELECT * FROM requests WHERE status=? ORDER BY updated_at DESC", (FAILED,))
        return page("Failures", FAILURES, refresh=4000, rows=rows,
                    retrying=req_table("status IN ('DRAFT_RETRY','SEND_RETRY')"))

    @app.get("/audit")
    def audit():
        ok, bad, n = db.verify_audit_chain()
        table = render_template_string(AUDIT_TABLE, rows=db.query(
            "SELECT * FROM audit_log ORDER BY seq DESC LIMIT 500"), **helpers)
        return page("Audit", AUDIT, ok=ok, bad=bad, n=n, table=table)

    # ---------------------------------------------------------------- JSON API
    def jerr(e, code=409):
        return jsonify(error=str(e)), code

    @app.post("/api/requests")
    def api_submit():
        d = request.get_json(force=True)
        try:
            return jsonify(id=wf.submit(d.get("requester", ""), d.get("recipient", ""),
                                        d.get("instructions", ""))), 201
        except WorkflowError as e:
            return jerr(e, 400)

    @app.get("/api/requests")
    def api_list():
        st = request.args.get("status")
        rows = db.query("SELECT * FROM requests WHERE status=? ORDER BY id", (st,)) if st \
            else db.query("SELECT * FROM requests ORDER BY id")
        for r in rows:
            r["evaluation"] = json.loads(r["evaluation"]) if r["evaluation"] else None
        return jsonify(rows)

    @app.get("/api/requests/<int:rid>")
    def api_get(rid):
        r = wf.get(rid) or abort(404)
        r["audit"] = db.query("SELECT * FROM audit_log WHERE request_id=? ORDER BY seq", (rid,))
        return jsonify(r)

    @app.post("/api/requests/<int:rid>/<action>")
    def api_action(rid, action):
        d = request.get_json(force=True, silent=True) or {}
        try:
            if action == "approve":
                wf.approve(rid, d.get("reviewer", ""), d.get("note", ""), d.get("subject"), d.get("body"))
            elif action == "reject":
                wf.reject(rid, d.get("reviewer", ""), d.get("reason", ""))
            elif action == "revise":
                wf.request_revision(rid, d.get("reviewer", ""), d.get("feedback", ""))
            elif action == "retry":
                wf.manual_retry(rid, d.get("actor", "api"))
            else:
                abort(404)
        except WorkflowError as e:
            return jerr(e)
        return jsonify(wf.get(rid))

    @app.get("/api/audit")
    def api_audit():
        ok, bad, n = db.verify_audit_chain()
        return jsonify(chain_ok=ok, first_bad_seq=bad, count=n,
                       entries=db.query("SELECT * FROM audit_log ORDER BY seq"))

    return app


def main():
    app = create_app()
    port = int(os.environ.get("PORT", 5000))
    print(f"HITL email automation on http://127.0.0.1:{port}  (LLM={app.wf.llm.name}, "
          f"delivery={app.wf.sender.name})")
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
