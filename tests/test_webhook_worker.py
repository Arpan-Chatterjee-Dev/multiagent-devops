import asyncio
import hmac
import json
import sqlite3
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from shipyard.events import queue as event_store
from shipyard.api import webhook as main
from shipyard.audit import store
from shipyard.graph import supervisor


SHA = "a" * 40
REPO = "example/repo"
SECRET = "test-only-webhook-secret"


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = tmp_path / "events.sqlite3"
    monkeypatch.setattr(event_store, "DB_PATH", path)
    monkeypatch.setattr(main, "WEBHOOK_SECRET", SECRET)
    monkeypatch.setattr(event_store, "RECORDED_DIR", tmp_path / "recorded")
    return path


def payload(kind, action=None, *, linked=True):
    common = {"repository": {"full_name": REPO}, "installation": {"id": 1}}
    if kind == "pull_request":
        return dict(common, action=action or "opened", pull_request={"number": 9, "head": {"sha": SHA}})
    return dict(common, action=action or "completed", workflow_run={
        "id": 12, "run_attempt": 1, "head_sha": SHA, "status": "completed", "conclusion": "success",
        "pull_requests": [{"number": 9, "head": {"sha": SHA}}] if linked else [],
    })


def deliver(client, body, kind="pull_request", delivery="one", *, signature=True):
    raw = json.dumps(body).encode()
    headers = {"X-GitHub-Delivery": delivery, "X-GitHub-Event": kind}
    headers["X-Hub-Signature-256"] = "sha256=" + hmac.digest(SECRET.encode(), raw, "sha256").hex() if signature else "invalid"
    return client.post("/webhooks/github", content=raw, headers=headers)


def status(path, delivery="one"):
    with sqlite3.connect(path) as db:
        return db.execute("SELECT processing_status FROM events WHERE event_id = ?", (delivery,)).fetchone()[0]


def mock_review(monkeypatch):
    """Replace the supervisor graph with a stub that records a review or CI result like the real one does."""
    async def run(event, **_):
        if event.workflow_event and event.workflow_event.pr_number is None:
            return {"route": "unlinked", "pr_number": None, "head_sha": None}
        if event.pr_event:
            store.save_review(REPO, 9, SHA, verdict="approve", review={}, injection=False, phrases=[])
        return {"route": "review", "pr_number": 9, "head_sha": SHA}

    review = AsyncMock(side_effect=run)
    review.run = run
    monkeypatch.setattr(supervisor, "handle_event", review)
    return review

def test_signature_and_payload_shape_before_persistence(database):
    client = TestClient(main.app)  # No lifespan: queue can be stepped deterministically.
    assert deliver(client, [], signature=False).status_code == 401
    assert deliver(client, [], signature=True).status_code == 400
    assert deliver(client, payload("workflow_run")).status_code == 400
    ambiguous = payload("pull_request") | {"workflow_run": {}}
    assert deliver(client, ambiguous).status_code == 400
    assert not database.exists()


def test_acknowledges_before_work_and_deduplicates(database, monkeypatch):
    client = TestClient(main.app)
    review = mock_review(monkeypatch)
    body = payload("pull_request")
    assert deliver(client, body).status_code == 202
    assert status(database) == "RECEIVED"
    assert deliver(client, body).json()["status"] == "duplicate"
    assert not review.called
    assert asyncio.run(main.process_next_event())
    assert status(database) == "COMPLETED"
    assert deliver(client, body).json()["status"] == "duplicate"
    assert not asyncio.run(main.process_next_event())
    review.assert_awaited_once()


def test_failed_review_redelivery_retries_original_payload(database, monkeypatch):
    client = TestClient(main.app)
    review = mock_review(monkeypatch)
    attempts = []

    async def flaky(event, **kwargs):
        if not attempts:
            attempts.append(1)
            raise RuntimeError("boom")
        return await review.run(event, **kwargs)

    review.side_effect = flaky
    body = payload("pull_request")
    deliver(client, body)
    asyncio.run(main.process_next_event())
    assert status(database) == "FAILED"
    assert deliver(client, body | {"action": "synchronize"}).json()["status"] == "duplicate"
    assert status(database) == "FAILED"
    assert deliver(client, body).json()["status"] == "retry_queued"
    asyncio.run(main.process_next_event())
    assert status(database) == "COMPLETED"
    assert review.await_count == 2


@pytest.mark.parametrize(("kind", "action"), [("pull_request", "closed"), ("workflow_run", "in_progress")])
def test_ignored_deliveries_never_run(database, monkeypatch, kind, action):
    client = TestClient(main.app)
    review = mock_review(monkeypatch)
    body = payload(kind, action)
    assert deliver(client, body, kind).json()["status"] == "ignored"
    assert deliver(client, body, kind).json()["status"] == "duplicate"
    assert status(database) == "IGNORED"
    assert not asyncio.run(main.process_next_event())
    review.assert_not_called()


@pytest.mark.parametrize("order", [("pull_request", "workflow_run"), ("workflow_run", "pull_request")])
def test_review_and_ci_correlate_in_either_order(database, monkeypatch, order):
    client = TestClient(main.app)
    review = mock_review(monkeypatch)
    for kind in order:
        assert deliver(client, payload(kind), kind, kind).status_code == 202
        assert asyncio.run(main.process_next_event())
    assert review.await_count == 2
    assert store.get_state(REPO, 9, SHA)["review_verdict"] == "approve"


def test_unlinked_workflow_remains_queryable_without_inventing_a_pr(database, monkeypatch):
    client = TestClient(main.app)
    review = mock_review(monkeypatch)
    body = payload("workflow_run", linked=False)
    deliver(client, body, "workflow_run")
    asyncio.run(main.process_next_event())
    review.assert_awaited_once()
    assert status(database) == "COMPLETED"
    assert store.get_state(REPO, 9, SHA) is None
    matches = event_store.list_unlinked_workflows(REPO.upper(), SHA.upper())
    assert json.loads(matches[0]["event_payload"]) == body
    assert event_store.list_unlinked_workflows("other/repo", SHA) == []


def test_lifespan_worker_processes_existing_queue(database, monkeypatch):
    import threading

    finished = threading.Event()
    review = mock_review(monkeypatch)
    original = main.finish_event

    def finish(*args, **kwargs):
        saved = original(*args, **kwargs)
        if saved:
            finished.set()
        return saved

    monkeypatch.setattr(main, "finish_event", finish)
    deliver(TestClient(main.app), payload("pull_request"))
    with TestClient(main.app):
        assert finished.wait(5)
        assert status(database) == "COMPLETED"
    review.assert_awaited_once()