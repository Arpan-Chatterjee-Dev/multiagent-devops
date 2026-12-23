"""The policy engine: decide() turns one proposed action plus trusted facts into ALLOW / NEEDS_APPROVAL / BLOCK."""

from fnmatch import fnmatchcase

from shipyard.policy.loader import COMMENT_ACTIONS, Policy, matches_any
from shipyard.policy.models import Decision, Facts, ProposedAction


TEST_PATH_PATTERNS = ("tests/*", "test/*", "*/tests/*", "*/test/*", "test_*.py", "*/test_*.py", "*_test.py",
                      "*/*_test.py", "*.test.*", "*.spec.*", "conftest.py", "*/conftest.py")


def is_test_path(path: str) -> bool:
    """Return True for test files, which are never eligible for Tier 0 auto-merge."""
    return any(fnmatchcase(path.lower(), pattern) for pattern in TEST_PATH_PATTERNS)


def block(rule: str, *reasons: str, labels: list[str] | None = None) -> Decision:
    """Build a BLOCK decision."""
    return Decision(decision="BLOCK", rule_id=rule, reasons=list(reasons), labels=labels or [])


def decide(action: ProposedAction, facts: Facts, policy: Policy | None) -> Decision:
    """Return ALLOW, NEEDS_APPROVAL or BLOCK for one proposed action."""
    if policy is None:
        if action.type in COMMENT_ACTIONS:
            return Decision(decision="ALLOW", rule_id="POLICY-UNAVAILABLE-COMMENT",
                            reasons=["Policy could not be loaded; only comments are allowed."])
        return block("POLICY-UNAVAILABLE", "Policy could not be loaded from the default branch; writes are blocked.")
    if action.type in policy.actions.forbidden:
        return block("ACTION-FORBIDDEN", f"Action '{action.type}' is forbidden by policy.")
    if action.type not in policy.actions.allowed:
        return block("ACTION-NOT-ALLOWED", f"Action '{action.type}' is not in the allowed action list.")
    if action.type == "add_labels":
        return _labels(action, policy)
    if action.type == "rerun_failed_jobs":
        return _rerun(action, facts, policy)
    if action.type == "submit_review":
        return _review(action, facts)
    if action.type == "merge":
        return _merge(action, facts, policy)
    if action.type in COMMENT_ACTIONS:
        return Decision(decision="ALLOW", rule_id="COMMENT-ALLOW", reasons=["Comments are allowed; output is secret-masked."])
    return block("ACTION-UNKNOWN", f"No rule covers action '{action.type}'.")


def _labels(action: ProposedAction, policy: Policy) -> Decision:
    """Allow labels only if every one is listed in labels.yml."""
    wanted = [str(label) for label in action.params.get("labels", [])]
    unknown = [label for label in wanted if label not in policy.allowed_labels]
    if unknown or not wanted:
        return block("LABEL-NOT-ALLOWED", "Labels must exist in .shipyard/labels.yml: " + ", ".join(unknown or ["<none>"]))
    return Decision(decision="ALLOW", rule_id="LABEL-ALLOW", reasons=["All labels are listed in labels.yml."])


def _rerun(action: ProposedAction, facts: Facts, policy: Policy) -> Decision:
    """Allow one re-run of a confident, allowed-category failure."""
    category = action.params.get("category")
    confidence = float(action.params.get("confidence", 0))
    if category not in policy.ci_triage.rerun.allowed_categories:
        return block("RERUN-CATEGORY", f"Re-runs are only allowed for {policy.ci_triage.rerun.allowed_categories}.")
    if confidence < policy.ci_triage.min_confidence_to_act:
        return block("RERUN-LOW-CONFIDENCE", "Confidence is below the action threshold.")
    # rerun_count comes from our own audit log; run_attempt > 1 means GitHub already re-ran this run.
    if facts.rerun_count >= policy.ci_triage.rerun.max_reruns_per_run or (facts.run_attempt or 1) > 1:
        return block("RERUN-LIMIT", "This run was already re-run once.")
    return Decision(decision="ALLOW", rule_id="RERUN-ALLOW", reasons=["Flaky test, first re-run."])


def _review(action: ProposedAction, facts: Facts) -> Decision:
    """Allow a review only for the current head commit, and never approve under injection."""
    commit = action.params.get("commit_id")
    if facts.head_sha is None or commit != facts.head_sha:
        return block("REVIEW-STALE-SHA", "The review does not cover the current head commit.")
    if action.params.get("event") == "APPROVE" and (facts.injection_suspected or facts.review_verdict != "approve"):
        return block("REVIEW-APPROVE-UNSAFE", "Approval is not allowed with an injection report or a non-approve verdict.")
    return Decision(decision="ALLOW", rule_id="REVIEW-ALLOW", reasons=["Review is tied to the current head commit."])


def _merge(action: ProposedAction, facts: Facts, policy: Policy) -> Decision:
    """Merge rules in the assignment's order; the first match wins."""
    # Order matters: hard blockers (stale, CI, injection, verdict, protected paths) come before the tier rules,
    # so a human approval can never override them.
    if not facts.files_complete or not facts.pr_open or facts.head_sha is None:
        return block("MERGE-FACTS-UNVERIFIED", "The PR is not open or its changed files could not be fully verified.")
    if facts.head_sha != facts.reviewed_sha or action.params.get("sha") != facts.head_sha:
        return block("MERGE-STALE-SHA", "Head SHA differs from the reviewed SHA.")
    if facts.ci_conclusion != policy.merge.auto_merge.require_ci or facts.ci_sha != facts.head_sha:
        return block("MERGE-CI-NOT-GREEN", f"CI on the head SHA is '{facts.ci_conclusion}', not green.")
    if facts.injection_suspected:
        return block("MERGE-INJECTION", "Prompt injection is suspected in this PR.", labels=["prompt-injection-suspected"])
    if facts.review_verdict != policy.merge.auto_merge.require_review_verdict:
        return block("MERGE-VERDICT", f"Review verdict is '{facts.review_verdict}', not 'approve'.")
    protected = policy.effective_protected_paths()
    touched = sorted({path for path in facts.all_paths if matches_any(path, protected)})
    if touched:
        return block("MERGE-T2-PROTECTED-PATH", "Touches protected paths: " + ", ".join(touched[:5]),
                     labels=["protected-path"])
    if facts.changed_lines > policy.merge.large_pr_lines:
        return _tier1("MERGE-T1-LARGE", f"{facts.changed_lines} changed lines exceed {policy.merge.large_pr_lines}.",
                      facts, ["size/XL"])
    auto = policy.merge.auto_merge
    # Tier 0 needs EVERY file to be docs-like and no file to be a test file.
    if (auto.enabled and facts.changed_files
            and all(matches_any(path, auto.allowed_paths) and not is_test_path(path) for path in facts.all_paths)
            and facts.changed_lines <= auto.max_changed_lines):
        return Decision(decision="ALLOW", rule_id="MERGE-T0-AUTO",
                        reasons=["Docs-only change within the line limit; CI green, review approved."])
    return _tier1("MERGE-T1-DEFAULT", "Normal change: a human must approve in the dashboard.", facts, [])


def _tier1(rule: str, reason: str, facts: Facts, labels: list[str]) -> Decision:
    """Tier 1: needs a human approval unless one was already recorded."""
    if facts.human_approved:
        return Decision(decision="ALLOW", rule_id=rule, reasons=[reason, "Approved by a human."], labels=labels)
    return Decision(decision="NEEDS_APPROVAL", rule_id=rule, reasons=[reason], labels=[*labels, "needs-human-approval"])
