"""SQLite persistence for authenticated GitHub webhook deliveries."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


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
            )
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS pull_request_status (
            delivery_id TEXT,
            pr_number INTEGER,
            pr_review_status TEXT NOT NULL DEFAULT 'Pending',
            ci_status TEXT,
            head_sha TEXT PRIMARY KEY,
            repository TEXT,
            add_dtm TEXT NOT NULL,
            mod_dtm TEXT NOT NULL
        )
        """
    )
    status_columns = {
        row[1]
        for row in connection.execute("PRAGMA table_info(pull_request_status)")
    }
    if "add_dtm" not in status_columns:
        connection.execute("ALTER TABLE pull_request_status ADD COLUMN add_dtm TEXT")
    if "mod_dtm" not in status_columns:
        connection.execute("ALTER TABLE pull_request_status ADD COLUMN mod_dtm TEXT")
    now = datetime.now(timezone.utc).isoformat()
    connection.execute(
        """UPDATE pull_request_status
           SET add_dtm = COALESCE(add_dtm, ?), mod_dtm = COALESCE(mod_dtm, ?)""",
        (now, now),
    )
    return connection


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


def store_pull_request_status(status: dict[str, Any]) -> None:
    """Insert or update status associated with a pull-request head SHA.

    The first event for a SHA starts with a pending review status. PR events
    also start CI as pending; completed workflow events provide the CI
    conclusion. Later events never overwrite the review status.
    """
    required_fields = ("head_sha", "event_type")
    missing = [field for field in required_fields if status.get(field) is None]
    if missing:
        raise ValueError(f"Missing required status fields: {', '.join(missing)}")
    if status["event_type"] not in VALID_EVENT_TYPES:
        raise ValueError(f"Unsupported event_type: {status['event_type']}")

    is_workflow_event = status["event_type"] == "workflow_run"
    ci_status = status.get("ci_status") if is_workflow_event else "Pending"
    now = datetime.now(timezone.utc).isoformat()

    with closing(_connect()) as connection:
        with connection:
            connection.execute(
                """
                INSERT INTO pull_request_status (
                    delivery_id, pr_number, pr_review_status, ci_status,
                    head_sha, repository, add_dtm, mod_dtm
                ) VALUES (?, ?, 'Pending', ?, ?, ?, ?, ?)
                ON CONFLICT(head_sha) DO UPDATE SET
                    delivery_id = COALESCE(excluded.delivery_id, pull_request_status.delivery_id),
                    pr_number = COALESCE(excluded.pr_number, pull_request_status.pr_number),
                    ci_status = CASE
                        WHEN ? THEN COALESCE(excluded.ci_status, pull_request_status.ci_status)
                        ELSE pull_request_status.ci_status
                    END,
                    repository = COALESCE(excluded.repository, pull_request_status.repository),
                    mod_dtm = excluded.mod_dtm
                """,
                (
                    status["delivery_id"],
                    status.get("pr_number"),
                    ci_status,
                    status["head_sha"],
                    status["repository"],
                    now,
                    now,
                    int(is_workflow_event),
                ),
            )