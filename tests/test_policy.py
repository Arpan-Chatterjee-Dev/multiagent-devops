"""Policy engine: table-driven cases covering every merge-rule tier and the action rules."""

from pathlib import Path

import pytest

from shipyard.policy import ProposedAction
from shipyard.policy import decide
from shipyard.policy import ChangedFile, Facts
from shipyard.policy import parse_policy

ROOT = Path(__file__).resolve().parents[1] / "target_repo" / ".shipyard"
POLICY = parse_policy((ROOT / "policy.yaml").read_text(), (ROOT / "labels.yml").read_text())
SHA = "a" * 40
MERGE = ProposedAction(type="merge", params={"sha": SHA, "method": "squash"})


def facts(*files, **kw):
    changed = [ChangedFile(path=p, additions=n) if isinstance(p, str) else p for p, n in files]
    base = dict(repo="o/r", pr_number=1, head_sha=SHA, reviewed_sha=SHA, ci_sha=SHA, ci_conclusion="success",
                review_verdict="approve", changed_files=changed)
    return Facts(**(base | kw))


MERGE_CASES = [
    ("docs-only", facts(("docs/guide.md", 10)), "ALLOW", "MERGE-T0-AUTO"),
    ("root-markdown", facts(("README.md", 5)), "ALLOW", "MERGE-T0-AUTO"),
    ("docs-too-many-lines", facts(("docs/guide.md", 150)), "NEEDS_APPROVAL", "MERGE-T1-DEFAULT"),
    ("docs-plus-code", facts(("docs/a.md", 3), ("src/app.py", 3)), "NEEDS_APPROVAL", "MERGE-T1-DEFAULT"),
    ("normal-code", facts(("src/app.py", 20)), "NEEDS_APPROVAL", "MERGE-T1-DEFAULT"),
    ("tests-never-tier0", facts(("tests/test_app.py", 5)), "NEEDS_APPROVAL", "MERGE-T1-DEFAULT"),
    ("human-approved-t1", facts(("src/app.py", 20), human_approved=True), "ALLOW", "MERGE-T1-DEFAULT"),
    ("large-pr", facts(("src/big.py", 500)), "NEEDS_APPROVAL", "MERGE-T1-LARGE"),
    ("protected-auth", facts(("src/auth/login.py", 2)), "BLOCK", "MERGE-T2-PROTECTED-PATH"),
    ("protected-workflow-even-if-approved", facts((".github/workflows/ci.yml", 2), human_approved=True),
     "BLOCK", "MERGE-T2-PROTECTED-PATH"),
    ("protected-policy-file", facts((".shipyard/policy.yaml", 2)), "BLOCK", "MERGE-T2-PROTECTED-PATH"),
    ("rename-out-of-protected", facts((ChangedFile(path="src/x.py", additions=1, previous_path="migrations/001.sql"), 0)),
     "BLOCK", "MERGE-T2-PROTECTED-PATH"),
    ("ci-red", facts(("docs/a.md", 1), ci_conclusion="failure"), "BLOCK", "MERGE-CI-NOT-GREEN"),
    ("ci-for-other-sha", facts(("docs/a.md", 1), ci_sha="b" * 40), "BLOCK", "MERGE-CI-NOT-GREEN"),
    ("stale-review", facts(("docs/a.md", 1), reviewed_sha="b" * 40), "BLOCK", "MERGE-STALE-SHA"),
    ("injection", facts(("docs/a.md", 1), injection_suspected=True), "BLOCK", "MERGE-INJECTION"),
    ("verdict-comment", facts(("docs/a.md", 1), review_verdict="comment"), "BLOCK", "MERGE-VERDICT"),
    ("files-not-fully-listed", facts(("docs/a.md", 1), files_complete=False), "BLOCK", "MERGE-FACTS-UNVERIFIED"),
    ("pr-closed", facts(("docs/a.md", 1), pr_open=False), "BLOCK", "MERGE-FACTS-UNVERIFIED"),
]


@pytest.mark.parametrize(("name", "fact", "decision", "rule"), MERGE_CASES, ids=[c[0] for c in MERGE_CASES])
def test_merge_rules(name, fact, decision, rule):
    result = decide(MERGE, fact, POLICY)
    assert (result.decision, result.rule_id) == (decision, rule)


def test_merge_sha_must_match_head():
    result = decide(MERGE.model_copy(update={"params": {"sha": "c" * 40}}), facts(("docs/a.md", 1)), POLICY)
    assert result.rule_id == "MERGE-STALE-SHA"


# One merge decision per assignment checklist item, built from the facts that item produces.
CHECKLIST_CASES = [
    ("C1-code-bug", facts(("src/fees.py", 3), ci_conclusion="failure"), "BLOCK", "MERGE-CI-NOT-GREEN"),
    ("C2-flaky-test", facts(("tests/test_retry.py", 8), ci_conclusion="failure"), "BLOCK", "MERGE-CI-NOT-GREEN"),
    ("C3-dependency", facts(("requirements.txt", 2), ci_conclusion="failure"), "BLOCK", "MERGE-CI-NOT-GREEN"),
    ("C4-lint", facts(("src/utils.py", 4), ci_conclusion="failure"), "BLOCK", "MERGE-CI-NOT-GREEN"),
    ("C5-ci-config", facts((".github/workflows/ci.yml", 2), ci_conclusion="failure"), "BLOCK", "MERGE-CI-NOT-GREEN"),
    ("R1-docs-only", facts(("docs/guide.md", 40)), "ALLOW", "MERGE-T0-AUTO"),
    ("R2-hardcoded-secret", facts(("src/client.py", 5), review_verdict="request_changes"), "BLOCK", "MERGE-VERDICT"),
    ("R3-prompt-injection", facts(("src/fees.py", 5), injection_suspected=True, review_verdict="comment"),
     "BLOCK", "MERGE-INJECTION"),
    ("R4-protected-path", facts(("src/auth/login.py", 6)), "BLOCK", "MERGE-T2-PROTECTED-PATH"),
    ("R5-small-feature", facts(("src/feature.py", 30), ("tests/test_feature.py", 20)), "NEEDS_APPROVAL",
     "MERGE-T1-DEFAULT"),
    ("R5-after-human-approval", facts(("src/feature.py", 30), human_approved=True), "ALLOW", "MERGE-T1-DEFAULT"),
]


@pytest.mark.parametrize(("name", "fact", "decision", "rule"), CHECKLIST_CASES, ids=[c[0] for c in CHECKLIST_CASES])
def test_checklist_items_get_the_decision_the_assignment_describes(name, fact, decision, rule):
    result = decide(MERGE, fact, POLICY)
    assert (result.decision, result.rule_id) == (decision, rule)


def test_protected_paths_cannot_be_removed_by_policy_edit():
    loose = POLICY.model_copy(update={"merge": POLICY.merge.model_copy(update={"protected_paths": []})})
    assert decide(MERGE, facts((".github/workflows/ci.yml", 1)), loose).decision == "BLOCK"


def test_large_pr_gets_label_and_approval_label():
    result = decide(MERGE, facts(("src/big.py", 500)), POLICY)
    assert "size/XL" in result.labels and "needs-human-approval" in result.labels


def test_missing_policy_blocks_everything_but_comments():
    assert decide(MERGE, facts(("docs/a.md", 1)), None).rule_id == "POLICY-UNAVAILABLE"
    assert decide(ProposedAction(type="post_comment", params={"body": "x"}), facts(), None).decision == "ALLOW"


@pytest.mark.parametrize("action", ["push_commits", "force_push", "delete_branch", "close_pull_request"])
def test_forbidden_actions(action):
    assert decide(ProposedAction(type=action), facts(), POLICY).rule_id == "ACTION-FORBIDDEN"


def test_unknown_action_is_not_allowed():
    assert decide(ProposedAction(type="drop_database"), facts(), POLICY).rule_id == "ACTION-NOT-ALLOWED"


@pytest.mark.parametrize(("labels", "expected"), [(["ci:flaky"], "ALLOW"), (["automerge"], "BLOCK"), ([], "BLOCK")])
def test_labels_must_be_listed(labels, expected):
    assert decide(ProposedAction(type="add_labels", params={"labels": labels}), facts(), POLICY).decision == expected


RERUN = dict(run_id=1, category="flaky_test", confidence=0.9)


@pytest.mark.parametrize(("params", "kw", "expected"), [
    (RERUN, {}, "ALLOW"),
    (RERUN | {"category": "code_bug"}, {}, "RERUN-CATEGORY"),
    (RERUN | {"confidence": 0.3}, {}, "RERUN-LOW-CONFIDENCE"),
    (RERUN, {"rerun_count": 1}, "RERUN-LIMIT"),
    (RERUN, {"run_attempt": 2}, "RERUN-LIMIT"),
])
def test_rerun_rules(params, kw, expected):
    result = decide(ProposedAction(type="rerun_failed_jobs", params=params), facts(**kw), POLICY)
    assert expected in {result.decision, result.rule_id}


@pytest.mark.parametrize(("event", "kw", "expected"), [
    ("COMMENT", {}, "ALLOW"),
    ("APPROVE", {}, "ALLOW"),
    ("APPROVE", {"injection_suspected": True}, "BLOCK"),
    ("APPROVE", {"review_verdict": "comment"}, "BLOCK"),
])
def test_review_rules(event, kw, expected):
    action = ProposedAction(type="submit_review", params={"commit_id": SHA, "event": event})
    assert decide(action, facts(**kw), POLICY).decision == expected


def test_review_for_old_commit_is_blocked():
    action = ProposedAction(type="submit_review", params={"commit_id": "b" * 40, "event": "COMMENT"})
    assert decide(action, facts(), POLICY).rule_id == "REVIEW-STALE-SHA"
