"""Data shapes for the PR Review agent."""

from typing import Literal

from pydantic import BaseModel, Field

Severity = Literal["critical", "high", "medium", "low", "nit"]
Status = Literal["complete", "incomplete", "stale_sha", "github_error", "invalid_input", "model_error"]
Recommendation = Literal["approve", "comment", "request_changes", "none"]


class ReviewFinding(BaseModel):
    """One problem found in the diff. `line` is a new-file line number, or None for a file-level finding."""

    file: str
    line: int | None = None
    severity: Severity
    category: Literal["security", "correctness", "missing_tests", "performance", "maintainability", "style"]
    explanation: str = Field(min_length=1, max_length=2000)
    fix_suggestion: str | None = Field(default=None, max_length=2000)


class ChunkReview(BaseModel):
    """What the model returns for one chunk of the diff."""

    findings: list[ReviewFinding] = Field(max_length=30)


class SkippedFile(BaseModel):
    """A file that could not be reviewed, and why. Skipped files make the review incomplete."""

    file: str
    reason: str


class PrReviewResult(BaseModel):
    """The review agent's final output."""

    repository: str
    pr_number: int | None = None
    expected_sha: str | None = None
    reviewed_sha: str | None = None
    current_sha: str | None = None
    status: Status
    recommendation: Recommendation = "none"
    findings: list[ReviewFinding] = Field(default_factory=list)
    inline_findings: list[ReviewFinding] = Field(default_factory=list)
    reviewed_files: list[str] = Field(default_factory=list)
    skipped_files: list[SkippedFile] = Field(default_factory=list)
    expected_file_count: int | None = None
    injection_suspected: bool = False
    message: str = ""
