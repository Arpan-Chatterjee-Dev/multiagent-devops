"""Diff mapper: turns a file's patch into numbered rows (`+ 12 | code`) so the model never has to count lines,
and records which new-file line numbers can take an inline comment."""

import re
from typing import TypedDict

from shipyard.agents.pr_review.models import ReviewFinding
from shipyard.agents.pr_review.secret_scanner import rows_with_secrets

CHUNK_CHARS = 8000
HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


class Chunk(TypedDict):
    """A slice of one file's diff, with the added-line numbers the model may comment on."""

    file: str
    patch: str
    added_lines: set[int]


def split_diff_into_chunks(path: str, patch: str) -> tuple[list[Chunk], list[ReviewFinding]]:
    """Turn one file's diff into display chunks and report any hardcoded secrets in added lines.

    Each displayed row looks like `+ 12 | code`. Lines containing secrets are replaced by [REDACTED] so the
    secret never reaches the model; we create the critical finding ourselves instead.
    """
    rows: list[tuple[str, int | None, str]] = []  # (kind, new-file line number, text)
    new_line = 0
    for raw in patch.split("\n"):
        header = HUNK_HEADER.match(raw)
        if header:
            new_line = int(header[1])
        elif raw[:1] in {"+", "-", " "}:
            kind = raw[0]
            rows.append((kind, None if kind == "-" else new_line, raw[1:]))
            new_line += kind != "-"

    unsafe_rows = rows_with_secrets(rows)

    findings, chunks = [], []
    lines: list[str] = []
    added: set[int] = set()
    for index, (kind, number, content) in enumerate(rows):
        if index in unsafe_rows:
            content = "[REDACTED]"
            if kind == "+":
                findings.append(ReviewFinding(file=path, line=number, severity="critical", category="security",
                                              explanation="Hardcoded credential-like content [REDACTED]."))
        lines.append(f"{kind} {number or ''} | {content[:500]}")
        if kind == "+":
            added.add(number)
        if sum(len(line) + 1 for line in lines) >= CHUNK_CHARS:
            chunks.append(Chunk(file=path, patch="\n".join(lines), added_lines=added))
            lines, added = [], set()
    if lines:
        chunks.append(Chunk(file=path, patch="\n".join(lines), added_lines=added))
    return chunks, findings
