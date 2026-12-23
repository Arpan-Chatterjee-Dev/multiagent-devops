"""The GitHub write client. Only shipyard.actions.executor may import this module."""

import httpx

from shipyard.github.reader import request


class GitHubWriter:
    """Thin wrapper over the GitHub write endpoints the system is allowed to use."""

    def __init__(self, installation_id: int, *, transport: httpx.AsyncBaseTransport | None = None):
        """Bind the writer to one GitHub App installation."""
        self.installation_id = installation_id
        self.transport = transport

    async def _send(self, method: str, path: str, body: dict | None = None) -> dict:
        """Send a write request and return the JSON response (empty dict when there is no body)."""
        response = await request(self.installation_id, method, path, json=body, transport=self.transport)
        response.raise_for_status()
        return response.json() if response.content else {}

    async def submit_review(self, repo: str, number: int, *, commit_id: str, event: str, body: str,
                            comments: list[dict]) -> dict:
        """Submit a PR review pinned to a commit, with inline comments."""
        payload = {"commit_id": commit_id, "event": event, "body": body,
                   "comments": [{"path": c["path"], "line": c["line"], "side": "RIGHT", "body": c["body"]} for c in comments]}
        return await self._send("POST", f"/repos/{repo}/pulls/{number}/reviews", payload)

    async def create_comment(self, repo: str, number: int, body: str) -> dict:
        """Create an issue/PR comment."""
        return await self._send("POST", f"/repos/{repo}/issues/{number}/comments", {"body": body})

    async def update_comment(self, repo: str, comment_id: int, body: str) -> dict:
        """Edit an existing comment in place."""
        return await self._send("PATCH", f"/repos/{repo}/issues/comments/{comment_id}", {"body": body})

    async def add_labels(self, repo: str, number: int, labels: list[str]) -> dict:
        """Add labels to a PR."""
        return await self._send("POST", f"/repos/{repo}/issues/{number}/labels", {"labels": labels})

    async def rerun_failed_jobs(self, repo: str, run_id: int) -> dict:
        """Re-run only the failed jobs of a workflow run."""
        return await self._send("POST", f"/repos/{repo}/actions/runs/{run_id}/rerun-failed-jobs")

    async def merge(self, repo: str, number: int, *, sha: str, method: str) -> dict:
        """Merge the PR. Passing the reviewed SHA makes GitHub reject the merge if the PR head moved."""
        return await self._send("PUT", f"/repos/{repo}/pulls/{number}/merge", {"sha": sha, "merge_method": method})
