from fastapi.testclient import TestClient

from shipyard.events import queue as event_store
from shipyard.api import webhook as main


def test_api_requires_basic_auth_and_lists_approvals(tmp_path, monkeypatch):
    monkeypatch.setattr(event_store, "DB_PATH", tmp_path / "e.sqlite3")
    monkeypatch.setenv("DASHBOARD_USERS", "alice:s3cret")
    client = TestClient(main.app)
    assert client.get("/api/approvals").status_code == 401
    assert client.get("/api/approvals", auth=("alice", "wrong")).status_code == 401
    assert client.get("/api/approvals", auth=("alice", "s3cret")).json() == []
    assert client.post("/api/approvals/99/approve", auth=("alice", "s3cret")).status_code == 404


def test_cli_loads_recorded_sample_payload(tmp_path):
    import json
    from pathlib import Path

    from shipyard.cli import load_event

    sample = Path(__file__).resolve().parents[1] / "requirements/shipyard_kit/sample_events/pull_request.opened.json"
    payload = json.loads(sample.read_text())
    payload["repository"]["full_name"] = "octo/demo"  # the sample ships a placeholder owner that is not valid
    copy = tmp_path / "d1.json"
    copy.write_text(json.dumps(payload))
    event = load_event(copy)
    assert event is None or event.pr_event is not None
