"""Deterministic, read-only coordination of Shipyard's specialist graphs."""

import re
from collections.abc import Awaitable, Callable
from typing import Literal, NotRequired, TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, ConfigDict, ValidationError

from agents.CI_Triage_Agent import CiTriageResult, triage_ci
from agents.PR_Review_Agent import PrReviewResult, code_review
from service.main import PR_ACTIONS, GitHubEvent


SpecialistState = Literal["complete", "missing", "incomplete", "failed", "stale", "not_applicable"]
OrchestrationStatus = Literal["complete", "partial", "incomplete", "failed", "stale", "not_applicable", "invalid_input"]
GapCode = Literal[
    "invalid_event", "unlinked_workflow", "prior_identity_mismatch", "older_attempt", "missing_result",
    "specialist_exception", "invalid_result", "result_identity_mismatch", "incomplete_coverage",
    "specialist_error", "stale_sha", "unexpected_not_applicable",
]
FollowUp = Literal["await_pr_correlation", "await_counterpart", "review_analysis_gaps"]
Route = Literal["run_pr_review", "run_ci_triage", "no_specialist"]


class SupervisorGap(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    scope: Literal["event", "correlation", "pr_review", "ci_triage"]
    code: GapCode


class SupervisorResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    delivery_id: str
    repository: str
    pr_number: int | None = None
    head_sha: str | None = None
    run_id: int | None = None
    run_attempt: int | None = None
    workflow_conclusion: str | None = None
    pr_review: PrReviewResult | None = None
    ci_triage: CiTriageResult | None = None
    pr_review_state: SpecialistState
    ci_triage_state: SpecialistState
    status: OrchestrationStatus
    gaps: tuple[SupervisorGap, ...] = ()
    summary: str
    proposed_follow_ups: tuple[FollowUp, ...] = ()


class SupervisorInput(TypedDict):
    event: GitHubEvent
    prior: NotRequired[SupervisorResult | None]


class SupervisorOutput(TypedDict):
    result: SupervisorResult


class SupervisorState(SupervisorInput, SupervisorOutput, total=False):
    route: Route
    invalid: bool
    unsupported: bool
    matched_prior: SupervisorResult | None
    gaps: tuple[SupervisorGap, ...]
    older_attempt: bool
    pr_review: PrReviewResult
    ci_triage: CiTriageResult


def _same(left: str | None, right: str | None) -> bool:
    return left is not None and right is not None and left.casefold() == right.casefold()


def _positive(value: object) -> bool:
    return type(value) is int and value > 0


def build_supervisor_graph(
    *,
    reviewer: Callable[[GitHubEvent], Awaitable[PrReviewResult]] | None = None,
    triager: Callable[[GitHubEvent], Awaitable[CiTriageResult]] | None = None,
):
    review = code_review if reviewer is None else reviewer
    triage = triage_ci if triager is None else triager

    def validate_event(state: SupervisorState) -> dict:
        event = state["event"]
        pr, workflow = event.pr_event, event.workflow_event
        invalid = {"invalid": True, "route": "no_specialist", "gaps": (
            SupervisorGap(scope="event", code="invalid_event"),
        )}
        if (not event.delivery_id.strip() or not _positive(event.installation_id)
                or not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", event.repo)
                or event.repo.split("/")[1] in {".", ".."}):
            return invalid
        unsupported = {"unsupported": True, "route": "no_specialist"}
        if event.kind == "pull_request":
            if (pr is None or workflow is not None or not _positive(pr.pr_number)
                    or not re.fullmatch(r"[0-9a-fA-F]{40}", pr.head_sha) or not pr.action.strip()):
                return invalid
            return {"route": "run_pr_review"} if pr.action in PR_ACTIONS else unsupported
        if event.kind == "workflow_run":
            if (workflow is None or pr is not None or not _positive(workflow.run_id)
                    or not _positive(workflow.run_attempt) or not re.fullmatch(r"[0-9a-fA-F]{40}", workflow.head_sha)
                    or (workflow.pr_number is not None and not _positive(workflow.pr_number))
                    or not workflow.action.strip() or not workflow.status.strip()):
                return invalid
            if workflow.action != "completed":
                return unsupported
            if workflow.status != "completed" or not (workflow.conclusion or "").strip():
                return invalid
            return {"route": "run_ci_triage" if workflow.conclusion == "failure" else "no_specialist"}
        return invalid if pr is not None or workflow is not None else unsupported

    def establish_correlation(state: SupervisorState) -> dict:
        if state.get("invalid") or state.get("unsupported"):
            return {}
        event, prior = state["event"], state.get("prior")
        payload = event.pr_event or event.workflow_event
        number, sha = payload.pr_number, payload.head_sha
        gaps = []
        matched = None
        if number is None:
            gaps.append(SupervisorGap(scope="correlation", code="unlinked_workflow"))
        elif prior is not None:
            if prior.pr_number == number and _same(prior.repository, event.repo) and _same(prior.head_sha, sha):
                matched = prior
            else:
                gaps.append(SupervisorGap(scope="correlation", code="prior_identity_mismatch"))
        workflow = event.workflow_event
        older_attempt = bool(workflow and matched and matched.run_id == workflow.run_id
                             and _positive(matched.run_attempt) and workflow.run_attempt < matched.run_attempt)
        if older_attempt:
            gaps.append(SupervisorGap(scope="ci_triage", code="older_attempt"))
            return {"matched_prior": matched, "gaps": tuple(gaps), "older_attempt": True, "route": "no_specialist"}
        return {"matched_prior": matched, "gaps": tuple(gaps)}

    async def run_pr_review(state: SupervisorState) -> dict:
        return await invoke(review, PrReviewResult, "pr_review", state)

    async def run_ci_triage(state: SupervisorState) -> dict:
        return await invoke(triage, CiTriageResult, "ci_triage", state)

    async def invoke(specialist, result_type, scope, state: SupervisorState) -> dict:
        try:
            result = await specialist(state["event"])
        except Exception:
            code: GapCode = "specialist_exception"
        else:
            try:
                if isinstance(result, result_type):
                    return {scope: result_type.model_validate(result.model_dump(), strict=True)}
            except ValidationError:
                pass
            code = "invalid_result"
        return {"gaps": (*state.get("gaps", ()), SupervisorGap(scope=scope, code=code))}

    def validate_and_combine(state: SupervisorState) -> dict:
        event = state["event"]
        gaps = list(state.get("gaps", ()))
        prior = state.get("matched_prior")
        pr, workflow = event.pr_event, event.workflow_event
        eligible = not (state.get("invalid") or state.get("unsupported"))
        payload = (pr or workflow) if not state.get("invalid") else None
        number = payload.pr_number if payload else None
        sha = payload.head_sha.lower() if payload else None
        older_attempt = state.get("older_attempt", False)
        run_id = attempt = conclusion = None
        if prior is not None and (pr is not None or older_attempt):
            run_id, attempt, conclusion = prior.run_id, prior.run_attempt, prior.workflow_conclusion
        elif workflow is not None and not state.get("invalid"):
            run_id, attempt, conclusion = workflow.run_id, workflow.run_attempt, workflow.conclusion
        # Reuse the counterpart, or retain the newer CI context for an outdated delivery.
        review_result = state.get("pr_review") if pr else prior.pr_review if prior else None
        triage_result = state.get("ci_triage") if workflow and not older_attempt else prior.ci_triage if prior else None

        def gap(scope, code: GapCode) -> None:
            gaps.append(SupervisorGap(scope=scope, code=code))

        pr_state: SpecialistState = "not_applicable"
        ci_state: SpecialistState = "not_applicable"
        if eligible:
            pr_state = "missing"
            if review_result is not None:
                if (not _same(review_result.repository, event.repo) or review_result.pr_number != number
                        or not _same(review_result.expected_sha, sha)
                        or (review_result.reviewed_sha is not None and not _same(review_result.reviewed_sha, sha))):
                    review_result, pr_state = None, "stale"
                    gap("pr_review", "result_identity_mismatch")
                elif (review_result.status == "stale_sha" or (review_result.current_sha is not None
                        and not _same(review_result.current_sha, sha))):
                    pr_state = "stale"
                    gap("pr_review", "stale_sha")
                elif review_result.status in {"invalid_input", "github_error", "model_error"}:
                    pr_state = "failed"
                    gap("pr_review", "specialist_error")
                elif (review_result.status == "complete" and _same(review_result.reviewed_sha, sha)
                        and _same(review_result.current_sha, sha) and not review_result.skipped_files
                        and review_result.expected_file_count is not None
                        and len(set(review_result.reviewed_files)) == len(review_result.reviewed_files)
                        == review_result.expected_file_count):
                    pr_state = "complete"
                else:
                    pr_state = "incomplete"
                    gap("pr_review", "incomplete_coverage")
            elif pr and any(item.scope == "pr_review" for item in gaps):
                pr_state = "failed"
            elif prior and prior.pr_review_state in {"failed", "stale", "incomplete"}:
                pr_state = prior.pr_review_state
                gaps.extend(item for item in prior.gaps if item.scope == "pr_review")
            else:
                gap("pr_review", "missing_result")

            if triage_result is not None and (
                not _same(triage_result.repository, event.repo) or not _same(triage_result.head_sha, sha)
                or triage_result.pr_number != number or not _positive(run_id) or not _positive(attempt)
                or triage_result.run_id != run_id or triage_result.run_attempt != attempt or conclusion != "failure"
            ):
                triage_result, ci_state = None, "stale"
                gap("ci_triage", "result_identity_mismatch")
            elif older_attempt:
                ci_state = "stale"
            elif (pr and prior and prior.ci_triage_state == "stale" and not (
                triage_result is not None and any(item.code == "older_attempt" for item in prior.gaps)
            )):
                # An older delivery is stale, but its retained newer evidence can be assessed on a PR delivery.
                ci_state = "stale"
                gaps.extend(item for item in prior.gaps if item.scope == "ci_triage")
            elif triage_result is not None:
                if triage_result.status == "complete" and triage_result.diagnoses and not (
                    triage_result.coverage.gaps or triage_result.coverage.job_enumeration_incomplete
                ):
                    ci_state = "complete"
                elif triage_result.status in {"invalid_input", "github_error", "model_error"}:
                    ci_state = "failed"
                    gap("ci_triage", "specialist_error")
                elif triage_result.status == "not_applicable":
                    ci_state = "not_applicable"
                    gap("ci_triage", "unexpected_not_applicable")
                else:
                    ci_state = "incomplete"
                    gap("ci_triage", "incomplete_coverage")
            elif workflow and any(item.scope == "ci_triage" for item in gaps):
                ci_state = "failed"
            elif pr and prior and prior.ci_triage_state in {"failed", "incomplete"}:
                ci_state = prior.ci_triage_state
                gaps.extend(item for item in prior.gaps if item.scope == "ci_triage")
            elif conclusion is None or conclusion == "failure":
                ci_state = "missing"
                gap("ci_triage", "missing_result")

        statuses = {pr_state, ci_state}
        has_available_analysis = (
            "complete" in statuses
            or (pr_state == "incomplete" and review_result is not None)
            or (ci_state == "incomplete" and triage_result is not None and bool(triage_result.diagnoses))
        )
        status: OrchestrationStatus
        if state.get("invalid"):
            status = "invalid_input"
        elif not eligible:
            status = "not_applicable"
        elif not gaps and statuses <= {"complete", "not_applicable"}:
            status = "complete"
        elif "stale" in statuses:
            status = "stale"
        elif has_available_analysis:
            status = "partial"
        else:
            status = "failed" if "failed" in statuses else "incomplete"

        follow_ups: list[FollowUp] = []
        if any(item.code == "unlinked_workflow" for item in gaps):
            follow_ups.append("await_pr_correlation")
        if "missing" in statuses:
            follow_ups.append("await_counterpart")
        if any(item.code not in {"missing_result", "unlinked_workflow"} for item in gaps):
            follow_ups.append("review_analysis_gaps")
        summary = f"PR Review: {pr_state}; CI Triage: {ci_state}."
        if older_attempt:
            summary += f" Ignored incoming workflow attempt {workflow.run_attempt}; retained attempt {attempt}."
        if review_result is not None:
            summary += f" Review findings: {len(review_result.findings)}."
        if triage_result is not None:
            summary += f" CI diagnoses: {len(triage_result.diagnoses)}."
        return {"result": SupervisorResult(
            delivery_id=event.delivery_id, repository=event.repo, pr_number=number, head_sha=sha,
            run_id=run_id, run_attempt=attempt, workflow_conclusion=conclusion,
            pr_review=review_result, ci_triage=triage_result, pr_review_state=pr_state, ci_triage_state=ci_state,
            status=status, gaps=tuple(gaps), summary=summary, proposed_follow_ups=tuple(follow_ups),
        )}

    graph = StateGraph(SupervisorState, input_schema=SupervisorInput, output_schema=SupervisorOutput)
    graph.add_node(validate_event)
    graph.add_node(establish_correlation)
    graph.add_node(run_pr_review)
    graph.add_node(run_ci_triage)
    graph.add_node(validate_and_combine)
    graph.add_edge(START, "validate_event")
    graph.add_edge("validate_event", "establish_correlation")
    graph.add_conditional_edges("establish_correlation", lambda state: state["route"], {
        "run_pr_review": "run_pr_review", "run_ci_triage": "run_ci_triage", "no_specialist": "validate_and_combine",
    })
    graph.add_edge("run_pr_review", "validate_and_combine")
    graph.add_edge("run_ci_triage", "validate_and_combine")
    graph.add_edge("validate_and_combine", END)
    return graph.compile()


async def coordinate(event: GitHubEvent, *, prior: SupervisorResult | None = None) -> SupervisorResult:
    return (await build_supervisor_graph().ainvoke({"event": event, "prior": prior}))["result"]