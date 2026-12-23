import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from shipyard.events import queue as event_store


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


def test_unlinked_sha_is_only_allowed_on_completed_deliveries(event_database):
    event_store.store_events(make_event())
    claim = event_store.claim_next_event(60)
    with pytest.raises(ValueError):
        event_store.finish_event(claim["event_id"], claim["claim_token"], "FAILED", unlinked_head_sha="abc")
    assert event_store.finish_event(claim["event_id"], claim["claim_token"], "FAILED")


def test_concurrent_workers_only_claim_a_delivery_once(event_database):
    event_store.store_events(make_event())
    with ThreadPoolExecutor(max_workers=4) as workers:
        claims = list(workers.map(event_store.claim_next_event, [60] * 4))
    assert sum(claim is not None for claim in claims) == 1