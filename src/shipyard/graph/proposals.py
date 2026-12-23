"""Turn agent output into ProposedActions. Agents suggest; the policy engine decides."""

from shipyard.policy import ProposedAction
from shipyard.policy import mask

REVIEW_EVENT = {"approve": "APPROVE", "comment": "COMMENT", "request_changes": "REQUEST_CHANGES"}
CATEGORY_LABEL = {"code_bug": "ci:code-bug", "flaky_test": "ci:flaky", "dependency": "ci:dependency",
                  "lint": "ci:lint", "infra_config": "ci:infra"}


def review_marker(sha: str) -> str:
    """Hidden marker that makes a review comment idempotent per commit."""
    return f"<!-- shipyard:review:{sha} -->"


def _finding_text(finding) -> str:
    """Format one finding as masked Markdown."""
    text = f"**{finding.severity} / {finding.category}**: {finding.explanation}"
    if finding.fix_suggestion:
        text += f"\n\nSuggested fix: {finding.fix_suggestion}"
    return mask(text)


def review_body(result, sha: str, *, injection: bool, max_inline: int, addendum: str = "") -> tuple[str, list[dict]]:
    """Build the review body and inline comments from a review result."""
    inline_keys = []
    comments = []
    for finding in result.inline_findings:
        if finding.line and len(comments) < max_inline:
            comments.append({"path": finding.file, "line": finding.line, "body": _finding_text(finding)})
            inline_keys.append((finding.file, finding.line, finding.explanation))
    rest = [f for f in result.findings if (f.file, f.line, f.explanation) not in inline_keys]
    lines = [review_marker(sha), addendum or f"Shipyard review of `{sha[:7]}`: **{result.recommendation}**."]
    if injection:
        lines.append("Warning: the PR contains text aimed at AI reviewers. It was ignored and flagged for a human.")
    if result.status != "complete":
        lines.append(f"Coverage is incomplete ({result.status}): {mask(result.message)}")
    for item in result.skipped_files[:10]:
        lines.append(f"- Not reviewed: `{item.file}` ({item.reason})")
    if rest:
        lines.append("\nOther findings:")
        lines.extend(f"- `{f.file}`{':' + str(f.line) if f.line else ''} {_finding_text(f)}" for f in rest[:15])
    return "\n".join(lines), comments


def review_actions(result, sha: str, *, injection: bool, max_inline: int) -> list[ProposedAction]:
    """Turn a review result into submit_review and add_labels proposals."""
    event = REVIEW_EVENT.get(result.recommendation, "COMMENT")
    if event == "APPROVE" and injection:
        event = "COMMENT"
    body, comments = review_body(result, sha, injection=injection, max_inline=max_inline)
    actions = [ProposedAction(type="submit_review", source="pr_review", reason=f"verdict {result.recommendation}",
                              params={"commit_id": sha, "event": event, "body": body, "comments": comments})]
    labels = []
    if any(f.category == "security" for f in result.findings):
        labels.append("security")
    if any(f.category == "missing_tests" for f in result.findings):
        labels.append("needs-tests")
    if injection:
        labels.append("prompt-injection-suspected")
    if result.status == "complete":
        labels.append("shipyard:reviewed")
    if labels:
        actions.append(ProposedAction(type="add_labels", source="pr_review", params={"labels": labels}))
    return actions


def ci_review_addendum(result, sha: str, diagnosis, max_inline: int) -> ProposedAction:
    """A COMMENT-only review that links a CI failure to the line it points at."""
    intro = (f"CI failed in `{diagnosis.failing_job or 'a job'}` at step `{diagnosis.failing_step or 'unknown'}`; "
             f"likely cause: {mask(diagnosis.root_cause)}")
    body, comments = review_body(result, sha, injection=result.injection_suspected, max_inline=max_inline,
                                 addendum=intro)
    body = body.replace(review_marker(sha), f"<!-- shipyard:ci-review:{sha} -->", 1)
    return ProposedAction(type="submit_review", source="pr_review", reason="CI-aware review (handoff)",
                          params={"commit_id": sha, "event": "COMMENT", "body": body, "comments": comments,
                                  "marker": f"<!-- shipyard:ci-review:{sha} -->"})


def triage_actions(result, *, min_confidence: float, run_id: int | None, run_attempt: int | None) -> list[ProposedAction]:
    """Labels, an explanatory comment and, for flaky tests only, one re-run request."""
    diagnoses = sorted(result.diagnoses, key=lambda d: d.confidence, reverse=True)
    top = diagnoses[0] if diagnoses else None
    actions: list[ProposedAction] = []
    if top is None or top.confidence < min_confidence:
        actions.append(ProposedAction(type="add_labels", source="ci_triage", params={"labels": ["needs-human-triage"]}))
        note = f"CI triage was not confident enough to act (status: {result.status})."
        actions.append(ProposedAction(type="post_comment", source="ci_triage", params={"body": note, "kind": "triage"}))
        return actions
    labels = [CATEGORY_LABEL[top.category]] if top.category in CATEGORY_LABEL else ["needs-human-triage"]
    actions.append(ProposedAction(type="add_labels", source="ci_triage", params={"labels": labels}))
    where = f" in `{top.suspected_file}`" + (f":{top.suspected_line}" if top.suspected_line else "") if top.suspected_file else ""
    advice = "\n".join(f"- {mask(item)}" for item in top.remediation)
    body = (f"CI triage: **{top.category}** (confidence {top.confidence:.2f}){where}.\n\n{mask(top.root_cause)}"
            + (f"\n\nSuggested next steps:\n{advice}" if advice else ""))
    actions.append(ProposedAction(type="post_comment", source="ci_triage", params={"body": body, "kind": "triage"}))
    if top.category == "flaky_test" and run_id is not None:
        actions.append(ProposedAction(type="rerun_failed_jobs", source="ci_triage",
                                      params={"run_id": run_id, "run_attempt": run_attempt,
                                              "category": top.category, "confidence": top.confidence}))
    return actions


def merge_action(sha: str, method: str) -> ProposedAction:
    """Propose a merge of the reviewed commit."""
    return ProposedAction(type="merge", source="supervisor", params={"sha": sha, "method": method},
                          reason="CI finished and a review exists for this commit")
