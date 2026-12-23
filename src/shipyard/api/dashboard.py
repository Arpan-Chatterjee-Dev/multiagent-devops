"""Read/approve API used by the dashboard. HTTP Basic auth from DASHBOARD_USERS ("alice:pw,bob:pw")."""

import os
import secrets

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from shipyard.actions import approval
from shipyard.audit import store

router = APIRouter(prefix="/api")
basic = HTTPBasic()


def _users() -> dict[str, str]:
    """Load dashboard users from the DASHBOARD_USERS environment variable."""
    pairs = (item.split(":", 1) for item in os.getenv("DASHBOARD_USERS", "").split(",") if ":" in item)
    return {name.strip(): password for name, password in pairs}


def current_user(credentials: HTTPBasicCredentials = Depends(basic)) -> str:
    """Authenticate the request with HTTP Basic and return the username."""
    expected = _users().get(credentials.username)
    if expected is None or not secrets.compare_digest(credentials.password.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Invalid credentials", headers={"WWW-Authenticate": "Basic"})
    return credentials.username


@router.get("/activity")
def activity(limit: int = 50, user: str = Depends(current_user)):
    """List recent agent runs, decisions and executions."""
    return store.activity(min(max(limit, 1), 200))


@router.get("/prs/{number}")
def pr_trace(number: int, repo: str, user: str = Depends(current_user)):
    """Return the full audit trail for one PR."""
    return store.pr_trace(repo, number)


@router.get("/approvals")
def approvals(status: str | None = "pending", user: str = Depends(current_user)):
    """List approvals, optionally by status."""
    return store.list_approvals(status)


@router.post("/approvals/{approval_id}/approve")
async def approve(approval_id: int, user: str = Depends(current_user)):
    """Approve a pending approval (re-checks the head SHA first)."""
    try:
        return await approval.approve(approval_id, user)
    except approval.ApprovalError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@router.post("/approvals/{approval_id}/reject")
async def reject(approval_id: int, reason: str = "", user: str = Depends(current_user)):
    """Reject a pending approval."""
    try:
        await approval.reject(approval_id, user, reason)
    except approval.ApprovalError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    return {"status": "rejected"}


@router.get("/policy")
async def policy(repo: str | None = None, user: str = Depends(current_user)):
    """Show the policy currently active on the target repo's default branch."""
    from shipyard import config
    from shipyard.github.reader import GitHubReader
    from shipyard.policy import POLICY_PATH

    repo = repo or config.target_repo()
    row = next((a for a in store.list_approvals(None) if a["repository"] == repo), None)
    # Prefer an installation seen in an approval; otherwise use the one configured in .env.
    installation = row["installation_id"] if row else os.getenv("GITHUB_INSTALLATION_ID")
    if not repo or not installation:
        raise HTTPException(status_code=404, detail="No installation known: set GITHUB_INSTALLATION_ID in .env")
    reader = GitHubReader(int(installation))
    return {"repo": repo, "path": POLICY_PATH,
            "text": await reader.file_text(repo, POLICY_PATH, await reader.default_branch(repo))}
