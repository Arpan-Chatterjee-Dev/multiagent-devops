import sqlite3
from concurrent.futures import ThreadPoolExecutor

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
            "pr_review_status": "approve",
        }
    )
    event_store.store_pull_request_status(
        {
            "delivery_id": "workflow-delivery",
            "event_type": "workflow_run",
            "pr_number": 42,
            "ci_status": "failure",
            "head_sha": "abc123",
            "repository": "example/demo-repo",
        }
    )

    assert get_pull_request_status(event_database)[:6] == (
        "workflow-delivery",
        42,
        "approve",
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
            "pr_number": 42,
            "ci_status": "success",
            "head_sha": "abc123",
            "repository": "example/demo-repo",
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
                   ) VALUES ('old-delivery', 42, 'approve', 'success', 'old-sha', 'example/demo-repo'),
                            ('unlinked', NULL, 'Pending', 'failure', 'another-sha', 'example/demo-repo')"""
        )

    with event_store._connect() as connection:
        review, ci, add_dtm, mod_dtm = connection.execute(
            "SELECT pr_review_status, ci_status, add_dtm, mod_dtm FROM pull_request_status WHERE head_sha = 'old-sha'"
        ).fetchone()
        assert connection.execute("SELECT count(*) FROM pull_request_status").fetchone()[0] == 1
        assert connection.execute("SELECT count(*) FROM pull_request_status_legacy").fetchone()[0] == 2

    assert (review, ci) == ("approve", "success")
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


def test_composite_key_keeps_repositories_prs_and_shas_independent(event_database):
    base = dict(event_type="workflow_run", repository="example/demo-repo", pr_number=1,
                head_sha="abc123", ci_status="success")
    event_store.store_pull_request_status(base)
    event_store.store_pull_request_status(base | {"repository": "other/repo", "ci_status": "failure"})
    event_store.store_pull_request_status(base | {"pr_number": 2, "ci_status": "failure"})
    event_store.store_pull_request_status(base | {"head_sha": "def456", "ci_status": "failure"})
    event_store.store_pull_request_status(base | {"repository": "EXAMPLE/demo-repo", "head_sha": "ABC123",
        "event_type": "pull_request", "ci_status": "failure", "pr_review_status": "approve"})
    with sqlite3.connect(event_database) as db:
        assert db.execute("SELECT count(*) FROM pull_request_status").fetchone() == (4,)
        assert db.execute("SELECT ci_status, pr_review_status FROM pull_request_status WHERE "
                          "repository = 'example/demo-repo' AND pr_number = 1 AND head_sha = 'abc123'").fetchone() == (
                              "success", "approve")
    with pytest.raises(ValueError, match="positive PR number"):
        event_store.store_pull_request_status(base | {"pr_number": None})


def test_failed_can_retry_but_completed_and_ignored_cannot(event_database):
    event_store.store_events(make_event())
    event_store.store_events(make_event(event_id="ignored", processing_status="IGNORED"))
    claim = event_store.claim_next_event(60)
    assert claim["event_id"] == "delivery-123"
    assert event_store.claim_next_event(60) is None
    assert event_store.finish_event(claim["event_id"], claim["claim_token"], "FAILED")
    assert event_store.claim_next_event(60) is None
    assert not event_store.retry_event(claim["event_id"], payload="different")
    assert event_store.retry_event(claim["event_id"])
    retry = event_store.claim_next_event(60)
    assert retry["event_payload"] == claim["event_payload"]
    assert retry["claim_token"] != claim["claim_token"]
    assert not event_store.finish_event(claim["event_id"], claim["claim_token"], "COMPLETED")
    assert event_store.finish_event(retry["event_id"], retry["claim_token"], "COMPLETED")
    assert not event_store.retry_event(retry["event_id"])
    assert not event_store.retry_event("ignored")
    assert event_store.claim_next_event(60) is None


def test_expired_claim_is_recovered_and_old_worker_cannot_finalize(event_database):
    event_store.store_events(make_event())
    original = event_store.claim_next_event(60)
    with sqlite3.connect(event_database) as db:
        db.execute("UPDATE events SET claim_until = '2000-01-01T00:00:00+00:00'")
    recovered = event_store.claim_next_event(60)
    assert original["event_id"] == recovered["event_id"]
    assert not event_store.finish_event(original["event_id"], original["claim_token"], "COMPLETED")
    assert event_store.finish_event(recovered["event_id"], recovered["claim_token"], "COMPLETED")


def test_invalid_correlation_rolls_back_completion(event_database):
    event_store.store_events(make_event())
    claim = event_store.claim_next_event(60)
    with pytest.raises(ValueError):
        event_store.finish_event(claim["event_id"], claim["claim_token"], "COMPLETED", pr_status={})
    assert event_store.finish_event(claim["event_id"], claim["claim_token"], "FAILED")


def test_concurrent_workers_only_claim_a_delivery_once(event_database):
    event_store.store_events(make_event())
    with ThreadPoolExecutor(max_workers=4) as workers:
        claims = list(workers.map(event_store.claim_next_event, [60] * 4))
    assert sum(claim is not None for claim in claims) == 1