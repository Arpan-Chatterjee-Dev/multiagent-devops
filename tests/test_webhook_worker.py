import asyncio
import hmac
import json
import sqlite3
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from agents import PR_Review_Agent
from service import event_store, main


SHA = "a" * 40
REPO = "example/repo"
SECRET = "test-only-webhook-secret"


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = tmp_path / "events.sqlite3"
    monkeypatch.setattr(event_store, "DB_PATH", path)
    monkeypatch.setattr(main, "WEBHOOK_SECRET", SECRET)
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
    review = AsyncMock(return_value=PR_Review_Agent.PrReviewResult(
        repository=REPO, pr_number=9, status="complete", recommendation="approve", reviewed_sha=SHA,
    ))
    monkeypatch.setattr(PR_Review_Agent, "code_review", review)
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
    review.side_effect = [review.return_value.model_copy(update={"status": "github_error"}), review.return_value]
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
    mock_review(monkeypatch)
    for kind in order:
        assert deliver(client, payload(kind), kind, kind).status_code == 202
        assert asyncio.run(main.process_next_event())
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT repository, pr_number, head_sha, pr_review_status, ci_status "
                          "FROM pull_request_status").fetchall() == [(REPO, 9, SHA, "approve", "success")]


def test_unlinked_workflow_remains_queryable_without_inventing_a_pr(database, monkeypatch):
    client = TestClient(main.app)
    monkeypatch.setattr(main, "retrieve_bearer_token", AsyncMock(return_value="fake"))
    lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(main, "find_pr_by_sha", lookup)
    body = payload("workflow_run", linked=False)
    deliver(client, body, "workflow_run")
    asyncio.run(main.process_next_event())
    lookup.assert_awaited_once_with(REPO, SHA, "fake")
    assert status(database) == "COMPLETED"
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT count(*) FROM pull_request_status").fetchone() == (0,)
    matches = event_store.list_unlinked_workflows(REPO.upper(), SHA.upper())
    assert json.loads(matches[0]["event_payload"]) == body
    assert event_store.list_unlinked_workflows("other/repo", SHA) == []


def test_lookup_uses_correct_accept_header_and_does_not_guess_between_prs(monkeypatch):
    def handle(request):
        assert request.headers["Accept"] == "application/vnd.github+json"
        refs = [{"number": number, "head": {"sha": SHA}, "state": "open",
                 "base": {"repo": {"full_name": REPO}}} for number in (1, 2)]
        return httpx.Response(200, json=refs)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(main.httpx, "AsyncClient", lambda: client)
    assert asyncio.run(main.find_pr_by_sha(REPO, SHA, "fake")) is None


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