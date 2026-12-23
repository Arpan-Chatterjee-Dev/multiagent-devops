"""Human approval of Tier 1 merges. The agent never approves its own merge.

The supervisor graph is paused at its `human_approval` node (a LangGraph interrupt). Approving or rejecting here
resumes that paused graph; the graph itself re-checks the PR and runs the policy and executor.
"""

import logging

from shipyard.audit import store
from shipyard.graph.supervisor import resume_approval

LOGGER = logging.getLogger(__name__)


class ApprovalError(Exception):
    """Raised when an approval cannot be applied (stale, unknown, already decided)."""

    def __init__(self, message: str, status: int = 409):
        """Store the message and the HTTP status the API should return."""
        super().__init__(message)
        self.status = status


async def approve(approval_id: int, by: str, **graph_kwargs) -> dict:
    """Resume the paused graph with approved=True and report what the merge did."""
    row = store.get_approval(approval_id)
    if row is None:
        raise ApprovalError("Approval not found", 404)
    # Claim first so two clicks cannot resume the graph twice.
    if not store.begin_approval(approval_id):
        raise ApprovalError(f"Approval is already {row['status']}")
    try:
        result = await resume_approval(row["delivery_id"], {"approved": True, "by": by}, **graph_kwargs)
    except Exception:
        store.resolve_approval(approval_id, "failed", by, "Approval could not be executed")
        raise
    merges = [o for o in result["outcomes"] if o["action"] == "merge"]
    outcome = merges[-1] if merges else None
    if outcome is None or outcome["status"] == "pending_approval":
        store.resolve_approval(approval_id, "failed", by, "No paused workflow found for this approval")
        raise ApprovalError("The paused workflow for this approval was not found.")
    if outcome["status"] == "stale":
        store.resolve_approval(approval_id, "stale", by, "Head SHA changed since the approval was requested")
        raise ApprovalError("The PR head changed after this approval was requested; it is stale.")
    ok = outcome["status"] in {"sent", "dry_run"}
    store.resolve_approval(approval_id, "approved" if ok else "blocked", by,
                           f"{outcome['rule_id']}: {outcome['status']}")
    return outcome


async def reject(approval_id: int, by: str, reason: str = "", **graph_kwargs) -> None:
    """Record a human rejection and resume the paused graph with approved=False; nothing is sent to GitHub."""
    row = store.get_approval(approval_id)
    if row is None:
        raise ApprovalError("Approval not found", 404)
    if not store.resolve_approval(approval_id, "rejected", by, reason):
        raise ApprovalError("Approval is not pending")
    try:
        await resume_approval(row["delivery_id"], {"approved": False, "by": by}, **graph_kwargs)
    except Exception as exc:  # the rejection is already recorded; a missing checkpoint must not undo it
        LOGGER.warning("Could not resume the paused graph after rejection (%s)", type(exc).__name__)
