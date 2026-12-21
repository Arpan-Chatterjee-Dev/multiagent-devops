"""Bounded, read-only GitHub Actions log retrieval."""

import io
import json
import re
import zipfile
from collections import Counter
from dataclasses import dataclass
from typing import Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field

from service.github_auth import retrieve_bearer_token


class TriageLimits(BaseModel):
    max_pages: int = Field(default=5, ge=1, le=20)
    max_jobs: int = Field(default=10, ge=1, le=30)
    job_bytes: int = Field(default=512_000, ge=1, le=2_000_000)
    archive_bytes: int = Field(default=4_000_000, ge=1, le=16_000_000)
    archive_expanded_bytes: int = Field(default=12_000_000, ge=1, le=32_000_000)
    archive_entries: int = Field(default=500, ge=1, le=2000)
    evidence_per_job: int = Field(default=16, ge=1, le=32)
    seconds: float = Field(default=120, gt=0, le=300)


class Job(BaseModel):
    model_config = ConfigDict(strict=True)

    id: int = Field(gt=0)
    name: str = Field(min_length=1, max_length=1024)
    status: str
    conclusion: str | None
    run_id: int
    head_sha: str
    run_attempt: int | None = None


class CIReader(Protocol):
    async def attempt(self, repo: str, run: int, attempt: int) -> dict: ...
    async def jobs(self, repo: str, run: int, attempt: int, page: int) -> tuple[list[Job], bool, int]: ...
    async def job_log(self, repo: str, job: int, limit: int) -> bytes: ...
    async def attempt_logs(self, repo: str, run: int, attempt: int, limit: int) -> bytes: ...


class LogUnavailable(Exception):
    pass


class LogLimit(Exception):
    pass


class GitHubCIReader:
    def __init__(self, installation_id: int, *, transport: httpx.AsyncBaseTransport | None = None):
        self.installation_id = installation_id
        self.transport = transport

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=self.transport, follow_redirects=False, timeout=20, trust_env=False)

    async def _headers(self) -> dict[str, str]:
        token = await retrieve_bearer_token(installation_id=self.installation_id)
        return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2026-03-10"}

    @staticmethod
    def _url(repo: str, path: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repo) or repo.split("/")[1] in {".", ".."}:
            raise ValueError("Invalid repository")
        return f"https://api.github.com/repos/{repo}/actions/{path}"

    async def _json(self, repo: str, path: str, params: dict | None = None) -> tuple[dict, bool]:
        async with self._client() as client:
            async with client.stream("GET", self._url(repo, path), params=params,
                                     headers={**await self._headers(), "Accept-Encoding": "identity"}) as response:
                response.raise_for_status()
                data = json.loads(await self._body(response, 2_000_000))
                if not isinstance(data, dict):
                    raise ValueError("Expected a GitHub JSON object")
                return data, "next" in response.links

    async def attempt(self, repo: str, run: int, attempt: int) -> dict:
        data, _ = await self._json(repo, f"runs/{run}/attempts/{attempt}")
        return data

    async def jobs(self, repo: str, run: int, attempt: int, page: int) -> tuple[list[Job], bool, int]:
        data, more = await self._json(repo, f"runs/{run}/attempts/{attempt}/jobs", {"page": page, "per_page": 100})
        total = data["total_count"]
        if type(total) is not int or total < 0 or not isinstance(data["jobs"], list) or len(data["jobs"]) > 100:
            raise ValueError("Invalid jobs page")
        return [Job.model_validate(job) for job in data["jobs"]], more, total

    @staticmethod
    async def _body(response: httpx.Response, limit: int) -> bytes:
        # Avoid unbounded HTTP decompression before the byte limit is enforced.
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            raise LogUnavailable("Unexpected content encoding")
        data = bytearray()
        chunks = response.aiter_bytes(chunk_size=65536) if response.is_stream_consumed else response.aiter_raw(65536)
        async for chunk in chunks:
            if len(data) + len(chunk) > limit:
                raise LogLimit()
            data.extend(chunk)
        return bytes(data)

    async def _log(self, repo: str, path: str, limit: int) -> bytes:
        redirect_codes = {301, 302, 303, 307, 308}
        async with self._client() as api:
            async with api.stream("GET", self._url(repo, path),
                                  headers={**await self._headers(), "Accept-Encoding": "identity"}) as response:
                if response.status_code not in redirect_codes:
                    return await self._log_body(response, limit)
                url = response.headers.get("location", "")

        # No auth, cookies from the API, proxy environment, or automatic redirects.
        async with self._client() as download:
            for _ in range(3):
                target = httpx.URL(url)
                if target.scheme != "https" or not target.host or target.userinfo or target.port not in {None, 443}:
                    raise LogUnavailable("Invalid log download URL")
                download.cookies.clear()
                async with download.stream("GET", target, headers={"Accept-Encoding": "identity"}) as response:
                    if response.status_code not in redirect_codes:
                        return await self._log_body(response, limit)
                    url = str(target.join(response.headers.get("location", "")))
        raise LogUnavailable("Too many download redirects")

    async def _log_body(self, response: httpx.Response, limit: int) -> bytes:
        if response.status_code in {404, 410}:
            raise LogUnavailable("Logs not available")
        response.raise_for_status()
        data = await self._body(response, limit)
        if not data.strip():
            raise LogUnavailable("Empty logs")
        return data

    async def job_log(self, repo: str, job: int, limit: int) -> bytes:
        return await self._log(repo, f"jobs/{job}/logs", limit)

    async def attempt_logs(self, repo: str, run: int, attempt: int, limit: int) -> bytes:
        return await self._log(repo, f"runs/{run}/attempts/{attempt}/logs", limit)


@dataclass(frozen=True)
class JobLog:
    data: bytes
    source: str


def archive_job_logs(data: bytes, jobs: list[Job], wanted: set[int], limits: TriageLimits) -> dict[int, JobLog]:
    """Only use uniquely named top-level job transcripts. Never extract files to disk."""
    counts = Counter(job.name for job in jobs)
    result = {}
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        if len(entries) > limits.archive_entries or sum(entry.file_size for entry in entries) > limits.archive_expanded_bytes:
            raise LogLimit()
        candidates: dict[str, list[zipfile.ZipInfo]] = {}
        for entry in entries:
            match = re.fullmatch(r"[0-9]+_([^/\\]+)\.txt", entry.filename)
            if match and not entry.is_dir():
                candidates.setdefault(match[1], []).append(entry)
        for job in jobs:
            matches = candidates.get(job.name, [])
            if job.id not in wanted or counts[job.name] != 1 or len(matches) != 1:
                continue
            entry = matches[0]
            if entry.file_size > limits.job_bytes:
                continue
            with archive.open(entry) as stream:
                body = stream.read(limits.job_bytes + 1)
            if body.strip() and len(body) <= limits.job_bytes:
                result[job.id] = JobLog(body, "attempt_archive")
    return result