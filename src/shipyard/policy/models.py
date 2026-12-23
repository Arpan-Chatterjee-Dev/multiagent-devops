"""Data shapes shared by the policy engine, the agents and the executor."""

from typing import Any, Literal

from pydantic import BaseModel, Field


class ProposedAction(BaseModel):
    """An agent's request. It carries no authority: the policy engine decides, the executor acts."""

    type: str
    params: dict[str, Any] = Field(default_factory=dict)
    source: Literal["ci_triage", "pr_review", "supervisor", "human"] = "supervisor"
    reason: str = ""


class Decision(BaseModel):
    """The policy engine's answer for one proposed action."""

    decision: Literal["ALLOW", "NEEDS_APPROVAL", "BLOCK"]
    rule_id: str
    reasons: list[str] = Field(default_factory=list)
    labels: list[str] = Field(default_factory=list)  # labels the executor should add alongside this decision


class ChangedFile(BaseModel):
    """One file changed by the PR, as reported by GitHub."""

    path: str
    additions: int = 0
    deletions: int = 0
    previous_path: str | None = None
    patch: str | None = None

    @property
    def lines(self) -> int:
        """Total changed lines (additions plus deletions)."""
        return self.additions + self.deletions


class Facts(BaseModel):
    """Trusted facts the engine decides on. Gathered from GitHub and storage, never from LLM output."""

    repo: str
    pr_number: int | None = None
    head_sha: str | None = None            # current head, read from GitHub just now
    reviewed_sha: str | None = None        # commit the stored review covers
    pr_open: bool = True
    ci_sha: str | None = None
    ci_conclusion: str | None = None       # conclusion of CI on head_sha: success/failure/pending/None
    review_verdict: str | None = None      # stored verdict for reviewed_sha
    injection_suspected: bool = False
    changed_files: list[ChangedFile] = Field(default_factory=list)
    files_complete: bool = True            # all changed files were listed
    rerun_count: int = 0
    run_attempt: int | None = None
    human_approved: bool = False           # set only by the approval endpoint after re-checks

    @property
    def changed_lines(self) -> int:
        """Total changed lines across the whole PR."""
        return sum(item.lines for item in self.changed_files)

    @property
    def all_paths(self) -> list[str]:
        """Every touched path, including the old name of renamed files."""
        paths = []
        for item in self.changed_files:
            paths.append(item.path)
            if item.previous_path:
                paths.append(item.previous_path)
        return paths
