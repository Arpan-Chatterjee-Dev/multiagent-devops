"""Event normalization: turn a raw GitHub webhook payload into a small GitHubEvent, or None if it should be ignored."""

import re
from typing import Optional

from pydantic import BaseModel

from shipyard.config import bot_login


PR_ACTIONS = {"opened", "synchronize", "reopened", "ready_for_review"}


class WorkflowEvent(BaseModel):
    """A finished GitHub Actions run."""

    action: str
    run_id: int
    run_attempt: int
    head_sha: str
    pr_number: Optional[int] = None
    status: str
    conclusion: Optional[str] = None

class PREvent(BaseModel):
    """A pull request that was opened, updated, reopened or made ready for review."""

    action: str
    pr_number: int
    head_sha: str
    title: str
    author: str

class GitHubEvent(BaseModel):
    """One webhook delivery reduced to what Shipyard needs; exactly one of pr_event/workflow_event is set."""

    delivery_id: str
    kind: str
    repo: str
    installation_id: int
    pr_event: Optional[PREvent] = None
    workflow_event: Optional[WorkflowEvent] = None


def _positive_int(value: object) -> bool:
    """Return True for a real positive integer."""
    return type(value) is int and value > 0


def _object(value: object) -> dict:
    """Return the value if it is a dict, else an empty dict."""
    if not isinstance(value, dict):
        raise ValueError("Expected object")
    return value


def _sha(value: object) -> str:
    """Return a lower-cased 40-hex SHA or None."""
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", value):
        raise ValueError("Expected full head SHA")
    return value.lower()


def normalize_event(delivery_id: str, event_type: str, payload: object) -> GitHubEvent | None:
    """Validate the header-selected payload shape and return None for ignored events."""
    event = _object(payload)
    known_types = {"pull_request", "workflow_run"}
    if event_type not in known_types or (known_types & event.keys()) != {event_type}:
        raise ValueError("Event type does not match payload")
    data = _object(event[event_type])
    repo = _object(event["repository"])["full_name"]
    action = event["action"]
    if (not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repo)
            or repo.split("/")[1] in {".", ".."} or not isinstance(action, str) or not action.strip()):
        raise ValueError("Missing or invalid repository/action")
    if event_type == "pull_request":
        number = data["number"]
        if not _positive_int(number) or ("number" in event and (
            not _positive_int(event["number"]) or event["number"] != number
        )):
            raise ValueError("Invalid PR number")
        head_sha = _sha(_object(data["head"])["sha"])
        if action not in PR_ACTIONS or data.get("draft") is True:
            return None
        sender = event.get("sender")
        if isinstance(sender, dict) and str(sender.get("login", "")).casefold() == bot_login():
            return None  # never react to our own activity
        pr_event = PREvent(action=action, pr_number=number, head_sha=head_sha, title=data.get("title", ""),
                           author=_object(data.get("user", {})).get("login", ""))
        workflow_event = None
    else:
        run_id = data["id"]
        if not _positive_int(run_id) or not isinstance(data.get("status"), str):
            raise ValueError("Invalid workflow run")
        head_sha = _sha(data["head_sha"])
        if action != "completed":
            return None
        if (data["status"] != "completed" or not _positive_int(data.get("run_attempt"))
                or not isinstance(data.get("conclusion"), str) or not data["conclusion"].strip()):
            raise ValueError("Invalid completed workflow run")
        linked = data.get("pull_requests", [])
        if not isinstance(linked, list):
            raise ValueError("Invalid linked PRs")
        numbers = set()
        for value in linked:
            pr = _object(value)
            base = _object(pr.get("base", {}))
            base_repo = _object(base.get("repo", {})).get("full_name")
            if base_repo is not None and (not isinstance(base_repo, str) or base_repo.casefold() != repo.casefold()):
                continue
            if (_sha(_object(pr["head"])["sha"]) == head_sha and _positive_int(pr.get("number"))):
                numbers.add(pr["number"])
        workflow_event = WorkflowEvent(action=action, run_id=run_id, run_attempt=data["run_attempt"],
                                       head_sha=head_sha, pr_number=next(iter(numbers)) if len(numbers) == 1 else None,
                                       status=data["status"], conclusion=data["conclusion"])
        pr_event = None
    installation_id = _object(event["installation"])["id"]
    if not _positive_int(installation_id):
        raise ValueError("Invalid installation ID")
    return GitHubEvent(delivery_id=delivery_id, kind=event_type, repo=repo, installation_id=installation_id,
                       pr_event=pr_event, workflow_event=workflow_event)
