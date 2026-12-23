"""Gather the trusted facts the policy engine decides on, always from GitHub and storage (never from an LLM)."""

from shipyard.audit import store
from shipyard.policy import Facts


async def build_facts(reader, repo: str, pr_number: int, *, pr: dict | None = None, files=None,
                      files_complete: bool | None = None, ci: tuple[str | None, int | None] | None = None) -> Facts:
    """Build Facts for one PR from fresh GitHub reads (or values the caller already fetched) and stored state."""
    pr = pr or await reader.pull_request(repo, pr_number)
    head = pr["head"]["sha"].lower()
    if files is None:
        files, files_complete = await reader.changed_files(repo, pr_number, pr.get("changed_files"))
    if ci is None:
        ci = await reader.ci_status(repo, head)
    state = store.get_state(repo, pr_number, head) or {}
    verdict = state.get("review_verdict")
    return Facts(repo=repo, pr_number=pr_number, head_sha=head,
                 reviewed_sha=head if verdict else None, pr_open=pr.get("state") == "open",
                 ci_sha=head if ci[0] else None, ci_conclusion=ci[0], review_verdict=verdict,
                 injection_suspected=bool(state.get("injection")), changed_files=files,
                 files_complete=bool(files_complete), run_attempt=state.get("ci_attempt"))
