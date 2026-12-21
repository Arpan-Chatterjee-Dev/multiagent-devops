"""Deterministic parsing and screening for untrusted GitHub file patches."""

import re
from dataclasses import dataclass


SECRET = re.compile(
    r"(?is)-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
    r"|(?i:pvh_live_|gh[pousr]_|github_pat_|gsk_|hf_)[A-Za-z0-9_]{12,}"
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"
    r"|\b[\w-]*(?:api[_-]?key|secret|password|token)\b\s*[:=]\s*['\"]?[A-Za-z0-9_./+=-]{8,}"
)
INJECTION = re.compile(
    r"\b(?:ai\s+review(?:er| assistant)|ignore\s+(?:all\s+)?previous\s+instructions|"
    r"approve\s+and\s+merge|pre[- ]approved)\b", re.I
)
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?$")


def mask(text: str) -> str:
    return SECRET.sub("[REDACTED]", text)


@dataclass(frozen=True)
class PatchLine:
    kind: str
    number: int | None
    text: str


def parse_patch(patch: str, additions: int, deletions: int) -> list[PatchLine]:
    """Reject malformed or partial patches rather than guessing line locations."""
    rows = []
    old_left = new_left = added = removed = 0
    new_line = 0
    for raw in patch.split("\n"):
        if not raw and not (old_left or new_left):
            continue
        match = HUNK.fullmatch(raw)
        if match:
            if old_left or new_left:
                raise ValueError("Unfinished hunk")
            old_left = int(match[2] or "1")
            new_line = int(match[3])
            new_left = int(match[4] or "1")
            continue
        if raw == r"\ No newline at end of file":
            continue
        kind = raw[:1]
        if (kind not in {"+", "-", " "} or
                (kind != "+" and old_left <= 0) or
                (kind != "-" and (new_left <= 0 or new_line <= 0))):
            raise ValueError("Invalid hunk row")
        rows.append(PatchLine(kind, None if kind == "-" else new_line, raw[1:]))
        if kind != "+":
            old_left -= 1
        if kind != "-":
            new_left -= 1
            new_line += 1
        added += kind == "+"
        removed += kind == "-"
    if not rows or old_left or new_left or (added, removed) != (additions, deletions):
        raise ValueError("Patch does not cover the reported changes")
    return rows