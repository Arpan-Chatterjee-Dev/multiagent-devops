from pathlib import Path
import sys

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
from service.event_store import store_events, store_pull_request_status
import hmac
import hashlib
import json
import os
from datetime import datetime, timezone

load_dotenv()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET")
app = FastAPI()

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

async def find_pr_by_sha(repo: str, head_sha: str, token: str):

    owner, repo_name = repo.split("/")

    url = (
        f"https://api.github.com/repos/"
        f"{owner}/{repo_name}/commits/{head_sha}/pulls"
    )

    headers = {
        "Accept": "application/vnd.githubjson",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2026-03-10"
    }

    async with httpx.AsyncClient() as client:
        response = await client.get(url, headers=headers)

        response.raise_for_status()

        pull_requests = response.json()

    for pr in pull_requests:
        if pr["head"]["sha"] == head_sha:
            return pr["number"]

    return None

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

@app.post("/github/events")
async def create_item(request: Request):
    print(f"Received GitHub event request: {request}\n\n")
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
        event = json.loads(raw_body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc

    repository = event.get("repository", {}).get("full_name")
    action = event.get("action")
    if not repository or not action:
        raise HTTPException(status_code=400, detail="Malformed GitHub event payload")

    processing_status = (
        "IGNORED"
        if event_type == "workflow_run" and action != "completed"
        else "RECEIVED"
    )
    event_record = {
        "event_id": delivery_id,
        "event_type": event_type,
        "event_action": action,
        "repository": repository,
        "event_payload": raw_body.decode("utf-8"),
        "received_at": datetime.now(timezone.utc).isoformat(),
        "processing_status": processing_status,
    }

    # The delivery ID is the primary key, so GitHub retries cannot trigger
    # processing twice or create multiple records.
    if not store_events(event_record):
        return {"status": "duplicate", "delivery_id": delivery_id}

    if processing_status == "IGNORED":
        return {"status": "ignored", "delivery_id": delivery_id}

    print("Verified GitHub event:")

    if "workflow_run" in event:
     if event.get("action") != "completed":
        return {"message": "Ignored intermediate workflow event"}
     head_sha =  event["workflow_run"]["head_sha"]
     pr_number = next(
    (
        pr["number"]
        for pr in event.get("workflow_run", {}).get("pull_requests", [])
        if pr.get("head", {}).get("sha") == head_sha
    ),
    None
)

     if pr_number is None:
            pr_number = await find_pr_by_sha(
        repo=event["repository"]["full_name"],
        head_sha=head_sha,
        token= await retrieve_bearer_token(
        installation_id= event["installation"]["id"]
        )
    )

     workflow_event = WorkflowEvent(
            action=event.get("action"),
            run_id=event.get("workflow_run", {}).get("id"),
            run_attempt=event.get("workflow_run", {}).get("run_attempt"),
            head_sha=event.get("workflow_run", {}).get("head_sha"),
            pr_number=pr_number,
            status=event.get("workflow_run", {}).get("status"),
            conclusion=event.get("workflow_run", {}).get("conclusion")
        )

    elif "pull_request" in event:
        #populate PREvent object
        pr_event = PREvent(
            action=event.get("action"),
            pr_number=event.get("pull_request", {}).get("number"),
            head_sha=event.get("pull_request", {}).get("head", {}).get("sha"),
            title=event.get("pull_request", {}).get("title"),
            author=event.get("pull_request", {}).get("user", {}).get("login")
        )

    status_event = workflow_event if "workflow_run" in event else pr_event
    store_pull_request_status(
        {
            "delivery_id": delivery_id,
            "event_type": event_type,
            "pr_number": status_event.pr_number,
            "ci_status": (
                workflow_event.conclusion if "workflow_run" in event else None
            ),
            "head_sha": status_event.head_sha,
            "repository": repository,
        }
    )

    github_event = GitHubEvent(
        delivery_id=request.headers.get("X-GitHub-Delivery"),
        kind="workflow_run" if "workflow_run" in event else "pull_request",
        repo=event.get("repository", {}).get("full_name"),installation_id=event["installation"]["id"],
        pr_event=pr_event if "pull_request" in event else None,
        workflow_event=workflow_event if "workflow_run" in event else None
    )
    print("Constructed GitHubEvent object:")
    print(github_event)

    if "workflow_run" in event and workflow_event.action == "completed":
     if workflow_event.conclusion == "failure":
        # Invoke CI Triage Agent
        pass
     elif workflow_event.conclusion == "success":
        # Record green CI for this PR commit
        pass
    elif "pull_request" in event:
        from agents.PR_Review_Agent import code_review

        result = await code_review(github_event)
        print("Code review result:")
        print(result)

    return {"status": "accepted"}
