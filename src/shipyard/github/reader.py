"""Read-only GitHub client (REST, authenticated as the GitHub App installation).

It has no write methods; GitHub writes live in executor.py and nowhere else.
"""

import re
from typing import Any

import httpx

from shipyard.github.auth import retrieve_bearer_token
from shipyard.config import SUMMARY_MARKER
from shipyard.policy import ChangedFile

API = "https://api.github.com"
API_VERSION = "2022-11-28"
REPO_PATTERN = r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+"


async def request(installation_id: int, method: str, path: str, *, accept: str = "application/vnd.github+json",
                  params: dict | None = None, json: dict | None = None, transport=None) -> httpx.Response:
    """Send one authenticated GitHub API request and return the raw response."""
    token = await retrieve_bearer_token(installation_id=installation_id)
    headers = {"Authorization": f"Bearer {token}", "Accept": accept, "X-GitHub-Api-Version": API_VERSION}
    async with httpx.AsyncClient(timeout=30, transport=transport, follow_redirects=True) as client:
        return await client.request(method, f"{API}{path}", headers=headers, params=params, json=json)


class GitHubReadError(Exception):
    """Raised for unexpected GitHub read responses or invalid repository names."""


def _check_repo(repo: str) -> str:
    """Reject anything that is not a plain owner/name before it goes into a URL."""
    if not re.fullmatch(REPO_PATTERN, repo) or repo.split("/")[1] in {".", ".."}:
        raise GitHubReadError("Invalid repository name")
    return repo


class GitHubReader:
    """Read PRs, files, commits, CI status, file contents, comments and reviews."""

    def __init__(self, installation_id: int, *, transport: httpx.AsyncBaseTransport | None = None):
        """Bind the reader to one GitHub App installation."""
        self.installation_id = installation_id
        self.transport = transport

    async def _get(self, path: str, *, params: dict | None = None, accept: str = "application/vnd.github+json",
                   allow_404: bool = False) -> httpx.Response | None:
        """GET a path; raise on HTTP errors (except an allowed 404, which returns None)."""
        response = await request(self.installation_id, "GET", path, params=params, accept=accept,
                                 transport=self.transport)
        if allow_404 and response.status_code == 404:
            return None
        return response.raise_for_status()

    async def _pages(self, path: str, max_pages: int, params: dict | None = None) -> list[Any]:
        """Follow GitHub pagination for a list endpoint, up to max_pages."""
        items: list[Any] = []
        for page in range(1, max_pages + 1):
            response = await self._get(path, params={"per_page": 100, "page": page, **(params or {})})
            batch = response.json()
            if not isinstance(batch, list):
                raise GitHubReadError("Unexpected list response")
            items.extend(batch)
            if "next" not in response.links:
                break
        return items

    async def pull_request(self, repo: str, number: int) -> dict:
        """Return the PR JSON (the authoritative source of the current head SHA)."""
        return (await self._get(f"/repos/{_check_repo(repo)}/pulls/{number}")).json()

    async def pr_for_sha(self, repo: str, sha: str) -> int | None:
        """The single open PR whose head is this commit, or None when there is none or it is ambiguous."""
        response = await self._get(f"/repos/{_check_repo(repo)}/commits/{sha}/pulls", params={"per_page": 100})
        numbers = {pr["number"] for pr in response.json()
                   if pr.get("state") == "open" and pr["head"]["sha"].lower() == sha.lower()}
        return next(iter(numbers)) if len(numbers) == 1 else None

    async def default_branch(self, repo: str) -> str:
        """Return the repository's default branch name."""
        return (await self._get(f"/repos/{_check_repo(repo)}")).json()["default_branch"]

    async def changed_files(self, repo: str, number: int, expected: int | None = None) -> tuple[list[ChangedFile], bool]:
        """Return the PR's changed files and whether the list is complete (matches the PR's file count)."""
        raw = await self._pages(f"/repos/{_check_repo(repo)}/pulls/{number}/files", 30)
        files = [ChangedFile(path=item["filename"], additions=item.get("additions", 0),
                             deletions=item.get("deletions", 0), previous_path=item.get("previous_filename"),
                             patch=item.get("patch")) for item in raw]
        return files, expected is None or len(files) == expected

    async def commit_messages(self, repo: str, number: int) -> list[str]:
        """Return the PR's commit messages (first 300 commits)."""
        raw = await self._pages(f"/repos/{_check_repo(repo)}/pulls/{number}/commits", 3)
        return [item["commit"]["message"] for item in raw]

    async def ci_status(self, repo: str, sha: str) -> tuple[str | None, int | None]:
        """CI conclusion for exactly this commit: success only if every latest workflow run succeeded."""
        response = await self._get(f"/repos/{_check_repo(repo)}/actions/runs", params={"head_sha": sha, "per_page": 100})
        runs = [run for run in response.json().get("workflow_runs", []) if str(run.get("head_sha", "")).lower() == sha.lower()]
        if not runs:
            return None, None
        latest: dict[Any, dict] = {}
        for run in runs:
            key = run.get("workflow_id")
            current = latest.get(key)
            if current is None or (run.get("run_number", 0), run.get("run_attempt", 1)) > (
                    current.get("run_number", 0), current.get("run_attempt", 1)):
                latest[key] = run
        if any(run.get("status") != "completed" for run in latest.values()):
            return "pending", None
        failed = [run for run in latest.values() if run.get("conclusion") != "success"]
        if failed:
            return str(failed[0].get("conclusion")), failed[0].get("id")
        return "success", next(iter(latest.values())).get("id")

    async def workflow_run(self, repo: str, run_id: int, attempt: int) -> dict:
        """Return one attempt of a workflow run (used to verify it matches the webhook)."""
        return (await self._get(f"/repos/{_check_repo(repo)}/actions/runs/{run_id}/attempts/{attempt}")).json()

    async def workflow_jobs(self, repo: str, run_id: int, attempt: int) -> list[dict]:
        """Return the jobs (with their steps) of one workflow run attempt."""
        response = await self._get(f"/repos/{_check_repo(repo)}/actions/runs/{run_id}/attempts/{attempt}/jobs",
                                   params={"per_page": 100})
        return response.json()["jobs"]

    async def job_log(self, repo: str, job_id: int, max_chars: int = 500_000) -> str:
        """Return the end of a job's log (GitHub redirects to a signed URL; the token is not forwarded)."""
        response = await self._get(f"/repos/{_check_repo(repo)}/actions/jobs/{job_id}/logs")
        return response.text[-max_chars:]

    async def file_text(self, repo: str, path: str, ref: str) -> str | None:
        """Return a file's text at a ref, or None if it does not exist."""
        response = await self._get(f"/repos/{_check_repo(repo)}/contents/{path}", params={"ref": ref},
                                   accept="application/vnd.github.raw+json", allow_404=True)
        return None if response is None else response.text

    async def find_summary_comment(self, repo: str, number: int) -> int | None:
        """Return the id of Shipyard's summary comment on the PR, if it exists."""
        for comment in await self._pages(f"/repos/{_check_repo(repo)}/issues/{number}/comments", 10):
            if SUMMARY_MARKER in (comment.get("body") or ""):
                return comment["id"]
        return None

    async def review_exists(self, repo: str, number: int, commit_id: str, marker: str) -> bool:
        """True when a review carrying this marker was already posted for this commit."""
        for review in await self._pages(f"/repos/{_check_repo(repo)}/pulls/{number}/reviews", 5):
            if review.get("commit_id") == commit_id and marker in (review.get("body") or ""):
                return True
        return False
