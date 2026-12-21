"""Deterministic preprocessing; no model or network access."""

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from agents.ci_logs import JobLog
from agents.review_patch import mask


class SourceReference(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    path: str
    line: int = Field(gt=0)
    column: int | None = Field(default=None, gt=0)


class LogEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: str
    job_id: int
    source: Literal["job_log", "attempt_archive"]
    log_line: int = Field(gt=0)
    excerpt: str = Field(min_length=1, max_length=600)
    source_references: list[SourceReference] = Field(default_factory=list)


ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
TIMESTAMP = re.compile(r"^\d{4}-\d\d-\d\dT\S+\s+")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x0c\x0e-\x1f\x7f]")
URL_QUERY = re.compile(r"(https?://[^\s?'\"<>]+)\?[^\s'\"<>]+", re.I)
AUTH = re.compile(r"\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]+", re.I)
PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.I | re.S)
DIAGNOSTIC = re.compile(
    r"\b(?:error|fatal|failed|failure|assert\w*|traceback|exception|panic|timed?\s*out|timeout|"
    r"cannot|could not|not found|no matching|denied|invalid|unavailable|killed|enoent|econnreset|oom)\b", re.I,
)
GENERIC = re.compile(r"^(?:(?:##\[error\]|::error::)\s*)?(?:(?:process completed with )?exit(?:ed with)? code\s+\d+\.?|"
                     r"(?:build|job|step|workflow) failed\.?|traceback \(most recent call last\):)$", re.I)
PATH = r"(?:\./)?[\w@.-]+(?:/[^\s:'\"(),]+)*\.[\w-]+"
LOCATIONS = (
    re.compile(rf"(?<![\w/\\:])(?P<path>{PATH}):(?P<line>[1-9]\d{{0,8}})(?::(?P<column>[1-9]\d{{0,8}}))?(?!\d)"),
    re.compile(rf"\bFile ['\"](?P<path>{PATH})['\"], line (?P<line>[1-9]\d{{0,8}})(?!\d)"),
    re.compile(rf"::error\s+file=(?P<path>{PATH}),line=(?P<line>[1-9]\d{{0,8}})(?:,col=(?P<column>[1-9]\d{{0,8}}))?(?!\d)"),
)


def redact(text: str) -> str:
    text = CONTROL.sub("", ANSI.sub("", text))
    text = PRIVATE_KEY.sub(lambda m: "[REDACTED]" + "\n" * m[0].count("\n"), text)
    return mask(AUTH.sub("[REDACTED]", URL_QUERY.sub(r"\1?[REDACTED]", text)))


def extract_evidence(job_id: int, log: JobLog, limit: int) -> tuple[list[LogEvidence], bool]:
    text = redact(log.data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n"))
    selected = []
    seen = set()
    truncated = False
    for number, raw_line in enumerate(text.split("\n"), 1):
        line = TIMESTAMP.sub("", raw_line).strip()
        if not line or GENERIC.fullmatch(line) or line in seen:
            continue
        excerpt = line[:600]
        refs = []
        for pattern in LOCATIONS:
            for match in pattern.finditer(excerpt):
                path = match["path"].removeprefix("./")
                if ".." in path.split("/") or "\\" in path:
                    continue
                column = match.groupdict().get("column")
                ref = SourceReference(path=path, line=int(match["line"]), column=int(column) if column else None)
                if ref not in refs and len(refs) < 8:
                    refs.append(ref)
        if not refs and not DIAGNOSTIC.search(excerpt):
            continue
        if len(selected) == limit:
            return selected, True
        seen.add(line)
        truncated |= len(line) > len(excerpt)
        selected.append(LogEvidence(id=f"{job_id}:{number}", job_id=job_id, source=log.source,
                                    log_line=number, excerpt=excerpt, source_references=refs))
    return selected, truncated