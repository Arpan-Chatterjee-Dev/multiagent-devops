import asyncio
from unittest.mock import AsyncMock

import pytest
from langgraph.errors import NodeCancelledError

from agents import Supervisor_Agent as supervisor
from agents.CI_Triage_Agent import CiTriageResult, Diagnosis, TriageCoverage
from agents.PR_Review_Agent import PrReviewResult
from service.main import GitHubEvent, PREvent, WorkflowEvent


SHA = "a" * 40
REPO = "example/repo"


def pr_event(**overrides):
    return GitHubEvent(delivery_id="pr", kind="pull_request", repo=REPO, installation_id=1, pr_event=PREvent(
        **(dict(action="opened", pr_number=9, head_sha=SHA, title="Review", author="dev") | overrides),
    ))


def ci_event(**overrides):
    return GitHubEvent(delivery_id="ci", kind="workflow_run", repo=REPO, installation_id=1, workflow_event=WorkflowEvent(
        **(dict(action="completed", status="completed", conclusion="failure", pr_number=9, head_sha=SHA,
                run_id=12, run_attempt=2) | overrides),
    ))


def review_result(**overrides):
    return PrReviewResult(**(dict(repository=REPO, pr_number=9, expected_sha=SHA, reviewed_sha=SHA,
                                  current_sha=SHA, status="complete", recommendation="approve",
                                  expected_file_count=1, reviewed_files=["src/app.py"]) | overrides))


def triage_result(**overrides):
    return CiTriageResult(**(dict(repository=REPO, pr_number=9, head_sha=SHA, run_id=12, run_attempt=2,
                                  status="complete", diagnoses=[Diagnosis(
                                      category="test_failure", root_cause="Assertion failed", confidence="high",
                                      evidence_ids=["1:1"], remediation=["Inspect the assertion"], job_ids=[1],
                                      source_references=[],
                                  )]) | overrides))


@pytest.fixture
def specialists(monkeypatch):
    review = AsyncMock(return_value=review_result())
    triage = AsyncMock(return_value=triage_result())
    monkeypatch.setattr(supervisor, "code_review", review)
    monkeypatch.setattr(supervisor, "triage_ci", triage)
    return review, triage


def run(event, prior=None):
    return asyncio.run(supervisor.coordinate(event, prior=prior))


@pytest.mark.parametrize("events", [(pr_event(), ci_event()), (ci_event(), pr_event())])
def test_both_delivery_orders_reuse_only_the_correlated_counterpart(events, specialists):
    review, triage = specialists
    first, second = events
    prior = run(first)
    assert prior.status == "partial"
    if first.pr_event:
        assert prior.pr_review == review.return_value and prior.ci_triage_state == "missing"
        triage.assert_not_awaited()
    else:
        assert prior.ci_triage == triage.return_value and prior.pr_review_state == "missing"
        review.assert_not_awaited()
    result = run(second, prior)
    assert result.status == "complete" and result.gaps == () and result.proposed_follow_ups == ()
    assert (result.repository, result.pr_number, result.head_sha) == (REPO, 9, SHA)
    assert (result.run_id, result.run_attempt, result.workflow_conclusion) == (12, 2, "failure")
    assert result.delivery_id == second.delivery_id
    assert isinstance(result.pr_review, PrReviewResult) and isinstance(result.ci_triage, CiTriageResult)
    assert result.pr_review == review.return_value and result.ci_triage == triage.return_value
    assert "recommendation" not in result.model_dump()
    assert supervisor.SupervisorResult.model_validate_json(result.model_dump_json()) == result
    review.assert_awaited_once_with(pr_event())
    triage.assert_awaited_once_with(ci_event())


@pytest.mark.parametrize("event", [pr_event(action="closed"), ci_event(action="requested", status="queued"),
                                   GitHubEvent(delivery_id="push", kind="push", repo=REPO, installation_id=1)])
def test_unsupported_events_do_not_call_either_specialist(event, specialists):
    result = run(event)
    assert result.status == "not_applicable"
    assert result.pr_review_state == result.ci_triage_state == "not_applicable"
    for specialist in specialists:
        specialist.assert_not_awaited()


def test_non_failed_completion_carries_conclusion_but_does_not_run_triage(specialists):
    result = run(ci_event(conclusion="cancelled"), run(pr_event()))
    assert result.status == "complete"  # Analysis coverage only, not a CI pass.
    assert result.workflow_conclusion == "cancelled" and result.ci_triage_state == "not_applicable"
    assert result.ci_triage is None
    specialists[1].assert_not_awaited()


@pytest.mark.parametrize("event", [
    pr_event(pr_number=0), pr_event(head_sha="short"), pr_event().model_copy(update={"repo": "owner/.."}),
    pr_event().model_copy(update={"pr_event": None}), pr_event().model_copy(update={"installation_id": 0}),
    pr_event().model_copy(update={"workflow_event": ci_event().workflow_event}),
    ci_event(run_attempt=0), ci_event(run_id=0), ci_event(pr_number=0), ci_event(status="queued"),
    ci_event(conclusion=None), pr_event().model_copy(update={"delivery_id": " "}),
])
def test_invalid_events_do_not_invoke_specialists(event, specialists):
    result = run(event)
    assert result.status == "invalid_input" and result.gaps[0].code == "invalid_event"
    for specialist in specialists:
        specialist.assert_not_awaited()


def test_unlinked_ci_is_triaged_but_not_joined_by_sha_in_either_order(specialists):
    specialists[1].return_value = triage_result(pr_number=None)
    unlinked = run(ci_event(pr_number=None), run(pr_event()))
    assert unlinked.pr_number is None and unlinked.pr_review is None
    assert unlinked.ci_triage == specialists[1].return_value and unlinked.run_attempt == 2
    assert "await_pr_correlation" in unlinked.proposed_follow_ups
    result = run(pr_event(), unlinked)
    assert result.status == "partial" and result.ci_triage_state == "missing"
    assert result.ci_triage is None and result.run_id is None
    assert any(gap.code == "prior_identity_mismatch" for gap in result.gaps)


@pytest.mark.parametrize("overrides", [{"repository": "other/repo"}, {"pr_number": 99}, {"head_sha": "b" * 40}])
def test_prior_context_requires_all_identity_fields(overrides, specialists):
    prior = run(ci_event()).model_copy(update=overrides)
    result = run(pr_event(), prior)
    assert result.status == "partial" and result.ci_triage is None
    assert any(gap.code == "prior_identity_mismatch" for gap in result.gaps)


def test_case_insensitive_correlation_retains_event_identity(specialists):
    prior = run(pr_event())
    event = ci_event(head_sha=SHA.upper()).model_copy(update={"repo": "EXAMPLE/Repo"})
    result = run(event, prior)
    assert result.status == "complete"
    assert (result.repository, result.head_sha) == (event.repo, SHA)


def test_exception_survives_into_later_delivery_without_exposing_message(specialists):
    specialists[0].side_effect = RuntimeError("secret provider response")
    first = run(pr_event())
    assert first.status == "failed" and first.pr_review_state == "failed"
    result = run(ci_event(), first)
    assert result.status == "partial" and result.pr_review_state == "failed"
    assert result.pr_review is None and "secret provider response" not in result.model_dump_json()
    assert any(gap.code == "specialist_exception" for gap in result.gaps)
    specialists[0].assert_awaited_once()


@pytest.mark.parametrize(("draft", "expected"), [
    (review_result(status="stale_sha", current_sha="b" * 40), "stale"),
    (review_result(status="incomplete"), "incomplete"),
    (review_result(status="model_error"), "failed"),
    (review_result(current_sha=None), "incomplete"),
    (review_result(reviewed_sha="b" * 40), "stale"),
])
def test_review_status_does_not_turn_into_approval(draft, expected, specialists):
    specialists[0].return_value = draft
    result = run(pr_event(), run(ci_event()))
    assert result.pr_review_state == expected and result.status != "complete"
    if draft.reviewed_sha != SHA:
        assert result.pr_review is None


@pytest.mark.parametrize(("count", "files", "skipped", "expected"), [
    (1, ["src/app.py"], [], "complete"),
    (None, ["src/app.py"], [], "incomplete"),
    (None, [], [], "incomplete"),
    (1, ["src/app.py"], [{"file": "image.png", "reason": "binary"}], "incomplete"),
    (2, ["src/app.py"], [], "incomplete"),
    (1, ["src/app.py", "src/other.py"], [], "incomplete"),
    (2, ["src/app.py", "src/app.py"], [], "incomplete"),
    (1, [], [], "incomplete"),
    (0, [], [], "complete"),
])
def test_review_completeness_requires_known_consistent_coverage(count, files, skipped, expected, specialists):
    specialists[0].return_value = review_result(
        expected_file_count=count, reviewed_files=files, skipped_files=skipped,
    )
    review = run(pr_event())
    combined = run(ci_event(), review)
    assert review.pr_review_state == combined.pr_review_state == expected
    assert (combined.status == "complete") == (expected == "complete")
    assert any(gap.code == "incomplete_coverage" for gap in combined.gaps) == (expected == "incomplete")


@pytest.mark.parametrize(("overrides", "expected"), [
    (dict(status="partial", coverage=TriageCoverage(job_enumeration_incomplete=True)), "incomplete"),
    (dict(status="insufficient_evidence", diagnoses=[]), "incomplete"),
    (dict(status="github_error", diagnoses=[]), "failed"),
    (dict(status="not_applicable", diagnoses=[]), "not_applicable"),
    (dict(run_attempt=1), "stale"),
    (dict(run_id=1), "stale"),
])
def test_triage_coverage_failure_and_wrong_workflow_identity(overrides, expected, specialists):
    specialists[1].return_value = triage_result(**overrides)
    prior = run(pr_event())
    result = run(ci_event(), prior)
    assert result.status != "complete" and result.ci_triage_state == expected
    assert (result.run_id, result.run_attempt) == (12, 2)
    assert (result.ci_triage is None) == (expected == "stale")
    assert run(pr_event(), result).status != "complete"


def test_new_attempt_does_not_use_prior_diagnosis_if_triage_fails(specialists):
    prior = run(ci_event())
    specialists[1].side_effect = TimeoutError()
    result = run(ci_event(run_attempt=3), prior)
    assert result.run_attempt == 3 and result.ci_triage is None and result.status == "failed"


@pytest.mark.parametrize("pr_first", [True, False])
def test_older_attempt_is_skipped_and_newer_evidence_is_retained(pr_first, specialists):
    review, triage = specialists
    newer = ci_event()
    prior = run(newer, run(pr_event()) if pr_first else None)
    older = ci_event(run_attempt=1).model_copy(update={"delivery_id": "old-ci"})
    result = run(older, prior)
    assert result.delivery_id == "old-ci"
    assert result.status == result.ci_triage_state == "stale"
    assert (result.run_id, result.run_attempt, result.workflow_conclusion) == (12, 2, "failure")
    assert result.ci_triage == prior.ci_triage == triage.return_value
    assert any(gap.code == "older_attempt" for gap in result.gaps)
    triage.assert_awaited_once_with(newer)
    if not pr_first:
        review.assert_not_awaited()
        combined = run(pr_event(), result)
        assert combined.status == "complete" and combined.ci_triage == prior.ci_triage
        assert combined.run_attempt == 2 and combined.gaps == ()
        triage.assert_awaited_once_with(newer)


def test_old_nonfailed_completion_does_not_replace_newer_failure(specialists):
    prior = run(ci_event())
    result = run(ci_event(run_attempt=1, conclusion="success"), prior)
    assert result.status == "stale" and result.workflow_conclusion == "failure"
    assert result.run_attempt == 2 and result.ci_triage == prior.ci_triage
    specialists[1].assert_awaited_once_with(ci_event())


@pytest.mark.parametrize(("old_attempt", "incoming"), [
    (1, ci_event(run_attempt=2)),
    (2, ci_event(run_attempt=2)),
    (2, ci_event(run_attempt=1, run_id=13)),
    (2, ci_event(run_attempt=1, head_sha="b" * 40)),
    (2, ci_event(run_attempt=1, pr_number=10)),
    (2, ci_event(run_attempt=1).model_copy(update={"repo": "other/repo"})),
])
def test_attempt_is_not_suppressed_without_newer_matching_context(old_attempt, incoming, specialists):
    triage = specialists[1]
    triage.return_value = triage_result(run_attempt=old_attempt)
    first = ci_event(run_attempt=old_attempt)
    prior = run(first)
    workflow = incoming.workflow_event
    triage.return_value = triage_result(repository=incoming.repo, pr_number=workflow.pr_number,
                                        head_sha=workflow.head_sha, run_id=workflow.run_id,
                                        run_attempt=workflow.run_attempt)
    result = run(incoming, prior)
    assert triage.await_count == 2
    triage.assert_awaited_with(incoming)
    assert (result.run_id, result.run_attempt) == (workflow.run_id, workflow.run_attempt)
    assert result.ci_triage == triage.return_value and result.ci_triage_state == "complete"
    assert all(gap.code != "older_attempt" for gap in result.gaps)


def test_untyped_result_is_not_accepted(specialists):
    specialists[0].return_value = review_result().model_dump()
    result = run(pr_event())
    assert result.pr_review is None and result.status == "failed"
    assert any(gap.code == "invalid_result" for gap in result.gaps)


def test_task_cancellation_is_not_reported_as_a_specialist_failure(specialists):
    specialists[0].side_effect = asyncio.CancelledError()
    with pytest.raises(NodeCancelledError) as error:
        run(pr_event())
    assert isinstance(error.value.__cause__, asyncio.CancelledError)