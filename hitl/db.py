"""SQLite persistence: requests (the workflow state machine) and a hash-chained audit log."""
import hashlib
import json
import sqlite3
import threading
import time
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL,
    requester       TEXT NOT NULL,
    recipient       TEXT NOT NULL,
    instructions    TEXT NOT NULL,
    status          TEXT NOT NULL,
    subject         TEXT,
    body            TEXT,
    evaluation      TEXT,          -- JSON
    risk            TEXT,
    revision        INTEGER NOT NULL DEFAULT 0,
    feedback        TEXT,          -- reviewer feedback for redraft
    draft_attempts  INTEGER NOT NULL DEFAULT 0,
    send_attempts   INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL,
    last_error      TEXT,
    reviewer        TEXT,
    decided_at      REAL,
    sent_at         REAL,
    provider_msg_id TEXT,
    idempotency_key TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_req_status ON requests(status, next_attempt_at);
CREATE TABLE IF NOT EXISTS audit_log (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         REAL NOT NULL,
    request_id INTEGER,
    actor      TEXT NOT NULL,
    action     TEXT NOT NULL,
    from_state TEXT,
    to_state   TEXT,
    details    TEXT,               -- JSON
    prev_hash  TEXT NOT NULL,
    hash       TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
"""

GENESIS = "0" * 64


def _hash(prev_hash, ts, request_id, actor, action, from_state, to_state, details):
    payload = json.dumps(
        [prev_hash, round(ts, 6), request_id, actor, action, from_state, to_state, details],
        sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()


class DB:
    def __init__(self, path):
        self.path = path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)

    @contextmanager
    def tx(self):
        """Serialized write transaction (BEGIN IMMEDIATE)."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def query(self, sql, args=()):
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, args).fetchall()]

    def one(self, sql, args=()):
        rows = self.query(sql, args)
        return rows[0] if rows else None

    # ---- audit -----------------------------------------------------------
    @staticmethod
    def append_audit(conn, request_id, actor, action, from_state=None, to_state=None, details=None):
        row = conn.execute("SELECT hash FROM audit_log ORDER BY seq DESC LIMIT 1").fetchone()
        prev = row["hash"] if row else GENESIS
        ts = time.time()
        det = json.dumps(details or {}, sort_keys=True, default=str)
        h = _hash(prev, ts, request_id, actor, action, from_state, to_state, det)
        conn.execute(
            "INSERT INTO audit_log(ts,request_id,actor,action,from_state,to_state,details,prev_hash,hash)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (ts, request_id, actor, action, from_state, to_state, det, prev, h),
        )

    def verify_audit_chain(self):
        """Recompute every hash. Returns (ok, first_bad_seq_or_None, count)."""
        prev = GENESIS
        rows = self.query("SELECT * FROM audit_log ORDER BY seq")
        for r in rows:
            expect = _hash(prev, r["ts"], r["request_id"], r["actor"], r["action"],
                           r["from_state"], r["to_state"], r["details"])
            if r["prev_hash"] != prev or r["hash"] != expect:
                return False, r["seq"], len(rows)
            prev = r["hash"]
        return True, None, len(rows)
