"""Data shapes for the CI Triage agent."""

from typing import Literal

from pydantic import BaseModel, Field

Category = Literal["code_bug", "flaky_test", "dependency", "lint", "infra_config", "unknown"]
Status = Literal["complete", "insufficient_evidence", "not_applicable", "github_error", "model_error"]


class SourceReference(BaseModel):
    """A `path:line` location found in a log line (for example a failing test)."""

    path: str
    line: int
    column: int | None = None


class LogEvidence(BaseModel):
    """One log line the model is allowed to cite. The ID is `<job_id>:<log line number>`."""

    id: str
    job_id: int
    log_line: int
    excerpt: str
    source_references: list[SourceReference] = Field(default_factory=list)


class DiagnosisDraft(BaseModel):
    """What the model returns for one root cause."""

    category: Category
    root_cause: str | None = None
    confidence: float = Field(ge=0, le=1)
    evidence_ids: list[str] = Field(default_factory=list, max_length=5)
    remediation: list[str] = Field(default_factory=list, max_length=4)


class JobAssessment(BaseModel):
    """The model's answer for one failed job."""

    diagnoses: list[DiagnosisDraft] = Field(max_length=4)


class Diagnosis(BaseModel):
    """A validated root cause. `suspected_file` and `suspected_line` drive the CI -> PR Review handoff."""

    category: Category
    root_cause: str
    confidence: float
    evidence_ids: list[str]
    remediation: list[str] = Field(default_factory=list)
    job_ids: list[int] = Field(default_factory=list)
    source_references: list[SourceReference] = Field(default_factory=list)
    failing_job: str | None = None
    failing_step: str | None = None

    @property
    def suspected_file(self) -> str | None:
        """File path of the first source reference, if any."""
        return self.source_references[0].path if self.source_references else None

    @property
    def suspected_line(self) -> int | None:
        """Line number of the first source reference, if any."""
        return self.source_references[0].line if self.source_references else None


class CiTriageResult(BaseModel):
    """The triage agent's final output."""

    repository: str
    run_id: int | None = None
    run_attempt: int | None = None
    head_sha: str | None = None
    pr_number: int | None = None
    status: Status
    diagnoses: list[Diagnosis] = Field(default_factory=list)
    evidence: list[LogEvidence] = Field(default_factory=list)
    raw_diagnoses: list[DiagnosisDraft] = Field(default_factory=list)  # model answers before validation, for the trace