"""SQLite persistence for authenticated GitHub webhook deliveries."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4


DEFAULT_DB_PATH = Path(__file__).resolve().parents[1] / "shipyard_events.db"
DB_PATH = Path(os.getenv("SHIPYARD_DB_PATH", str(DEFAULT_DB_PATH)))
VALID_EVENT_TYPES = {"pull_request", "workflow_run"}
VALID_PROCESSING_STATUSES = {
    "RECEIVED",
    "PROCESSING",
    "COMPLETED",
    "FAILED",
    "IGNORED",
}

def _connect() -> sqlite3.Connection:
    """Open the event database and ensure its tables exist."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DB_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            _ensure_schema(connection)
    except BaseException:
        connection.close()
        raise
    return connection


def _ensure_schema(connection: sqlite3.Connection) -> None:
    columns = list(connection.execute("PRAGMA table_info(pull_request_status)"))
    old_key = [row[1] for row in sorted(columns, key=lambda row: row[5]) if row[5]]
    migrate = bool(columns) and old_key != ["repository", "pr_number", "head_sha"]
    if migrate:
        connection.execute("ALTER TABLE pull_request_status RENAME TO pull_request_status_legacy")
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS events (
            event_id TEXT PRIMARY KEY,
            event_type TEXT NOT NULL CHECK (event_type IN ('pull_request', 'workflow_run')),
            event_action TEXT NOT NULL,
            repository TEXT NOT NULL,
            event_payload TEXT NOT NULL,
            received_at TEXT NOT NULL,
            processing_status TEXT NOT NULL CHECK (
                processing_status IN (
                    'RECEIVED', 'PROCESSING', 'COMPLETED', 'FAILED', 'IGNORED'
                )
            ),
            claim_token TEXT,
            claim_until TEXT,
            unlinked_head_sha TEXT
        )
        """
    )
    event_columns = {row[1] for row in connection.execute("PRAGMA table_info(events)")}
    for column in ("claim_token", "claim_until", "unlinked_head_sha"):
        if column not in event_columns:
            connection.execute(f"ALTER TABLE events ADD COLUMN {column} TEXT")
    connection.execute("CREATE INDEX IF NOT EXISTS event_queue ON events(processing_status, received_at)")
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS pull_request_status (
            delivery_id TEXT,
            pr_number INTEGER NOT NULL CHECK (pr_number > 0),
            pr_review_status TEXT NOT NULL DEFAULT 'Pending',
            ci_status TEXT,
            head_sha TEXT NOT NULL,
            repository TEXT NOT NULL COLLATE NOCASE,
            add_dtm TEXT NOT NULL,
            mod_dtm TEXT NOT NULL,
            PRIMARY KEY (repository, pr_number, head_sha)
        )
        """
    )
    if migrate:
        names = {row[1] for row in columns}
        added = "COALESCE(add_dtm, ?)" if "add_dtm" in names else "?"
        modified = "COALESCE(mod_dtm, ?)" if "mod_dtm" in names else "?"
        now = datetime.now(timezone.utc).isoformat()
        connection.execute(
            f"""INSERT OR IGNORE INTO pull_request_status
                (delivery_id, pr_number, pr_review_status, ci_status, head_sha, repository, add_dtm, mod_dtm)
                SELECT delivery_id, pr_number, pr_review_status, ci_status,
                       lower(head_sha), repository, {added}, {modified}
                FROM pull_request_status_legacy
                WHERE length(trim(repository)) > 0 AND pr_number > 0 AND length(trim(head_sha)) > 0
                ORDER BY 8 DESC""", (now, now),
        )


def store_events(event: dict[str, Any]) -> bool:
    """Persist one verified webhook record.

    ``event`` must contain the seven event table fields. ``event_payload`` is
    the original raw request body as text, not a re-serialized parsed object.
    Returns ``True`` when inserted and ``False`` when this delivery ID already
    exists, making webhook retries idempotent.
    """
    required_fields = (
        "event_id",
        "event_type",
        "event_action",
        "repository",
        "event_payload",
        "received_at",
        "processing_status",
    )
    missing = [field for field in required_fields if event.get(field) is None]
    if missing:
        raise ValueError(f"Missing required event fields: {', '.join(missing)}")
    if event["event_type"] not in VALID_EVENT_TYPES:
        raise ValueError(f"Unsupported event_type: {event['event_type']}")
    if event["processing_status"] not in VALID_PROCESSING_STATUSES:
        raise ValueError(f"Unsupported processing_status: {event['processing_status']}")

    with closing(_connect()) as connection:
        with connection:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO events (
                    event_id, event_type, event_action, repository,
                    event_payload, received_at, processing_status
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                tuple(event[field] for field in required_fields),
            )
            return cursor.rowcount == 1


def retry_event(event_id: str, *, event_type: str | None = None, payload: str | None = None) -> bool:
    """Re-queue a failed delivery without replacing its authenticated payload."""
    with closing(_connect()) as connection, connection:
        return connection.execute(
            """UPDATE events SET processing_status = 'RECEIVED', claim_token = NULL, claim_until = NULL
                WHERE event_id = ? AND processing_status = 'FAILED'
                AND event_type = COALESCE(?, event_type) AND event_payload = COALESCE(?, event_payload)""",
            (event_id, event_type, payload),
        ).rowcount == 1


def claim_next_event(lease_seconds: float) -> dict[str, Any] | None:
    """Claim one delivery atomically, including expired claims left by a crash."""
    if lease_seconds <= 0:
        raise ValueError("Event lease must be positive")
    with closing(_connect()) as connection, connection:
        now = datetime.now(timezone.utc)
        row = connection.execute(
            """UPDATE events SET processing_status = 'PROCESSING', claim_token = ?, claim_until = ?
                WHERE event_id = (
                    SELECT event_id FROM events WHERE processing_status = 'RECEIVED'
                       OR (processing_status = 'PROCESSING' AND (claim_until IS NULL OR claim_until <= ?))
                    ORDER BY received_at, event_id LIMIT 1
                ) RETURNING event_id, event_type, event_payload, claim_token""",
            (uuid4().hex, (now + timedelta(seconds=lease_seconds)).isoformat(), now.isoformat()),
        ).fetchone()
        return dict(row) if row is not None else None


def finish_event(event_id: str, claim_token: str, processing_status: str, *,
                 pr_status: dict[str, Any] | None = None, unlinked_head_sha: str | None = None) -> bool:
    """Finalize only the active claim; persist its correlated status in the same transaction."""
    if processing_status not in {"COMPLETED", "FAILED", "IGNORED"}:
        raise ValueError("Invalid final processing status")
    if (pr_status is not None or unlinked_head_sha is not None) and processing_status != "COMPLETED":
        raise ValueError("Only a completed delivery may update correlation")
    with closing(_connect()) as connection, connection:
        changed = connection.execute(
            """UPDATE events SET processing_status = ?, claim_token = NULL, claim_until = NULL,
                                 unlinked_head_sha = ?
                WHERE event_id = ? AND processing_status = 'PROCESSING' AND claim_token = ? AND claim_until > ?""",
            (processing_status, unlinked_head_sha, event_id, claim_token, datetime.now(timezone.utc).isoformat()),
        ).rowcount
        if changed and pr_status is not None:
            _upsert_pr_status(connection, pr_status)
        return changed == 1


def list_unlinked_workflows(repository: str, head_sha: str) -> list[dict[str, Any]]:
    """Return recorded workflows awaiting an authoritative PR association."""
    with closing(_connect()) as connection:
        rows = connection.execute(
            """SELECT event_id, event_payload, received_at FROM events
                WHERE event_type = 'workflow_run' AND repository = ? COLLATE NOCASE AND unlinked_head_sha = ?
                ORDER BY received_at, event_id""", (repository, head_sha.lower()),
        )
        return [dict(row) for row in rows]


def store_pull_request_status(status: dict[str, Any]) -> None:
    """Update only the given repository/PR/commit, without resetting another signal."""
    with closing(_connect()) as connection, connection:
        _upsert_pr_status(connection, status)


def _upsert_pr_status(connection: sqlite3.Connection, status: dict[str, Any]) -> None:
    repository, number, sha = (status.get(field) for field in ("repository", "pr_number", "head_sha"))
    if not repository or type(number) is not int or number <= 0 or not sha:
        raise ValueError("A repository, positive PR number, and head SHA are required")
    if status.get("event_type") not in VALID_EVENT_TYPES:
        raise ValueError("Unsupported event_type")
    workflow = status["event_type"] == "workflow_run"
    ci = status.get("ci_status") if workflow else None
    review = None if workflow else status.get("pr_review_status")
    now = datetime.now(timezone.utc).isoformat()
    connection.execute(
        """INSERT INTO pull_request_status
               (delivery_id, repository, pr_number, head_sha, ci_status, pr_review_status, add_dtm, mod_dtm)
            VALUES (?, ?, ?, ?, COALESCE(?, 'Pending'), COALESCE(?, 'Pending'), ?, ?)
            ON CONFLICT(repository, pr_number, head_sha) DO UPDATE SET
                delivery_id = COALESCE(excluded.delivery_id, pull_request_status.delivery_id),
                ci_status = COALESCE(?, pull_request_status.ci_status),
                pr_review_status = COALESCE(?, pull_request_status.pr_review_status),
                mod_dtm = excluded.mod_dtm""",
        (status.get("delivery_id"), repository, number, sha.lower(), ci, review, now, now, ci, review),
    )