"""Deterministic log reducer: runs before any LLM call. Cleans a failed job's log, keeps only the failing step,
caps its size and picks out the evidence lines (errors and file:line locations) the model may cite."""

import re

from shipyard.agents.ci_triage.models import LogEvidence, SourceReference
from shipyard.policy import mask

MAX_EVIDENCE_PER_JOB = 16
MAX_LOG_LINES = 120

ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
TIMESTAMP = re.compile(r"^\ufeff?\d{4}-\d\d-\d\dT[\d:.]+Z?\s?")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x0c\x0e-\x1f\x7f]")
URL_QUERY = re.compile(r"(https?://[^\s?'\"<>]+)\?[^\s'\"<>]+", re.I)
AUTH_HEADER = re.compile(r"\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]+", re.I)
PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.I | re.S)
STEP_START = re.compile(r"^##\[group\](.*)$")
ERROR_LINE = re.compile(r"^(?:##\[error\]|::error)")
NOISE_STEP = re.compile(r"^(?:Post |Complete job|Cleaning up)", re.I)
ERROR_WORDS = re.compile(
    r"\b(?:error|fatal|failed|failure|assert\w*|traceback|exception|panic|timed?\s*out|timeout|cannot|could not|"
    r"not found|no matching|denied|invalid|conflict\w*|unavailable|killed)\b|\b[A-Z]{1,4}\d{3,4}\b", re.I)
GENERIC_LINE = re.compile(r"^(?:(?:##\[error\]|::error::)\s*)?(?:(?:process completed with )?exit(?:ed with)? code\s+\d+\.?|"
                          r"(?:build|job|step|workflow) failed\.?|traceback \(most recent call last\):)$", re.I)
FILE_PATH = r"(?:\./)?[\w@.-]+(?:/[^\s:'\"(),]+)*\.[\w-]+"
LOCATIONS = (
    re.compile(rf"(?<![\w/\\:])(?P<path>{FILE_PATH}):(?P<line>[1-9]\d{{0,8}})(?::(?P<column>[1-9]\d{{0,8}}))?(?!\d)"),
    re.compile(rf"\bFile ['\"](?P<path>{FILE_PATH})['\"], line (?P<line>[1-9]\d{{0,8}})(?!\d)"),
    # javac via Maven: /abs/path/File.java:[11,33]
    re.compile(r"(?P<path>[^\s:\[\]'\"()]+\.java):\[(?P<line>[1-9]\d{0,8}),(?P<column>[1-9]\d{0,8})\]"),
)
# Stack frames inside the JDK or test framework are noise that would crowd out the evidence cap.
FRAMEWORK_FRAME = re.compile(r"^at (?:java\.|javax\.|jdk\.|sun\.|org\.junit\.|org\.opentest4j\.|org\.apache\.maven\.)")
RUNNER_WORKSPACE = re.compile(r"^/home/runner/work/[^/]+/[^/]+/")


def redact(text: str) -> str:
    """Remove control characters, credentials and signed-URL query strings from log text."""
    text = CONTROL.sub("", ANSI.sub("", text))
    text = PRIVATE_KEY.sub(lambda match: "[REDACTED]" + "\n" * match[0].count("\n"), text)
    return mask(AUTH_HEADER.sub("[REDACTED]", URL_QUERY.sub(r"\1?[REDACTED]", text)))


def reduce_log(raw_log: str) -> tuple[list[tuple[int, str]], str | None, int]:
    """Keep only the failing step (found from the first error line), capped to the last MAX_LOG_LINES lines.

    Returns ([(original line number, cleaned text), ...], failing step name, number of lines before reduction).
    """
    lines = [(number, TIMESTAMP.sub("", ANSI.sub("", text)).rstrip())
             for number, text in enumerate(raw_log.replace("\r\n", "\n").split("\n"), 1)]
    lines_before = len(lines)
    first_error = next((i for i, (_, text) in enumerate(lines) if ERROR_LINE.match(text)), None)
    step = None
    if first_error is not None:
        starts = [i for i, (_, text) in enumerate(lines)
                  if STEP_START.match(text) and not NOISE_STEP.match(STEP_START.match(text)[1])]
        start = max((i for i in starts if i <= first_error), default=0)
        end = next((i for i, (_, text) in enumerate(lines) if i > first_error and STEP_START.match(text)), len(lines))
        step = STEP_START.match(lines[start][1])[1].strip() if start in starts else None
        lines = lines[start:end]
    return [(number, text) for number, text in lines if text.strip()][-MAX_LOG_LINES:], step, lines_before


def extract_evidence(job_id: int, lines: list[tuple[int, str]]) -> list[LogEvidence]:
    """Pick the log lines that look like errors or contain `path:line` locations; these become citable evidence."""
    evidence, seen = [], set()
    for number, text in lines:
        text = text.strip()[:600]
        if not text or GENERIC_LINE.fullmatch(text) or text in seen or FRAMEWORK_FRAME.match(text):
            continue
        references = []
        for pattern in LOCATIONS:
            for match in pattern.finditer(text):
                path = RUNNER_WORKSPACE.sub("", match["path"]).removeprefix("./")
                if ".." not in path.split("/"):
                    column = match.groupdict().get("column")
                    references.append(SourceReference(path=path, line=int(match["line"]),
                                                      column=int(column) if column else None))
        if not references and not ERROR_WORDS.search(text):
            continue
        seen.add(text)
        evidence.append(LogEvidence(id=f"{job_id}:{number}", job_id=job_id, log_line=number, excerpt=text,
                                    source_references=references[:8]))
        if len(evidence) == MAX_EVIDENCE_PER_JOB:
            break
    return evidence