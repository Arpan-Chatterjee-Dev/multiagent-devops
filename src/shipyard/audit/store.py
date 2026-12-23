"""SQLite audit log: agent runs, policy decisions, GitHub executions, approvals and per-commit PR state.

Everything written here passes through the secret masker. The raw signed payloads live in the
events table owned by shipyard.events, which must stay private.
"""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from typing import Any

from shipyard.events import queue as event_store
from shipyard.policy import mask

SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, delivery_id TEXT, repository TEXT, pr_number INTEGER, head_sha TEXT,
    agent TEXT NOT NULL, model TEXT, tokens INTEGER, latency_ms INTEGER, status TEXT, output TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, delivery_id TEXT, repository TEXT, pr_number INTEGER, head_sha TEXT,
    action_type TEXT NOT NULL, action TEXT, decision TEXT NOT NULL, rule_id TEXT NOT NULL, reasons TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS executions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, delivery_id TEXT, repository TEXT, pr_number INTEGER, head_sha TEXT,
    action_type TEXT NOT NULL, idempotency_key TEXT, status TEXT NOT NULL, request TEXT, response TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS idempotency_keys (key TEXT PRIMARY KEY, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT, delivery_id TEXT, repository TEXT NOT NULL, pr_number INTEGER NOT NULL,
    head_sha TEXT NOT NULL, installation_id INTEGER, action TEXT NOT NULL, rule_id TEXT, reasons TEXT,
    status TEXT NOT NULL DEFAULT 'pending', requested_at TEXT NOT NULL, decided_at TEXT, decided_by TEXT, decision_reason TEXT);
CREATE TABLE IF NOT EXISTS pr_state (
    repository TEXT NOT NULL COLLATE NOCASE, pr_number INTEGER NOT NULL, head_sha TEXT NOT NULL,
    review_verdict TEXT, review TEXT, injection INTEGER NOT NULL DEFAULT 0, injection_phrases TEXT,
    ci_conclusion TEXT, ci_run_id INTEGER, ci_attempt INTEGER, triage TEXT, status TEXT NOT NULL DEFAULT 'active',
    title TEXT, updated_at TEXT NOT NULL, PRIMARY KEY (repository, pr_number, head_sha));
"""


def now() -> str:
    """Current UTC time as ISO text."""
    return datetime.now(timezone.utc).isoformat()


def _dump(value: Any) -> str:
    """Serialize to JSON with secrets masked."""
    return mask(json.dumps(value, default=str, ensure_ascii=False))


def connect() -> sqlite3.Connection:
    """Open the SQLite database and ensure the audit tables exist."""
    event_store.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(event_store.DB_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.executescript(SCHEMA)
    return connection


def _write(sql: str, params: tuple) -> int:
    """Run one write statement and return the new row id."""
    with closing(connect()) as db, db:
        return db.execute(sql, params).lastrowid


def _rows(sql: str, params: tuple = ()) -> list[dict]:
    """Run a query and return rows as dicts."""
    with closing(connect()) as db:
        return [dict(row) for row in db.execute(sql, params)]


def record_agent_run(*, delivery_id: str, repository: str, pr_number: int | None, head_sha: str | None, agent: str,
                     model: str | None, latency_ms: int, status: str, output: Any, tokens: int | None = None) -> int:
    """Audit one agent run (model, latency, status, output)."""
    return _write("INSERT INTO agent_runs (delivery_id, repository, pr_number, head_sha, agent, model, tokens, "
                  "latency_ms, status, output, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  (delivery_id, repository, pr_number, head_sha, agent, model, tokens, latency_ms, status,
                   _dump(output), now()))


def record_decision(*, delivery_id: str, repository: str, pr_number: int | None, head_sha: str | None,
                    action: dict, decision: str, rule_id: str, reasons: list[str]) -> int:
    """Audit one policy decision."""
    return _write("INSERT INTO decisions (delivery_id, repository, pr_number, head_sha, action_type, action, decision, "
                  "rule_id, reasons, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (delivery_id, repository, pr_number, head_sha, action.get("type", ""), _dump(action), decision,
                   rule_id, _dump(reasons), now()))


def record_execution(*, delivery_id: str, repository: str, pr_number: int | None, head_sha: str | None,
                     action_type: str, status: str, request: Any = None, response: Any = None,
                     idempotency_key: str | None = None) -> int:
    """Audit one executor outcome."""
    return _write("INSERT INTO executions (delivery_id, repository, pr_number, head_sha, action_type, idempotency_key, "
                  "status, request, response, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (delivery_id, repository, pr_number, head_sha, action_type, idempotency_key, status,
                   _dump(request), _dump(response), now()))


def claim_idempotency_key(key: str) -> bool:
    """True only for the first caller; a repeat means the action was already performed."""
    with closing(connect()) as db, db:
        return db.execute("INSERT OR IGNORE INTO idempotency_keys (key, created_at) VALUES (?, ?)",
                          (key, now())).rowcount == 1


def release_idempotency_key(key: str) -> None:
    """Free a key after a failed write so a retry can run."""
    _write("DELETE FROM idempotency_keys WHERE key = ?", (key,))


def rerun_count(repository: str, run_id: int) -> int:
    """Count re-runs already requested for a workflow run."""
    rows = _rows("SELECT COUNT(*) AS n FROM executions WHERE repository = ? AND action_type = 'rerun_failed_jobs' "
                 "AND status = 'sent' AND request LIKE ?", (repository, f'%"run_id": {int(run_id)}%'))
    return rows[0]["n"]


# ---- per-commit PR state ----

def _ensure_state(repository: str, pr_number: int, head_sha: str, title: str | None = None) -> None:
    """Make sure a pr_state row exists for this PR commit."""
    _write("INSERT OR IGNORE INTO pr_state (repository, pr_number, head_sha, title, updated_at) VALUES (?,?,?,?,?)",
           (repository, pr_number, head_sha, title, now()))


def save_review(repository: str, pr_number: int, head_sha: str, *, verdict: str | None, review: Any,
                injection: bool, phrases: list[str], title: str | None = None) -> None:
    """Store the review verdict and injection flag for a PR commit."""
    _ensure_state(repository, pr_number, head_sha, title)
    _write("UPDATE pr_state SET review_verdict=?, review=?, injection=?, injection_phrases=?, updated_at=? "
           "WHERE repository=? AND pr_number=? AND head_sha=?",
           (verdict, _dump(review), int(injection), _dump(phrases), now(), repository, pr_number, head_sha))


def save_ci(repository: str, pr_number: int, head_sha: str, *, conclusion: str | None, run_id: int | None,
            attempt: int | None, triage: Any = None) -> None:
    """Store the CI conclusion (and triage) for a PR commit."""
    _ensure_state(repository, pr_number, head_sha)
    _write("UPDATE pr_state SET ci_conclusion=?, ci_run_id=?, ci_attempt=?, triage=COALESCE(?, triage), updated_at=? "
           "WHERE repository=? AND pr_number=? AND head_sha=?",
           (conclusion, run_id, attempt, _dump(triage) if triage is not None else None, now(),
            repository, pr_number, head_sha))


def get_state(repository: str, pr_number: int, head_sha: str) -> dict | None:
    """Return stored state for one PR commit."""
    rows = _rows("SELECT * FROM pr_state WHERE repository=? AND pr_number=? AND head_sha=?",
                 (repository, pr_number, head_sha))
    if not rows:
        return None
    state = rows[0]
    state["injection"] = bool(state["injection"])
    return state


def mark_stale(repository: str, pr_number: int, current_sha: str) -> int:
    """A new push invalidates older reviews and any approval still pending for an older commit."""
    with closing(connect()) as db, db:
        db.execute("INSERT OR IGNORE INTO pr_state (repository, pr_number, head_sha, updated_at) VALUES (?,?,?,?)",
                   (repository, pr_number, current_sha, now()))
        stale = db.execute("UPDATE pr_state SET status='stale' WHERE repository=? AND pr_number=? AND head_sha<>? "
                           "AND status='active'", (repository, pr_number, current_sha)).rowcount
        db.execute("UPDATE approvals SET status='stale', decided_at=?, decision_reason='New commit pushed' "
                   "WHERE repository=? AND pr_number=? AND head_sha<>? AND status='pending'",
                   (now(), repository, pr_number, current_sha))
        return stale


# ---- approvals ----

def create_approval(*, delivery_id: str, repository: str, pr_number: int, head_sha: str, installation_id: int,
                    action: dict, rule_id: str, reasons: list[str]) -> int:
    """Create a pending approval request."""
    existing = _rows("SELECT id FROM approvals WHERE repository=? AND pr_number=? AND head_sha=? AND status='pending'",
                     (repository, pr_number, head_sha))
    if existing:
        return existing[0]["id"]
    return _write("INSERT INTO approvals (delivery_id, repository, pr_number, head_sha, installation_id, action, rule_id, "
                  "reasons, status, requested_at) VALUES (?,?,?,?,?,?,?,?, 'pending', ?)",
                  (delivery_id, repository, pr_number, head_sha, installation_id, _dump(action), rule_id,
                   _dump(reasons), now()))


def list_approvals(status: str | None = "pending") -> list[dict]:
    """List approvals, optionally filtered by status."""
    if status:
        return _rows("SELECT * FROM approvals WHERE status=? ORDER BY id DESC", (status,))
    return _rows("SELECT * FROM approvals ORDER BY id DESC")


def get_approval(approval_id: int) -> dict | None:
    """Return one approval by id."""
    rows = _rows("SELECT * FROM approvals WHERE id=?", (approval_id,))
    return rows[0] if rows else None


def resolve_approval(approval_id: int, status: str, by: str, reason: str = "") -> bool:
    """Only a pending approval can be resolved, so a decision cannot be replayed."""
    with closing(connect()) as db, db:
        return db.execute("UPDATE approvals SET status=?, decided_at=?, decided_by=?, decision_reason=? "
                          "WHERE id=? AND status IN ('pending','approving')",
                          (status, now(), by, mask(reason), approval_id)).rowcount == 1


def begin_approval(approval_id: int) -> bool:
    """Atomically claim a pending approval so two clicks cannot merge twice."""
    with closing(connect()) as db, db:
        return db.execute("UPDATE approvals SET status='approving' WHERE id=? AND status='pending'",
                          (approval_id,)).rowcount == 1


# ---- dashboard queries ----

def activity(limit: int = 50) -> list[dict]:
    """Recent activity across runs, decisions and executions for the dashboard."""
    event_store._connect().close()  # make sure the events table exists
    events = _rows("SELECT event_id, event_type, event_action, repository, processing_status, received_at "
                   "FROM events ORDER BY received_at DESC LIMIT ?", (limit,))
    for event in events:
        key = (event["event_id"],)
        event["decisions"] = _rows("SELECT action_type, decision, rule_id, reasons FROM decisions WHERE delivery_id=?", key)
        event["executions"] = _rows("SELECT action_type, status, created_at FROM executions WHERE delivery_id=?", key)
        event["agent_runs"] = _rows("SELECT agent, model, latency_ms, status FROM agent_runs WHERE delivery_id=?", key)
    return events


def pr_trace(repository: str, pr_number: int) -> dict:
    """Everything recorded for one PR, oldest first."""
    where, params = "repository=? COLLATE NOCASE AND pr_number=?", (repository, pr_number)
    return {
        "repository": repository, "pr_number": pr_number,
        "states": _rows(f"SELECT * FROM pr_state WHERE {where} ORDER BY updated_at", params),
        "agent_runs": _rows(f"SELECT * FROM agent_runs WHERE {where} ORDER BY id", params),
        "decisions": _rows(f"SELECT * FROM decisions WHERE {where} ORDER BY id", params),
        "executions": _rows(f"SELECT * FROM executions WHERE {where} ORDER BY id", params),
        "approvals": _rows(f"SELECT * FROM approvals WHERE {where} ORDER BY id", params),
    }
