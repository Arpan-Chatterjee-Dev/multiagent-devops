import sqlite3

import pytest

from service import event_store


@pytest.fixture
def event_database(tmp_path, monkeypatch):
    database_path = tmp_path / "events.sqlite3"
    monkeypatch.setattr(event_store, "DB_PATH", database_path)
    return database_path


def make_event(**overrides):
    event = {
        "event_id": "delivery-123",
        "event_type": "pull_request",
        "event_action": "synchronize",
        "repository": "example/demo-repo",
        "event_payload": '{ "action": "synchronize", "n": 1 }',
        "received_at": "2026-12-17T10:00:00+00:00",
        "processing_status": "RECEIVED",
    }
    event.update(overrides)
    return event


def test_store_events_persists_all_columns(event_database):
    assert event_store.store_events(make_event()) is True

    with sqlite3.connect(event_database) as connection:
        row = connection.execute(
            """SELECT event_id, event_type, event_action, repository,
                      event_payload, received_at, processing_status
               FROM events"""
        ).fetchone()

    assert row == (
        "delivery-123",
        "pull_request",
        "synchronize",
        "example/demo-repo",
        '{ "action": "synchronize", "n": 1 }',
        "2026-12-17T10:00:00+00:00",
        "RECEIVED",
    )


def test_store_events_ignores_duplicate_delivery_id(event_database):
    assert event_store.store_events(make_event()) is True
    assert event_store.store_events(make_event(event_payload='{"different":true}')) is False

    with sqlite3.connect(event_database) as connection:
        count = connection.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    assert count == 1


def get_pull_request_status(database_path):
    with sqlite3.connect(database_path) as connection:
        return connection.execute(
            """SELECT delivery_id, pr_number, pr_review_status, ci_status,
                      head_sha, repository, add_dtm, mod_dtm
               FROM pull_request_status"""
        ).fetchone()


def test_pull_request_event_first_creates_pending_statuses(event_database):
    event_store.store_pull_request_status(
        {
            "delivery_id": "pr-delivery",
            "event_type": "pull_request",
            "pr_number": 42,
            "head_sha": "abc123",
            "repository": "example/demo-repo",
        }
    )

    row = get_pull_request_status(event_database)
    assert row[:6] == (
        "pr-delivery",
        42,
        "Pending",
        "Pending",
        "abc123",
        "example/demo-repo",
    )
    assert row[6]
    assert row[7]


def test_workflow_event_first_uses_conclusion_and_pending_review(event_database):
    event_store.store_pull_request_status(
        {
            "delivery_id": "workflow-delivery",
            "event_type": "workflow_run",
            "pr_number": 42,
            "ci_status": "success",
            "head_sha": "abc123",
            "repository": "example/demo-repo",
        }
    )

    assert get_pull_request_status(event_database)[:6] == (
        "workflow-delivery",
        42,
        "Pending",
        "success",
        "abc123",
        "example/demo-repo",
    )


def test_workflow_event_updates_ci_without_changing_review_status(event_database):
    event_store.store_pull_request_status(
        {
            "delivery_id": "pr-delivery",
            "event_type": "pull_request",
            "pr_number": 42,
            "head_sha": "abc123",
            "repository": "example/demo-repo",
        }
    )
    event_store.store_pull_request_status(
        {
            "delivery_id": "workflow-delivery",
            "event_type": "workflow_run",
            "pr_number": None,
            "ci_status": "failure",
            "head_sha": "abc123",
            "repository": None,
        }
    )

    assert get_pull_request_status(event_database)[:6] == (
        "workflow-delivery",
        42,
        "Pending",
        "failure",
        "abc123",
        "example/demo-repo",
    )


def test_pull_request_event_does_not_reset_existing_ci_status(event_database):
    event_store.store_pull_request_status(
        {
            "delivery_id": "workflow-delivery",
            "event_type": "workflow_run",
            "pr_number": 42,
            "ci_status": "success",
            "head_sha": "abc123",
            "repository": "example/demo-repo",
        }
    )
    event_store.store_pull_request_status(
        {
            "delivery_id": "pr-delivery",
            "event_type": "pull_request",
            "pr_number": 42,
            "head_sha": "abc123",
            "repository": "example/demo-repo",
        }
    )

    assert get_pull_request_status(event_database)[:6] == (
        "pr-delivery",
        42,
        "Pending",
        "success",
        "abc123",
        "example/demo-repo",
    )


def test_status_upsert_preserves_add_dtm_and_refreshes_mod_dtm(event_database):
    event_store.store_pull_request_status(
        {
            "delivery_id": "pr-delivery",
            "event_type": "pull_request",
            "pr_number": 42,
            "head_sha": "abc123",
            "repository": "example/demo-repo",
        }
    )
    original = get_pull_request_status(event_database)
    with sqlite3.connect(event_database) as connection:
        connection.execute(
            "UPDATE pull_request_status SET mod_dtm = '2000-01-01T00:00:00+00:00'"
        )
    event_store.store_pull_request_status(
        {
            "delivery_id": "workflow-delivery",
            "event_type": "workflow_run",
            "pr_number": None,
            "ci_status": "success",
            "head_sha": "abc123",
            "repository": None,
        }
    )
    updated = get_pull_request_status(event_database)

    assert updated[6] == original[6]
    assert updated[7] > "2000-01-01T00:00:00+00:00"


def test_existing_status_table_is_migrated_with_timestamps(event_database):
    with sqlite3.connect(event_database) as connection:
        connection.execute(
            """CREATE TABLE pull_request_status (
                delivery_id TEXT,
                pr_number INTEGER,
                pr_review_status TEXT NOT NULL DEFAULT 'Pending',
                ci_status TEXT,
                head_sha TEXT PRIMARY KEY,
                repository TEXT
            )"""
        )
        connection.execute(
            """INSERT INTO pull_request_status (
                delivery_id, pr_number, pr_review_status, ci_status,
                head_sha, repository
            ) VALUES ('old-delivery', 42, 'Pending', 'Pending', 'old-sha', 'example/demo-repo')"""
        )

    with event_store._connect() as connection:
        add_dtm, mod_dtm = connection.execute(
            "SELECT add_dtm, mod_dtm FROM pull_request_status WHERE head_sha = 'old-sha'"
        ).fetchone()

    assert add_dtm
    assert mod_dtm


@pytest.mark.parametrize("event_type", ["issue_comment", "push", ""])
def test_store_events_rejects_unsupported_event_type(event_database, event_type):
    with pytest.raises(ValueError, match="Unsupported event_type"):
        event_store.store_events(make_event(event_type=event_type))


def test_store_events_rejects_missing_required_fields(event_database):
    event = make_event()
    del event["event_id"]

    with pytest.raises(ValueError, match="Missing required event fields: event_id"):
        event_store.store_events(event)


def test_store_events_rejects_invalid_processing_status(event_database):
    with pytest.raises(ValueError, match="Unsupported processing_status"):
        event_store.store_events(make_event(processing_status="DONE"))