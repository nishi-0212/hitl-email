"""Headless walkthrough of the full lifecycle (no browser needed)."""
import os, tempfile, time
os.environ.setdefault("HITL_BACKOFF_BASE", "0.2")
from hitl.app import create_app

d = tempfile.mkdtemp()
app = create_app(os.path.join(d, "demo.db"), os.path.join(d, "outbox"), start_worker=True)
c = app.test_client()
wait = lambda rid, *st: next(r for _ in range(600) if (r := c.get(f"/api/requests/{rid}").get_json())["status"] in st or time.sleep(0.1))
print(f"LLM={app.wf.llm.name}  delivery={app.wf.sender.name}\n")

def new(rcpt, instr):
    rid = c.post("/api/requests", json={"requester": "Alex <alex@acme.example>", "recipient": rcpt, "instructions": instr}).get_json()["id"]
    r = wait(rid, "PENDING_APPROVAL", "FAILED"); print(f"#{rid} {rcpt:28} -> {r['status']:17} risk={r['risk']}  attempts={r['draft_attempts']}"); return rid

a = new("jordan@client.example", "Thank Jordan for the call and confirm the proposal arrives Friday.")
b = new("sam+flaky@client.example", "Share the meeting notes from Tuesday.")
x = new("ceo@competitor.example", "Ask about a partnership.")
z = new("lee+bounce@client.example", "Send the onboarding checklist.")

print("\nReviewer actions:")
print(" approve #%d:" % a, c.post(f"/api/requests/{a}/approve", json={"reviewer": "Priya"}).get_json()["status"])
print(" approve #%d twice:" % a, c.post(f"/api/requests/{a}/approve", json={"reviewer": "Priya"}).get_json())
print(" approve high-risk #%d w/o note:" % x, c.post(f"/api/requests/{x}/approve", json={"reviewer": "Priya"}).get_json())
print(" reject #%d:" % x, c.post(f"/api/requests/{x}/reject", json={"reviewer": "Priya", "reason": "Not cleared by legal"}).get_json()["status"])
c.post(f"/api/requests/{b}/approve", json={"reviewer": "Priya"}); c.post(f"/api/requests/{z}/approve", json={"reviewer": "Priya"})

print("\nAfter delivery:")
for rid in (a, b, z):
    r = wait(rid, "SENT", "FAILED"); print(f" #{rid} {r['status']:6} send_attempts={r['send_attempts']} err={r['last_error']}")
au = c.get("/api/audit").get_json()
print(f"\nAudit log: {au['count']} entries, hash chain intact={au['chain_ok']}")
for e in c.get(f"/api/requests/{b}").get_json()["audit"]:
    print(f"  {e['actor']:9} {e['action']:24} {e['from_state'] or '-':>16} -> {e['to_state']}")
