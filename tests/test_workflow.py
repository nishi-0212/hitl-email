import os, sqlite3, time
import pytest
from hitl.db import DB
from hitl.llm import MockLLM, TransientError
from hitl.sender import OutboxSender
from hitl.workflow import Workflow, WorkflowError, Config
from hitl.app import create_app


class FastCfg(Config):
    backoff_base = 0.0  # retries due immediately in tests
    max_draft_attempts = 4
    max_send_attempts = 3


@pytest.fixture
def wf(tmp_path):
    return Workflow(DB(str(tmp_path / "t.db")), MockLLM(), OutboxSender(str(tmp_path / "out")), FastCfg)


def run_until_idle(wf, n=20):
    for _ in range(n):
        if wf.tick() == 0:
            return


def actions(wf, rid):
    return [a["action"] for a in wf.db.query("SELECT action FROM audit_log WHERE request_id=? ORDER BY seq", (rid,))]


def test_happy_path(wf, tmp_path):
    rid = wf.submit("Alex <alex@acme.example>", "jordan@client.example", "Thank Jordan for the call.")
    run_until_idle(wf)
    r = wf.get(rid)
    assert r["status"] == "PENDING_APPROVAL" and r["subject"] and r["evaluation"]["risk"] == "low"
    # nothing sent before approval
    assert not [f for f in os.listdir(tmp_path / "out") if f.endswith(".eml")]
    wf.approve(rid, "Sam", "looks good")
    run_until_idle(wf)
    r = wf.get(rid)
    assert r["status"] == "SENT" and r["provider_msg_id"]
    assert len([f for f in os.listdir(tmp_path / "out") if f.endswith(".eml")]) == 1
    assert actions(wf, rid) == ["request_submitted", "drafting_started", "draft_ready_for_review",
                                "approved", "sending_started", "email_sent"]
    assert wf.db.verify_audit_chain()[0]


def test_reject_is_terminal(wf):
    rid = wf.submit("a@x.com", "b@y.com", "hello"); run_until_idle(wf)
    with pytest.raises(WorkflowError):
        wf.reject(rid, "Sam", "")          # reason required
    wf.reject(rid, "Sam", "wrong tone")
    with pytest.raises(WorkflowError):
        wf.approve(rid, "Sam")              # can't approve after reject
    run_until_idle(wf)
    assert wf.get(rid)["status"] == "REJECTED" and wf.get(rid)["send_attempts"] == 0


def test_double_approve_blocked(wf):
    rid = wf.submit("a@x.com", "b@y.com", "hello"); run_until_idle(wf)
    wf.approve(rid, "Sam")
    with pytest.raises(WorkflowError, match="expected PENDING_APPROVAL"):
        wf.approve(rid, "Pat")


def test_revision_loop(wf):
    rid = wf.submit("a@x.com", "b@y.com", "hello"); run_until_idle(wf)
    wf.request_revision(rid, "Sam", "Mention the Friday deadline")
    run_until_idle(wf)
    r = wf.get(rid)
    assert r["status"] == "PENDING_APPROVAL" and r["revision"] == 1 and "Friday" in r["body"]


def test_human_edit_is_audited(wf):
    rid = wf.submit("a@x.com", "b@y.com", "hello"); run_until_idle(wf)
    wf.approve(rid, "Sam", "", subject="New subject", body="Edited body")
    a = wf.db.one("SELECT details FROM audit_log WHERE request_id=? AND action='approved'", (rid,))
    assert "edited_body" in a["details"] and "New subject" in a["details"]
    run_until_idle(wf)
    assert wf.get(rid)["subject"] == "New subject" and wf.get(rid)["status"] == "SENT"


def test_high_risk_requires_note(wf):
    rid = wf.submit("a@x.com", "ceo@competitor.example", "hello"); run_until_idle(wf)
    r = wf.get(rid)
    assert r["risk"] == "high" and r["evaluation"]["policy_issues"]
    with pytest.raises(WorkflowError, match="approval note"):
        wf.approve(rid, "Sam")
    wf.approve(rid, "Sam", "Partnership announced, legal cleared")


def test_transient_draft_failure_retries(wf):
    rid = wf.submit("a@x.com", "b@y.com", "hello #llm-flaky"); run_until_idle(wf)
    r = wf.get(rid)
    assert r["status"] == "PENDING_APPROVAL" and r["draft_attempts"] == 3
    assert actions(wf, rid).count("draft_retry_scheduled") == 2


def test_permanent_draft_failure_dead_letters_and_manual_retry(wf):
    rid = wf.submit("a@x.com", "b@y.com", "hello #llm-broken"); run_until_idle(wf)
    r = wf.get(rid)
    assert r["status"] == "FAILED" and r["draft_attempts"] == 1 and "permanent" in r["last_error"]
    wf.manual_retry(rid, "ops")
    assert wf.get(rid)["status"] == "SUBMITTED"


def test_send_retry_then_success(wf):
    rid = wf.submit("a@x.com", "b+flaky@y.com", "hello"); run_until_idle(wf)
    wf.approve(rid, "Sam"); run_until_idle(wf)
    r = wf.get(rid)
    assert r["status"] == "SENT" and r["send_attempts"] == 3


def test_send_retries_exhausted(wf, tmp_path):
    wf.cfg = type("C", (FastCfg,), {"max_send_attempts": 2})
    rid = wf.submit("a@x.com", "b+flaky@y.com", "hello"); run_until_idle(wf)
    wf.approve(rid, "Sam"); run_until_idle(wf)
    r = wf.get(rid)
    assert r["status"] == "FAILED" and r["send_attempts"] == 2
    wf.manual_retry(rid, "ops")              # resumes at send phase, no re-approval needed
    assert wf.get(rid)["status"] == "APPROVED"
    run_until_idle(wf)
    assert wf.get(rid)["status"] == "SENT"


def test_bounce_is_permanent(wf):
    rid = wf.submit("a@x.com", "b+bounce@y.com", "hello"); run_until_idle(wf)
    wf.approve(rid, "Sam"); run_until_idle(wf)
    r = wf.get(rid)
    assert r["status"] == "FAILED" and r["send_attempts"] == 1 and "550" in r["last_error"]


def test_evaluator_outage_degrades_to_human(wf):
    def boom(*a): raise TransientError("evaluator down")
    wf.llm.evaluate = boom
    rid = wf.submit("a@x.com", "b@y.com", "hello"); run_until_idle(wf)
    r = wf.get(rid)
    assert r["status"] == "PENDING_APPROVAL" and r["risk"] == "unknown"


def test_crash_recovery_is_idempotent(wf, tmp_path):
    rid = wf.submit("a@x.com", "b@y.com", "hello"); run_until_idle(wf)
    wf.approve(rid, "Sam")
    # simulate: provider accepted the mail, then the process died before recording SENT
    r = wf.get(rid)
    wf.sender.send(sender=r["requester"], recipient=r["recipient"], subject=r["subject"],
                   body=r["body"], idempotency_key=r["idempotency_key"])
    with wf.db.tx() as c:
        c.execute("UPDATE requests SET status='SENDING', updated_at=? WHERE id=?", (time.time() - 9999, rid))
    run_until_idle(wf)
    assert wf.get(rid)["status"] == "SENT"
    assert len([f for f in os.listdir(tmp_path / "out") if f.endswith(".eml")]) == 1  # no duplicate


def test_audit_is_append_only_and_tamper_evident(wf):
    rid = wf.submit("a@x.com", "b@y.com", "hello"); run_until_idle(wf)
    with pytest.raises(sqlite3.DatabaseError):
        wf.db._conn.execute("UPDATE audit_log SET actor='mallory'")
    with pytest.raises(sqlite3.DatabaseError):
        wf.db._conn.execute("DELETE FROM audit_log")
    # bypass the trigger to simulate tampering at the file level
    wf.db._conn.execute("DROP TRIGGER audit_no_update")
    wf.db._conn.execute("UPDATE audit_log SET actor='mallory' WHERE seq=2")
    ok, bad, _ = wf.db.verify_audit_chain()
    assert not ok and bad == 2


def test_validation(wf):
    with pytest.raises(WorkflowError): wf.submit("a@x.com", "not-an-email", "hi")
    with pytest.raises(WorkflowError): wf.submit("a@x.com", "b@y.com", "  ")


def test_http_api_end_to_end(tmp_path):
    app = create_app(str(tmp_path / "a.db"), str(tmp_path / "o"), start_worker=False, llm=MockLLM())
    app.wf.cfg = FastCfg
    c = app.test_client()
    rid = c.post("/api/requests", json={"requester": "a@x.com", "recipient": "b@y.com",
                                        "instructions": "Say hi"}).get_json()["id"]
    run_until_idle(app.wf)
    assert c.get("/api/requests?status=PENDING_APPROVAL").get_json()[0]["id"] == rid
    assert c.post(f"/api/requests/{rid}/approve", json={"reviewer": "Sam"}).status_code == 200
    assert c.post(f"/api/requests/{rid}/approve", json={"reviewer": "Sam"}).status_code == 409
    run_until_idle(app.wf)
    assert c.get(f"/api/requests/{rid}").get_json()["status"] == "SENT"
    assert c.get("/api/audit").get_json()["chain_ok"]
    for path in ["/", "/queue", "/requests", f"/requests/{rid}", "/failures", "/audit"]:
        assert c.get(path).status_code == 200, path


def test_basic_auth(tmp_path, monkeypatch):
    monkeypatch.setenv("HITL_PASSWORD", "s3cret")
    app = create_app(str(tmp_path / "a.db"), str(tmp_path / "o"), start_worker=False, llm=MockLLM())
    c = app.test_client()
    assert c.get("/queue").status_code == 401
    assert c.post("/api/requests", json={}).status_code == 401
    assert c.get("/queue", auth=("admin", "wrong")).status_code == 401
    assert c.get("/queue", auth=("admin", "s3cret")).status_code == 200
    assert c.get("/healthz").status_code == 200


def test_offline_drafter_writes_a_real_email():
    from hitl.llm import compose_offline_email
    d = compose_offline_email("Nishi V <nishi@x.com>", "nv.nishi0212@gmail.com",
                              "Catch up on the pending assignment and how much longer is required to finish it.")
    assert d["subject"] == "Following up: the pending assignment"
    assert d["body"].startswith("Hi Nishi,")
    assert "Could you let me know how much longer is required to finish it?" in d["body"]
    assert d["body"].endswith("Best regards,\nNishi V")
