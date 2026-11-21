"""The human-in-the-loop state machine.

  SUBMITTED ──draft+evaluate──▶ PENDING_APPROVAL ──approve──▶ APPROVED ──send──▶ SENT
      ▲  │                          │      │                      │
      │  └─transient─▶ DRAFT_RETRY  │      └─reject──▶ REJECTED   └─transient─▶ SEND_RETRY
      │                             │                             (backoff, then back to SENDING)
      └──────── request revision ───┘
  Exhausted retries or a permanent error ──▶ FAILED (dead-letter; a human can retry it)

Every transition is a compare-and-set on the current status inside a transaction, and
writes an audit row in the same transaction, so the log and the state never diverge and
two reviewers can't both approve the same item.
"""
import json
import os
import random
import re
import threading
import time
import uuid

from .db import DB
from .llm import PermanentError, TransientError

SUBMITTED, DRAFTING, DRAFT_RETRY = "SUBMITTED", "DRAFTING", "DRAFT_RETRY"
PENDING, APPROVED, SENDING, SEND_RETRY = "PENDING_APPROVAL", "APPROVED", "SENDING", "SEND_RETRY"
SENT, REJECTED, FAILED = "SENT", "REJECTED", "FAILED"
TERMINAL = {SENT, REJECTED}

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PLACEHOLDER_RE = re.compile(r"\[(?:name|recipient|company|date|your name|insert[^\]]*)\]|\{\{.*?\}\}", re.I)


class WorkflowError(Exception):
    pass


class Config:
    max_draft_attempts = int(os.environ.get("HITL_MAX_DRAFT_ATTEMPTS", 4))
    max_send_attempts = int(os.environ.get("HITL_MAX_SEND_ATTEMPTS", 5))
    backoff_base = float(os.environ.get("HITL_BACKOFF_BASE", 2.0))   # seconds
    backoff_cap = float(os.environ.get("HITL_BACKOFF_CAP", 300.0))
    lease_seconds = float(os.environ.get("HITL_LEASE_SECONDS", 300.0))
    max_revisions = int(os.environ.get("HITL_MAX_REVISIONS", 3))
    blocked_domains = {d.strip().lower() for d in
                       os.environ.get("HITL_BLOCKED_DOMAINS", "competitor.example").split(",") if d.strip()}


def backoff(attempt, cfg=Config):
    """Exponential backoff with full jitter."""
    return random.uniform(0, min(cfg.backoff_cap, cfg.backoff_base * 2 ** (attempt - 1)))


def policy_checks(recipient, subject, body):
    """Deterministic rules that run regardless of the model's opinion."""
    issues, risk = [], "low"
    domain = recipient.rsplit("@", 1)[-1].lower()
    if domain in Config.blocked_domains:
        issues.append(f"Recipient domain '{domain}' is on the blocked list")
        risk = "high"
    if PLACEHOLDER_RE.search(subject + " " + body):
        issues.append("Draft contains an unfilled template placeholder")
        risk = max(risk, "medium", key=RISK_ORDER.index)
    if len(body) > 5000:
        issues.append("Body is unusually long (>5000 chars)")
        risk = max(risk, "medium", key=RISK_ORDER.index)
    if not subject.strip():
        issues.append("Subject is empty")
        risk = max(risk, "medium", key=RISK_ORDER.index)
    return issues, risk


RISK_ORDER = ["low", "medium", "unknown", "high"]


class Workflow:
    def __init__(self, db: DB, llm, sender, cfg=Config):
        self.db, self.llm, self.sender, self.cfg = db, llm, sender, cfg

    # ------------------------------------------------------------------ helpers
    def get(self, rid):
        r = self.db.one("SELECT * FROM requests WHERE id=?", (rid,))
        if r and r["evaluation"]:
            r["evaluation"] = json.loads(r["evaluation"])
        return r

    def _transition(self, conn, rid, expect, new, actor, action, details=None, **fields):
        """Compare-and-set the status; raises if the row isn't in an expected state."""
        expect = (expect,) if isinstance(expect, str) else tuple(expect)
        prev = conn.execute("SELECT status FROM requests WHERE id=?", (rid,)).fetchone()
        fields["status"], fields["updated_at"] = new, time.time()
        sets = ", ".join(f"{k}=?" for k in fields)
        q = f"UPDATE requests SET {sets} WHERE id=? AND status IN ({','.join('?' * len(expect))})"
        cur = conn.execute(q, (*fields.values(), rid, *expect))
        if cur.rowcount != 1:
            raise WorkflowError(f"Request {rid} is {prev['status'] if prev else 'missing'}, "
                                f"expected {'/'.join(expect)}")
        DB.append_audit(conn, rid, actor, action, prev["status"], new, details)

    # ------------------------------------------------------------- user actions
    def submit(self, requester, recipient, instructions):
        recipient, requester = recipient.strip(), requester.strip()
        if not EMAIL_RE.match(recipient):
            raise WorkflowError(f"Invalid recipient address: {recipient!r}")
        if not instructions.strip():
            raise WorkflowError("Instructions are required")
        if not requester:
            raise WorkflowError("Requester is required")
        now = time.time()
        with self.db.tx() as c:
            cur = c.execute(
                "INSERT INTO requests(created_at,updated_at,requester,recipient,instructions,status,"
                "next_attempt_at,idempotency_key) VALUES (?,?,?,?,?,?,?,?)",
                (now, now, requester, recipient, instructions.strip(), SUBMITTED, now, uuid.uuid4().hex),
            )
            rid = cur.lastrowid
            DB.append_audit(c, rid, requester, "request_submitted", None, SUBMITTED,
                            {"recipient": recipient, "instructions": instructions.strip()})
        return rid

    def approve(self, rid, reviewer, note="", subject=None, body=None):
        if not reviewer.strip():
            raise WorkflowError("Reviewer name is required")
        r = self.get(rid)
        if not r:
            raise WorkflowError(f"Request {rid} not found")
        if r["risk"] == "high" and not note.strip():
            raise WorkflowError("High-risk drafts require an approval note explaining why it's OK to send")
        fields, details = {}, {"note": note, "risk": r["risk"]}
        if subject is not None and subject != r["subject"]:
            fields["subject"] = subject
            details["edited_subject"] = {"from": r["subject"], "to": subject}
        if body is not None and body.replace("\r\n", "\n") != r["body"]:
            fields["body"] = body.replace("\r\n", "\n")
            details["edited_body"] = True
            details["body_before"], details["body_after"] = r["body"], fields["body"]
        if fields:  # human edits get the deterministic rules re-applied
            issues, risk = policy_checks(r["recipient"], fields.get("subject", r["subject"]),
                                         fields.get("body", r["body"]))
            if risk == "high":
                raise WorkflowError("Edited draft fails policy checks: " + "; ".join(issues))
        with self.db.tx() as c:
            self._transition(c, rid, PENDING, APPROVED, reviewer, "approved", details,
                             reviewer=reviewer, decided_at=time.time(),
                             next_attempt_at=time.time(), send_attempts=0, last_error=None, **fields)

    def reject(self, rid, reviewer, reason):
        if not reviewer.strip() or not reason.strip():
            raise WorkflowError("Reviewer and a rejection reason are required")
        with self.db.tx() as c:
            self._transition(c, rid, PENDING, REJECTED, reviewer, "rejected", {"reason": reason},
                             reviewer=reviewer, decided_at=time.time(), next_attempt_at=None)

    def request_revision(self, rid, reviewer, feedback):
        if not reviewer.strip() or not feedback.strip():
            raise WorkflowError("Reviewer and feedback are required")
        r = self.get(rid)
        if r and r["revision"] >= self.cfg.max_revisions:
            raise WorkflowError(f"Revision limit ({self.cfg.max_revisions}) reached - approve or reject")
        with self.db.tx() as c:
            self._transition(c, rid, PENDING, SUBMITTED, reviewer, "revision_requested",
                             {"feedback": feedback, "revision": r["revision"] + 1},
                             feedback=feedback, revision=r["revision"] + 1, draft_attempts=0,
                             next_attempt_at=time.time(), last_error=None)

    def manual_retry(self, rid, actor):
        """Re-queue a dead-lettered request at the phase where it failed."""
        r = self.get(rid)
        if not r or r["status"] != FAILED:
            raise WorkflowError("Only FAILED requests can be retried")
        to = APPROVED if r["decided_at"] else SUBMITTED  # approved ones go straight back to sending
        with self.db.tx() as c:
            self._transition(c, rid, FAILED, to, actor, "manual_retry",
                             {"previous_error": r["last_error"]},
                             draft_attempts=0, send_attempts=0, next_attempt_at=time.time(), last_error=None)

    # --------------------------------------------------------------- automation
    def _claim(self, from_states, to_state, action):
        """Atomically claim one due job so concurrent workers never double-process."""
        now = time.time()
        with self.db.tx() as c:
            row = c.execute(
                f"SELECT id, status FROM requests WHERE status IN ({','.join('?' * len(from_states))}) "
                "AND next_attempt_at <= ? ORDER BY next_attempt_at LIMIT 1", (*from_states, now)).fetchone()
            if not row:
                return None
            self._transition(c, row["id"], row["status"], to_state, "system", action)
            return row["id"]

    def _fail_or_retry(self, rid, phase, err, attempts, max_attempts, retry_state, permanent):
        msg = f"{type(err).__name__}: {err}"
        with self.db.tx() as c:
            current = DRAFTING if phase == "draft" else SENDING
            if permanent or attempts >= max_attempts:
                self._transition(c, rid, current, FAILED, "system", f"{phase}_failed",
                                 {"error": msg, "attempts": attempts, "permanent": permanent},
                                 last_error=msg, next_attempt_at=None)
            else:
                delay = backoff(attempts, self.cfg)
                self._transition(c, rid, current, retry_state, "system", f"{phase}_retry_scheduled",
                                 {"error": msg, "attempt": attempts, "retry_in_s": round(delay, 2)},
                                 last_error=msg, next_attempt_at=time.time() + delay)

    def run_draft_job(self):
        rid = self._claim((SUBMITTED, DRAFT_RETRY), DRAFTING, "drafting_started")
        if rid is None:
            return None
        r = self.get(rid)
        attempts = r["draft_attempts"] + 1
        with self.db.tx() as c:
            c.execute("UPDATE requests SET draft_attempts=? WHERE id=?", (attempts, rid))
        try:
            draft = self.llm.draft(r)
            subject, body = str(draft["subject"]).strip(), str(draft["body"]).strip()
        except (TransientError, PermanentError) as e:
            self._fail_or_retry(rid, "draft", e, attempts, self.cfg.max_draft_attempts, DRAFT_RETRY,
                                permanent=isinstance(e, PermanentError))
            return rid
        except Exception as e:  # unexpected bug: retry, but it'll dead-letter if persistent
            self._fail_or_retry(rid, "draft", e, attempts, self.cfg.max_draft_attempts, DRAFT_RETRY,
                                permanent=False)
            return rid

        # Evaluation: model review + deterministic policy. If the model reviewer is down,
        # degrade gracefully - the human still sees the draft, flagged as unevaluated.
        try:
            ev = self.llm.evaluate(r, {"subject": subject, "body": body})
            ev["source"] = self.llm.name
        except Exception as e:  # noqa: BLE001
            ev = {"score": None, "risk": "unknown", "summary": "Automated evaluation unavailable",
                  "issues": [f"Evaluator error: {e}"], "source": "error"}
        rule_issues, rule_risk = policy_checks(r["recipient"], subject, body)
        ev["policy_issues"] = rule_issues
        risk = max(ev.get("risk", "unknown"), rule_risk, key=lambda x: RISK_ORDER.index(x)
                   if x in RISK_ORDER else RISK_ORDER.index("unknown"))
        with self.db.tx() as c:
            self._transition(c, rid, DRAFTING, PENDING, "system", "draft_ready_for_review",
                             {"llm": self.llm.name, "attempt": attempts, "risk": risk,
                              "score": ev.get("score"), "subject": subject},
                             subject=subject, body=body, evaluation=json.dumps(ev), risk=risk,
                             last_error=None, next_attempt_at=None)
        return rid

    def run_send_job(self):
        rid = self._claim((APPROVED, SEND_RETRY), SENDING, "sending_started")
        if rid is None:
            return None
        r = self.get(rid)
        attempts = r["send_attempts"] + 1
        with self.db.tx() as c:
            c.execute("UPDATE requests SET send_attempts=? WHERE id=?", (attempts, rid))
        try:
            msg_id = self.sender.send(sender=r["requester"], recipient=r["recipient"],
                                      subject=r["subject"], body=r["body"],
                                      idempotency_key=r["idempotency_key"])
        except (TransientError, PermanentError) as e:
            self._fail_or_retry(rid, "send", e, attempts, self.cfg.max_send_attempts, SEND_RETRY,
                                permanent=isinstance(e, PermanentError))
            return rid
        except Exception as e:  # noqa: BLE001
            self._fail_or_retry(rid, "send", e, attempts, self.cfg.max_send_attempts, SEND_RETRY,
                                permanent=False)
            return rid
        with self.db.tx() as c:
            self._transition(c, rid, SENDING, SENT, "system", "email_sent",
                             {"provider": self.sender.name, "message_id": msg_id, "attempt": attempts},
                             sent_at=time.time(), provider_msg_id=msg_id, last_error=None,
                             next_attempt_at=None)
        return rid

    def recover_stale(self):
        """Crash recovery: jobs stuck mid-flight past their lease go back to retry.
        Re-sending is safe because delivery is idempotent on idempotency_key."""
        cutoff = time.time() - self.cfg.lease_seconds
        n = 0
        for st, back in ((DRAFTING, DRAFT_RETRY), (SENDING, SEND_RETRY)):
            for row in self.db.query("SELECT id FROM requests WHERE status=? AND updated_at<?", (st, cutoff)):
                try:
                    with self.db.tx() as c:
                        self._transition(c, row["id"], st, back, "system", "stale_job_recovered",
                                         {"lease_s": self.cfg.lease_seconds}, next_attempt_at=time.time())
                    n += 1
                except WorkflowError:
                    pass
        return n

    def tick(self):
        """Process everything that's due right now. Returns number of jobs run."""
        self.recover_stale()
        n = 0
        while self.run_draft_job() is not None:
            n += 1
        while self.run_send_job() is not None:
            n += 1
        return n


class Worker(threading.Thread):
    def __init__(self, wf, interval=1.0):
        super().__init__(daemon=True, name="hitl-worker")
        self.wf, self.interval, self._stop = wf, interval, threading.Event()

    def run(self):
        while not self._stop.is_set():
            try:
                self.wf.tick()
            except Exception as e:  # keep the worker alive no matter what
                print(f"[worker] tick error: {e!r}")
            self._stop.wait(self.interval)

    def stop(self):
        self._stop.set()
