# 📧 Human-in-the-Loop Email Automation

![Python](https://img.shields.io/badge/Python-blue?logo=python&logoColor=white)
![Flask](https://img.shields.io/badge/Flask-black?logo=flask&logoColor=white)
![Claude](https://img.shields.io/badge/Claude-D97757?logo=anthropic&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-003B57?logo=sqlite&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-2496ED?logo=docker&logoColor=white)

Claude drafts emails, an evaluator checks them, and a person approves each one before it is sent. Every step is written to a tamper-evident audit log.

---

## ✨ Features

| Requirement | Implementation |
|---|---|
| **Approval queue** | `/queue`: the draft, Claude's evaluation (score, risk, issues) and policy findings. The reviewer can edit the subject and body before approving. |
| **Approve / reject** | Approve, Reject (reason required) or Request revision (Claude redrafts using the feedback, up to 3 rounds). High-risk drafts need an approval note. A human edit re-runs the policy checks and is saved in the audit log as a before/after diff. |
| **Retry mechanism** | Background worker retries with exponential backoff and full jitter. Errors are classed as transient (429, 5xx, 529, timeouts, SMTP 4xx) or permanent (400/401, refusal, SMTP 5xx bounce). The SDK's own retries run first. Defaults: up to 4 draft attempts and 5 send attempts, then dead-letter. |
| **Audit logs** | `/audit` and `/api/audit`. Each state change writes its audit row in the same transaction. The log is append-only (SQLite triggers block UPDATE and DELETE) and SHA-256 hash-chained, and the chain is checked when you view it. |
| **Failure handling** | `/failures` is the dead-letter list. Manual retry restarts at the phase that failed. Sends use an idempotency key, so a retry after a crash never sends twice. Jobs stuck in DRAFTING or SENDING past their lease are recovered. If the evaluator is down, the draft still goes to a person, marked risk `unknown`. Approval is compare-and-set, so a request can't be approved twice. |

---

## 🧠 How It Works

```
submit ─▶ Claude drafts ─▶ Claude evaluates + policy rules ─▶ APPROVAL QUEUE ─▶ approve ─▶ send ─▶ SENT
                │                                               │   │                     │
         transient error ─▶ retry with backoff        reject ◀──┘   └─▶ revise (Claude redrafts with feedback)
                └────── permanent / retries exhausted ─▶ FAILED (dead-letter) ─▶ manual retry ◀──┘
```

---

## 💡 Example

| Input | Result |
|---|---|
| Recipient `x+flaky@domain.com` | The first 2 sends fail; it then sends on attempt 3. |
| Recipient `x+bounce@domain.com` | Permanent 550 bounce; the request goes to Failures. |
| Recipient domain `competitor.example` | Marked high risk by policy; approval needs a note. |
| `#llm-flaky` or `#llm-broken` in the instructions (mock LLM only) | Transient or permanent drafting failure. |

---

## 📁 Project Structure

- `hitl/workflow.py`: the state machine, retries and backoff, policy checks, crash recovery and the worker
- `hitl/llm.py`: Claude drafter and evaluator, error classification and the mock LLM
- `hitl/sender.py`: outbox and SMTP senders with idempotency
- `hitl/db.py`: SQLite schema and the hash-chained audit log
- `hitl/app.py`: Flask UI and JSON API

Config via `.env` (see `.env.example`): `HITL_MODEL`, `HITL_MAX_DRAFT_ATTEMPTS`, `HITL_MAX_SEND_ATTEMPTS`, `HITL_BACKOFF_BASE`, `HITL_BACKOFF_CAP`, `HITL_LEASE_SECONDS`, `HITL_MAX_REVISIONS`, `HITL_BLOCKED_DOMAINS`, `HITL_LLM=mock|claude`.

---

## 🚀 Run Locally

```bash
pip install -r requirements.txt
cp .env.example .env          # then put your settings in .env
python -m hitl.app            # http://127.0.0.1:5000
```

All settings are read from `.env` (gitignored). Variables already set in your shell take precedence.

- **With `ANTHROPIC_API_KEY` set**, drafting and evaluation use Claude (`claude-opus-5-5`, structured JSON output, server-side refusal fallback enabled).
- **Without a key**, it uses a deterministic mock LLM, so the whole workflow still runs offline.
- Delivery writes `.eml` files to `./outbox/` by default. Set `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD` and `SMTP_FROM` to send real mail.

Other ways to run it:

```bash
python run_demo.py            # headless walkthrough of every path
python -m pytest -q           # 16 tests
```

---

## 🔌 API

```
POST /api/requests                 {requester, recipient, instructions}
GET  /api/requests[?status=PENDING_APPROVAL]
GET  /api/requests/<id>            (includes audit trail)
POST /api/requests/<id>/approve    {reviewer, note?, subject?, body?}
POST /api/requests/<id>/reject     {reviewer, reason}
POST /api/requests/<id>/revise     {reviewer, feedback}
POST /api/requests/<id>/retry      {actor}
GET  /api/audit                    {chain_ok, entries[]}
```

---

## ☁️ Deployment

Production runs `gunicorn wsgi:app` from the `Dockerfile`. `wsgi.py` won't start unless `HITL_PASSWORD` and `HITL_SECRET` are set, and once they are, every page and API call asks for a login (HTTP Basic auth).

Requirements for any host:
1. **Persistent disk mounted at `/data`.** The SQLite database and outbox live there; without it, every redeploy wipes the queue and the audit log.
2. **One always-on instance with one gunicorn worker process.** The retry/send worker runs inside the web process, so hosts that sleep idle apps will pause retries and sending too.
3. **Environment variables** (set on the host, not in a committed file): `HITL_PASSWORD`, `HITL_SECRET`, `ANTHROPIC_API_KEY`, plus `SMTP_*` to send real mail. Without SMTP, "sent" emails are only written to `/data/outbox`.

Health check: `GET /healthz` (no login needed).

Run the production image locally:
```bash
docker build -t hitl-email .
docker run -p 8000:8000 --env-file .env -v hitl-data:/data hitl-email
```

---

## 🔧 Tech Stack

### 🧩 Languages
![Python](https://img.shields.io/badge/Python-blue?logo=python&logoColor=white)

### ⚙️ Backend
![Flask](https://img.shields.io/badge/Flask-black?logo=flask&logoColor=white)

### 🧠 AI & LLMs
![Claude](https://img.shields.io/badge/Claude-D97757?logo=anthropic&logoColor=white)

### 📊 Data & Storage
![SQLite](https://img.shields.io/badge/SQLite-003B57?logo=sqlite&logoColor=white)

### 🧰 Tools & Deployment
![Pytest](https://img.shields.io/badge/Pytest-0A9EDC?logo=pytest&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-2496ED?logo=docker&logoColor=white)
