from pathlib import Path
import sys
import asyncio
import logging
import re
import sqlite3
from contextlib import asynccontextmanager, suppress

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from fastapi import FastAPI
from fastapi import Request, HTTPException
import httpx
from pydantic import BaseModel
from typing import Optional
from dotenv import load_dotenv
from service.github_auth import retrieve_bearer_token
from service.event_store import claim_next_event, finish_event, retry_event, store_events
import hmac
import hashlib
import json
import os
from datetime import datetime, timezone

load_dotenv()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET")
LOGGER = logging.getLogger(__name__)
PR_ACTIONS = {"opened", "synchronize", "reopened", "ready_for_review"}
PROCESSING_TIMEOUT = 600
CLAIM_LEASE = PROCESSING_TIMEOUT + 60


@asynccontextmanager
async def lifespan(_app: FastAPI):
    worker = asyncio.create_task(run_worker())
    try:
        yield
    finally:
        worker.cancel()
        with suppress(asyncio.CancelledError):
            await worker


app = FastAPI(lifespan=lifespan)

class WorkflowEvent(BaseModel):
    action: str
    run_id: int
    run_attempt: int
    head_sha: str
    pr_number: Optional[int] = None
    status: str
    conclusion: Optional[str] = None

class PREvent(BaseModel):
    action: str
    pr_number: int
    head_sha: str
    title: str
    author: str

class GitHubEvent(BaseModel):
    delivery_id: str
    kind: str
    repo: str
    installation_id: int
    pr_event: Optional[PREvent] = None
    workflow_event: Optional[WorkflowEvent] = None

async def find_pr_by_sha(repo: str, head_sha: str, token: str) -> int | None:

    owner, repo_name = repo.split("/")

    url = (
        f"https://api.github.com/repos/"
        f"{owner}/{repo_name}/commits/{head_sha}/pulls"
    )

    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2026-03-10"
    }

    matches = set()
    async with httpx.AsyncClient() as client:
        for page in range(1, 11):
            response = await client.get(url, headers=headers, params={"per_page": 100, "page": page})
            response.raise_for_status()
            for pr in response.json():
                if (pr["head"]["sha"].lower() == head_sha and pr.get("state") == "open"
                        and pr["base"]["repo"]["full_name"].casefold() == repo.casefold()
                        and _positive_int(pr["number"])):
                    matches.add(pr["number"])
            if len(matches) > 1:
                return None
            if "next" not in response.links:
                return next(iter(matches), None)
    return None  # A truncated lookup cannot establish a unique association.

def __str__(self):
        if self.pr_event:
            return (
                f"GitHubEvent(delivery_id={self.delivery_id}, "
                f"kind={self.kind}, repo={self.repo}, "
                f"pr_number={self.pr_event.pr_number}, "
                f"head_sha={self.pr_event.head_sha})"
            )

        if self.workflow_event:
            return (
                f"GitHubEvent(delivery_id={self.delivery_id}, "
                f"kind={self.kind}, repo={self.repo}, "
                f"pr_number={self.workflow_event.pr_number}, "
                f"head_sha={self.workflow_event.head_sha}, "
                f"run_id={self.workflow_event.run_id}, "
                f"conclusion={self.workflow_event.conclusion})"
            )

        return f"GitHubEvent(delivery_id={self.delivery_id}, kind={self.kind}, repo={self.repo})"

@app.post("/github/events", status_code=202)
@app.post("/webhooks/github", status_code=202)
async def create_item(request: Request):
    # 1. Get GitHub's signature from the request header
    github_signature = request.headers.get("X-Hub-Signature-256")

    if not github_signature or not WEBHOOK_SECRET:
        raise HTTPException(status_code=401, detail="Missing signature or secret")

    # 2. Get the original, unmodified request body
    raw_body = await request.body()

    # 3. Calculate our own HMAC-SHA256 signature
    calculated_signature = "sha256=" + hmac.new(
        WEBHOOK_SECRET.encode("utf-8"),
        raw_body,
        hashlib.sha256
    ).hexdigest()

    # 4. Compare GitHub's signature with our calculated signature
    if not hmac.compare_digest(github_signature, calculated_signature):
        raise HTTPException(status_code=401, detail="Invalid signature")

    delivery_id = request.headers.get("X-GitHub-Delivery")
    if not delivery_id:
        raise HTTPException(status_code=400, detail="Missing X-GitHub-Delivery header")
    event_type = request.headers.get("X-GitHub-Event")
    if event_type not in {"pull_request", "workflow_run"}:
        raise HTTPException(status_code=400, detail="Unsupported GitHub event type")
    # 5. Only now parse and process the JSON
    try:
        payload = raw_body.decode("utf-8")
        event = json.loads(payload)
        normalized = normalize_event(delivery_id, event_type, event)
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=400, detail="Malformed or mismatched GitHub event payload") from exc

    processing_status = "IGNORED" if normalized is None else "RECEIVED"
    event_record = {
        "event_id": delivery_id,
        "event_type": event_type,
        "event_action": event["action"],
        "repository": event["repository"]["full_name"],
        "event_payload": payload,
        "received_at": datetime.now(timezone.utc).isoformat(),
        "processing_status": processing_status,
    }
    try:
        if await asyncio.to_thread(store_events, event_record):
            status = "ignored" if normalized is None else "accepted"
        elif normalized is not None and await asyncio.to_thread(
            retry_event, delivery_id, event_type=event_type, payload=payload,
        ):
            status = "retry_queued"
        else:
            status = "duplicate"
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail="Event storage unavailable") from exc
    return {"status": status, "delivery_id": delivery_id}


def _positive_int(value: object) -> bool:
    return type(value) is int and value > 0


def _object(value: object) -> dict:
    if not isinstance(value, dict):
        raise ValueError("Expected object")
    return value


def _sha(value: object) -> str:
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


async def _process_event(event: GitHubEvent) -> tuple[str, dict | None, str | None]:
    fields = {"delivery_id": event.delivery_id, "event_type": event.kind, "repository": event.repo}
    if workflow := event.workflow_event:
        number = workflow.pr_number
        if number is None:
            token = await retrieve_bearer_token(installation_id=event.installation_id)
            number = await find_pr_by_sha(event.repo, workflow.head_sha, token)
        if number is None:
            return "COMPLETED", None, workflow.head_sha
        return "COMPLETED", dict(fields, pr_number=number, head_sha=workflow.head_sha,
                                 ci_status=workflow.conclusion), None

    from agents.PR_Review_Agent import code_review

    pr = event.pr_event
    result = await code_review(event)
    if result.status in {"github_error", "model_error"}:
        return "FAILED", None, None
    if result.status in {"invalid_input", "stale_sha"}:
        return "IGNORED", None, None
    review = result.recommendation if result.status == "complete" and result.reviewed_sha == pr.head_sha else None
    return "COMPLETED", dict(fields, pr_number=pr.pr_number, head_sha=pr.head_sha,
                             pr_review_status=review), None


async def process_next_event() -> bool:
    """Process one persisted delivery. A canceled worker leaves its claim recoverable."""
    claim = await asyncio.to_thread(claim_next_event, CLAIM_LEASE)
    if claim is None:
        return False
    delivery_id = claim["event_id"]
    final, pr_status, unlinked = "FAILED", None, None
    try:
        event = normalize_event(delivery_id, claim["event_type"], json.loads(claim["event_payload"]))
    except (ValueError, KeyError, TypeError):
        LOGGER.warning("Stored webhook payload failed validation")
    else:
        try:
            if event is None:
                final = "IGNORED"
            else:
                async with asyncio.timeout(PROCESSING_TIMEOUT):
                    final, pr_status, unlinked = await _process_event(event)
        except Exception as exc:
            LOGGER.warning("Delivery processing failed (%s)", type(exc).__name__)
    finished = await asyncio.to_thread(finish_event, delivery_id, claim["claim_token"], final,
                                       pr_status=pr_status, unlinked_head_sha=unlinked)
    if not finished:
        LOGGER.warning("Delivery claim expired before finalization")
    return True


async def run_worker() -> None:
    while True:
        try:
            if await process_next_event():
                continue
        except sqlite3.Error as exc:
            LOGGER.warning("Event storage unavailable (%s)", type(exc).__name__)
        await asyncio.sleep(0.5)
