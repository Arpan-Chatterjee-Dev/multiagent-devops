"""The only module that performs GitHub writes. Every write passes the policy engine first.

GitHubWriter is private to this module on purpose: no other module may import it, so the executor is the
single place where the system can change anything on GitHub.
"""

import hashlib
import json
import logging

from shipyard.audit import store
from shipyard.config import SUMMARY_MARKER
from shipyard.github.writer import GitHubWriter
from shipyard.graph.proposals import review_marker
from shipyard.policy import Facts, Policy, ProposedAction, decide, mask

LOGGER = logging.getLogger(__name__)


def _clean(value):
    """Mask secrets in every string inside a nested value."""
    if isinstance(value, str):
        return mask(value)
    if isinstance(value, list):
        return [_clean(item) for item in value]
    if isinstance(value, dict):
        return {key: _clean(item) for key, item in value.items()}
    return value


def idempotency_key(repo: str, pr: int | None, sha: str | None, action: ProposedAction) -> str:
    """Stable key identifying one action on one PR commit, so retries never repeat a write."""
    digest = hashlib.sha256(json.dumps(action.params, sort_keys=True, default=str).encode()).hexdigest()[:20]
    return f"{repo.lower()}|{pr}|{sha}|{action.type}|{digest}"


class Executor:
    """Runs proposed actions: decide (policy) -> record -> block / ask approval / dry-run / write."""

    def __init__(self, *, repo: str, pr_number: int | None, installation_id: int, reader, delivery_id: str,
                 dry_run: bool, writer: GitHubWriter | None = None):
        """Create an executor for one PR and one delivery."""
        self.repo, self.pr, self.reader, self.delivery_id, self.dry_run = repo, pr_number, reader, delivery_id, dry_run
        self.installation_id = installation_id
        self.writer = writer or GitHubWriter(installation_id)

    async def run(self, action: ProposedAction, facts: Facts, policy: Policy | None) -> dict:
        """Apply the policy decision to one action and return a small outcome record."""
        # Mask secrets first so neither the audit log nor GitHub ever sees them.
        action = action.model_copy(update={"params": _clean(action.params)})
        # The policy decision is always recorded, even when the action is blocked.
        decision = decide(action, facts, policy)
        sha = facts.head_sha
        store.record_decision(delivery_id=self.delivery_id, repository=self.repo, pr_number=self.pr, head_sha=sha,
                              action=action.model_dump(), decision=decision.decision, rule_id=decision.rule_id,
                              reasons=decision.reasons)
        status = {"BLOCK": "blocked", "NEEDS_APPROVAL": "pending_approval"}.get(decision.decision)
        # Nothing is sent yet: the action waits in the approvals table until a human clicks Approve.
        approval_id = None
        if decision.decision == "NEEDS_APPROVAL" and self.pr and sha:
            approval_id = store.create_approval(
                delivery_id=self.delivery_id, repository=self.repo, pr_number=self.pr, head_sha=sha,
                installation_id=self.installation_id, action=action.model_dump(), rule_id=decision.rule_id,
                reasons=decision.reasons)
        if status:
            store.record_execution(delivery_id=self.delivery_id, repository=self.repo, pr_number=self.pr, head_sha=sha,
                                   action_type=action.type, status=status, request=action.params)
        else:
            status = await self._execute(action, sha)
        # Labels attached to a decision (e.g. protected-path) are applied through the same policy-checked path.
        labels = list(decision.labels)
        if action.type == "merge" and status in {"sent", "dry_run"} and decision.rule_id == "MERGE-T0-AUTO":
            labels.append("shipyard:auto-merged")
        if labels and action.type != "add_labels":
            await self.run(ProposedAction(type="add_labels", source="supervisor", params={"labels": labels}),
                           facts, policy)
        return {"action": action.type, "decision": decision.decision, "rule_id": decision.rule_id, "status": status,
                "approval_id": approval_id}

    async def _execute(self, action: ProposedAction, sha: str | None) -> str:
        """Perform an allowed action: dry-run, skip duplicates, or write and audit the result."""
        key = idempotency_key(self.repo, self.pr, sha, action)
        meta = dict(delivery_id=self.delivery_id, repository=self.repo, pr_number=self.pr, head_sha=sha,
                    action_type=action.type, idempotency_key=key)
        if self.dry_run:
            store.record_execution(status="dry_run", request=action.params, **meta)
            return "dry_run"
        # Claim the key before writing so a redelivered webhook cannot repeat the write.
        if not store.claim_idempotency_key(key):
            store.record_execution(status="skipped_duplicate", request=action.params, **meta)
            return "skipped_duplicate"
        try:
            response = await self._dispatch(action)
        except Exception as exc:
            store.release_idempotency_key(key)  # a failed write must stay retryable
            error = {"error": type(exc).__name__}
            http = getattr(exc, "response", None)
            if http is not None:  # keep GitHub's status and message so a failed write can be diagnosed
                error["status_code"] = http.status_code
                error["message"] = mask(http.text[:300])
            LOGGER.warning("GitHub write %s failed (%s)", action.type, error)
            store.record_execution(status="failed", request=action.params, response=error, **meta)
            return "failed"
        # Some endpoints (e.g. add labels) return a JSON list, not an object.
        status = "skipped_existing" if isinstance(response, dict) and response.get("skipped") else "sent"
        store.record_execution(status=status, request=action.params, response=response, **meta)
        return status

    async def _dispatch(self, action: ProposedAction) -> dict:
        """Map an action type to the matching GitHub write call."""
        p, repo, pr = action.params, self.repo, self.pr
        if action.type == "submit_review":
            marker = p.get("marker") or review_marker(p["commit_id"])
            # Second duplicate guard: also look on GitHub, in case our database was reset.
            if await self.reader.review_exists(repo, pr, p["commit_id"], marker):
                return {"skipped": "review already posted"}
            return await self.writer.submit_review(repo, pr, commit_id=p["commit_id"], event=p["event"],
                                                   body=p["body"], comments=p.get("comments", []))
        if action.type == "add_labels":
            return await self.writer.add_labels(repo, pr, p["labels"])
        if action.type == "post_comment":
            return await self.writer.create_comment(repo, pr, p["body"])
        if action.type == "update_summary_comment":
            # The hidden marker lets us find our one summary comment and edit it instead of adding a new one.
            body = f"{SUMMARY_MARKER}\n{p['body']}"
            comment_id = await self.reader.find_summary_comment(repo, pr)
            if comment_id:
                return await self.writer.update_comment(repo, comment_id, body)
            return await self.writer.create_comment(repo, pr, body)
        if action.type == "rerun_failed_jobs":
            return await self.writer.rerun_failed_jobs(repo, p["run_id"])
        if action.type == "merge":
            # Passing the reviewed sha makes GitHub itself refuse the merge if the head moved.
            return await self.writer.merge(repo, pr, sha=p["sha"], method=p["method"])
        raise ValueError(f"unsupported action {action.type}")