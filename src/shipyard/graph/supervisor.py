"""Shipyard supervisor: a LangGraph state graph that routes one GitHub event end to end.

Routing, policy and execution are plain code. LLMs are used only inside the review and triage agents, and their
output only ever becomes a ProposedAction that the policy engine must approve.

Human approval lives inside this graph: when a merge needs a person, the `human_approval` node calls LangGraph's
`interrupt()`. The graph is saved by a SQLite checkpointer and stops. Later (even after a server restart) the
dashboard resumes it with `Command(resume=...)`. Each event is one graph "thread" identified by its delivery id.
"""

import json
import operator
import time
from typing import Annotated, Any, Awaitable, Callable, TypedDict

import aiosqlite
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from shipyard import config
from shipyard.audit import store
from shipyard.events import queue
from shipyard.graph import proposals
from shipyard.agents.ci_triage import triage_ci
from shipyard.agents.pr_review import code_review
from shipyard.events import GitHubEvent, PREvent
from shipyard.actions.executor import Executor
from shipyard.graph.facts import build_facts
from shipyard.github.reader import GitHubReader
from shipyard.policy import ProposedAction, load_policy, mask, pr_injection_report


def render_summary(repo: str, pr_number: int, sha: str, notes: list[str]) -> str:
    """Render the single per-PR summary comment (edited in place as events arrive)."""
    state = store.get_state(repo, pr_number, sha) or {}
    lines = [f"### Shipyard status for `{sha[:7]}`", ""]
    verdict = state.get("review_verdict")
    lines.append(f"- Review: **{verdict or 'pending'}**" + (" (prompt injection suspected)" if state.get("injection") else ""))
    lines.append(f"- CI: **{state.get('ci_conclusion') or 'unknown'}**")
    triage = json.loads(state["triage"]) if state.get("triage") else None
    if triage and triage.get("diagnoses"):
        top = max(triage["diagnoses"], key=lambda item: item.get("confidence", 0))
        lines.append(f"- CI diagnosis: **{top['category']}** ({top.get('confidence', 0):.2f}) - {top['root_cause']}")
    pending = [a for a in store.list_approvals("pending") if a["repository"].lower() == repo.lower()
               and a["pr_number"] == pr_number and a["head_sha"] == sha]
    if pending:
        lines.append("- Merge: **waiting for human approval** in the Shipyard dashboard")
    lines.extend(f"- {note}" for note in notes)
    return mask("\n".join(lines))


class State(TypedDict, total=False):
    """LangGraph state passed between supervisor nodes (and saved by the checkpointer)."""

    event: GitHubEvent
    route: str
    policy: Any
    pr: dict
    pr_number: int
    head: str
    files: list
    files_complete: bool
    ci: tuple
    pending_approval: dict  # set by the merge node when a human must decide
    outcomes: Annotated[list[dict], operator.add]  # one record per executed or blocked action
    notes: Annotated[list[str], operator.add]  # lines for the summary comment


def skip_paths(policy) -> list[str]:
    """Files the policy says the reviewer should not read (for example big test fixtures)."""
    return policy.review.skip_paths if policy else []


async def _default_review(event, ci_context=None, skip_paths=()):
    """Call the PR Review agent."""
    return await code_review(event, ci_context, skip_paths=skip_paths)


async def _default_triage(event, context=None):
    """Call the CI Triage agent."""
    return await triage_ci(event, context)


def build_supervisor(*, checkpointer, reader=None, executor_factory: Callable | None = None, review_fn=None,
                     triage_fn=None, dry_run: bool | None = None):
    """Build the supervisor graph: load -> (review | triage | ci_ok) -> merge -> [human_approval] -> summary."""
    review_fn = review_fn or _default_review
    triage_fn = triage_fn or _default_triage
    dry = config.dry_run_default() if dry_run is None else dry_run

    def ident(state: State) -> tuple[GitHubEvent, str, int | None]:
        """Return (event, repo, PR number) from the state."""
        event = state["event"]
        return event, event.repo, state.get("pr_number")

    async def traced(state: State, agent: str, role: str, call: Awaitable):
        """Await an agent call and audit it (model, latency, status)."""
        event, repo, pr = ident(state)
        started = time.monotonic()
        status, output = "error", None
        try:
            result = await call
            status, output = getattr(result, "status", "ok"), result.model_dump()
            return result
        finally:
            store.record_agent_run(delivery_id=event.delivery_id, repository=repo, pr_number=pr,
                                   head_sha=state.get("head"), agent=agent, model=config.model_for(role),
                                   latency_ms=int((time.monotonic() - started) * 1000), status=status, output=output)

    async def run_actions(state: State, actions: list[ProposedAction], facts, policy) -> list[dict]:
        """Send proposed actions through the executor (the only writer) and return what happened to each."""
        event, repo, pr = ident(state)
        executor = executor_factory(event, pr) if executor_factory else Executor(
            repo=repo, pr_number=pr, installation_id=event.installation_id, reader=active_reader(event),
            delivery_id=event.delivery_id, dry_run=dry)
        return [await executor.run(action, facts, policy) for action in actions]

    readers: dict[int, Any] = {}

    def active_reader(event: GitHubEvent):
        """Return the injected reader or one cached per installation."""
        if reader is not None:
            return reader
        return readers.setdefault(event.installation_id, GitHubReader(event.installation_id))

    async def load(state: State) -> dict:
        """Node: resolve the PR and gather head SHA, files, CI status and policy."""
        event = state["event"]
        rd = active_reader(event)
        out: dict = {}
        workflow, pr_event = event.workflow_event, event.pr_event
        number = pr_event.pr_number if pr_event else workflow.pr_number
        if number is None and workflow:
            number = await rd.pr_for_sha(event.repo, workflow.head_sha)
        if number is None:
            return out | {"route": "unlinked"}
        pr = await rd.pull_request(event.repo, number)
        head = pr["head"]["sha"].lower()
        # Correlate by repo + PR + head SHA: a CI run for an old commit must never act on the newer commit.
        if pr_event and pr_event.head_sha != head:
            return out | {"route": "stale", "pr_number": number, "head": head}
        if workflow and workflow.head_sha != head:
            return out | {"route": "stale", "pr_number": number, "head": head}
        files, complete = await rd.changed_files(event.repo, number, pr.get("changed_files"))
        ci = await rd.ci_status(event.repo, head)
        policy = await load_policy(rd, event.repo)
        route = "review" if pr_event else ("triage" if workflow.conclusion == "failure" else
                                           "ci_ok" if workflow.conclusion == "success" else "ignore")
        return out | {"route": route, "pr": pr, "pr_number": number, "head": head, "files": files,
                      "files_complete": complete, "ci": ci, "policy": policy}

    def pick(state: State) -> str:
        """Router: choose the agent node for this event type."""
        return state["route"] if state["route"] in {"review", "triage", "ci_ok"} else "done"

    async def facts_for(state: State, **extra):
        """Build trusted facts for the PR, optionally overriding some values."""
        event, repo, pr = ident(state)
        facts = await build_facts(active_reader(event), repo, pr, pr=state["pr"], files=state["files"],
                                  files_complete=state["files_complete"], ci=state["ci"])
        return facts.model_copy(update=extra)

    async def review(state: State) -> dict:
        """Node: run the PR Review agent and propose review actions."""
        event, repo, pr = ident(state)
        rd, head, policy = active_reader(event), state["head"], state.get("policy")
        # A new commit invalidates older reviews and pending approvals for this PR.
        store.mark_stale(repo, pr, head)
        result = await traced(state, "pr_review", "pr_review", review_fn(event, skip_paths=skip_paths(policy)))
        if result.status == "stale_sha" or result.reviewed_sha not in (None, head):
            return {"notes": ["Review skipped: the PR head changed while reviewing."]}
        # Injection is also checked here in plain code, so it does not depend on what the model reported.
        commits = await rd.commit_messages(repo, pr)
        phrases = pr_injection_report(state["pr"].get("title", ""), state["pr"].get("body"), commits,
                                      (f.patch or "" for f in state["files"]))
        injection = result.injection_suspected or bool(phrases)
        # An incomplete review stores no verdict, so a merge can never rest on partial coverage.
        verdict = result.recommendation if result.status == "complete" and result.recommendation != "none" else None
        store.save_review(repo, pr, head, verdict=verdict, review=result.model_dump(), injection=injection,
                          phrases=phrases, title=state["pr"].get("title"))
        facts = await facts_for(state, review_verdict=verdict)
        limit = policy.review.max_inline_comments if policy else 10
        outcomes = await run_actions(
            state, proposals.review_actions(result, head, injection=injection, max_inline=limit), facts, policy)
        notes = []
        if result.status != "complete":
            notes.append(f"Review coverage incomplete ({result.status}); merge is not possible.")
        return {"outcomes": outcomes, "notes": notes}

    async def triage(state: State) -> dict:
        """Node: run CI Triage, propose actions and hand off code bugs to the reviewer."""
        event, repo, pr = ident(state)
        workflow, head, policy = event.workflow_event, state["head"], state.get("policy")
        context = {"pr_changed_files": [{"path": f.path, "additions": f.additions, "deletions": f.deletions}
                                        for f in state["files"][:40]]}
        result = await traced(state, "ci_triage", "ci_triage", triage_fn(event, context))
        store.save_ci(repo, pr, head, conclusion="failure", run_id=workflow.run_id, attempt=workflow.run_attempt,
                      triage=result.model_dump())
        facts = await facts_for(state, ci_conclusion="failure", ci_sha=head, run_attempt=workflow.run_attempt,
                                rerun_count=store.rerun_count(repo, workflow.run_id))
        minimum = policy.ci_triage.min_confidence_to_act if policy else 0.6
        outcomes = await run_actions(state, proposals.triage_actions(
            result, min_confidence=minimum, run_id=workflow.run_id, run_attempt=workflow.run_attempt), facts, policy)
        top = max(result.diagnoses, key=lambda d: d.confidence, default=None)
        if top and top.category == "code_bug" and top.confidence >= minimum:
            outcomes += await handoff(state, top)
        return {"outcomes": outcomes}

    async def handoff(state: State, diagnosis) -> list[dict]:
        """C1: the failure points at a changed file, so ask the reviewer to look at it with that context."""
        event, repo, pr = ident(state)
        pr_data, head, policy = state["pr"], state["head"], state.get("policy")
        review_event = GitHubEvent(delivery_id=event.delivery_id, kind="pull_request", repo=repo,
                                   installation_id=event.installation_id,
                                   pr_event=PREvent(action="synchronize", pr_number=pr, head_sha=head,
                                                    title=pr_data.get("title", ""), author=""))
        ctx = {"category": diagnosis.category, "root_cause": diagnosis.root_cause, "file": diagnosis.suspected_file,
               "line": diagnosis.suspected_line, "failing_job": diagnosis.failing_job,
               "failing_step": diagnosis.failing_step}
        # The handoff review is COMMENT-only (see proposals.ci_review_addendum); it can never approve or merge.
        result = await traced(state, "pr_review_handoff", "pr_review",
                              review_fn(review_event, ctx, skip_paths=skip_paths(policy)))
        if result.status in {"complete", "incomplete"} and result.reviewed_sha == head:
            limit = policy.review.max_inline_comments if policy else 10
            facts = await facts_for(state, review_verdict=result.recommendation)
            return await run_actions(state, [proposals.ci_review_addendum(result, head, diagnosis, limit)], facts, policy)
        return []

    async def ci_ok(state: State) -> dict:
        """Node: record a successful CI run."""
        event, repo, pr = ident(state)
        workflow, head = event.workflow_event, state["head"]
        before = store.get_state(repo, pr, head) or {}
        store.save_ci(repo, pr, head, conclusion=state["ci"][0], run_id=workflow.run_id, attempt=workflow.run_attempt)
        if workflow.run_attempt > 1 and '"flaky_test"' in (before.get("triage") or ""):
            return {"notes": ["Confirmed flaky: CI passed after one automatic re-run."]}
        return {}

    async def merge(state: State) -> dict:
        """Node: propose a merge when a review exists and CI is finished."""
        event, repo, pr = ident(state)
        head, policy = state["head"], state.get("policy")
        record = store.get_state(repo, pr, head) or {}
        ci = state["ci"][0]
        # Review and CI can arrive in either order; the merge is proposed once both exist for this head SHA.
        # The policy engine still has the final say (it blocks when CI is red).
        if not (record.get("review_verdict") and ci not in (None, "pending")):
            return {}
        facts = await facts_for(state)
        method = policy.merge.method if policy else "squash"
        outcomes = await run_actions(state, [proposals.merge_action(head, method)], facts, policy)
        update: dict = {"outcomes": outcomes}
        waiting = next((o for o in outcomes if o["status"] == "pending_approval"), None)
        # Only the run that created the approval request waits for it; a later event for the same commit just reports.
        if waiting and (store.get_approval(waiting["approval_id"]) or {}).get("delivery_id") == event.delivery_id:
            update["pending_approval"] = waiting
        return update

    def needs_human(state: State) -> str:
        """Router after merge: pause for a human only when the policy asked for approval."""
        return "human_approval" if state.get("pending_approval") else "summary"

    async def human_approval(state: State) -> dict:
        """Node: pause the graph (interrupt) until a human approves or rejects, then merge or stop."""
        pending = state["pending_approval"]
        # Nothing before this line may have side effects: LangGraph runs this node again from the top on resume.
        answer = interrupt({"approval_id": pending["approval_id"], "rule_id": pending["rule_id"], "sha": state["head"]})
        by = answer.get("by", "unknown")
        if not answer.get("approved"):
            return {"outcomes": [{"action": "merge", "decision": "REJECTED", "rule_id": pending["rule_id"],
                                  "status": "rejected"}], "notes": [f"Merge rejected by {by}."]}
        event, repo, pr = ident(state)
        rd = active_reader(event)
        # Fresh facts and policy from GitHub, not the ones from when approval was requested: the PR may have changed.
        policy = await load_policy(rd, repo)
        facts = await build_facts(rd, repo, pr)
        if facts.head_sha != state["head"]:
            return {"outcomes": [{"action": "merge", "decision": "BLOCK", "rule_id": "APPROVAL-STALE",
                                  "status": "stale"}], "notes": ["Approval ignored: the PR head changed."]}
        # Only this node sets human_approved. The policy still re-checks CI, SHA, verdict and protected paths.
        facts = facts.model_copy(update={"human_approved": True})
        action = ProposedAction.model_validate(json.loads(store.get_approval(pending["approval_id"])["action"]))
        action = action.model_copy(update={"source": "human", "params": {**action.params, "approved_by": by}})
        return {"outcomes": await run_actions(state, [action], facts, policy), "notes": [f"Approved by {by}."]}

    async def summary(state: State) -> dict:
        """Node: update the single summary comment in place."""
        event, repo, pr = ident(state)
        head = state["head"]
        notes = list(state.get("notes", []))
        merges = [o for o in state.get("outcomes", []) if o["action"] == "merge"]
        if merges:
            last = merges[-1]
            notes.append(f"Merge: {last['decision']} ({last['rule_id']}), {last['status']}.")
        body = render_summary(repo, pr, head, notes)
        facts = await facts_for(state)
        outcomes = await run_actions(state, [ProposedAction(type="update_summary_comment", source="supervisor",
                                                            params={"body": body})], facts, state.get("policy"))
        return {"outcomes": outcomes}

    graph = StateGraph(State)
    for name, fn in [("load", load), ("review", review), ("triage", triage), ("ci_ok", ci_ok), ("merge", merge),
                     ("human_approval", human_approval), ("summary", summary)]:
        graph.add_node(name, fn)
    graph.add_edge(START, "load")
    graph.add_conditional_edges("load", pick, {"review": "review", "triage": "triage", "ci_ok": "ci_ok", "done": END})
    for name in ("review", "triage", "ci_ok"):
        graph.add_edge(name, "merge")
    graph.add_conditional_edges("merge", needs_human, {"human_approval": "human_approval", "summary": "summary"})
    graph.add_edge("human_approval", "summary")
    graph.add_edge("summary", END)
    return graph.compile(checkpointer=checkpointer)


# Our own classes that are stored in the graph state; LangGraph must be told it may rebuild them from a checkpoint.
STATE_SERDE = JsonPlusSerializer(allowed_msgpack_modules=[
    ("shipyard.events.normalize", "GitHubEvent"), ("shipyard.policy.models", "ChangedFile"),
    ("shipyard.policy.loader", "Policy")])


def checkpoint_path() -> str:
    """The SQLite file holding paused graphs, next to the main database."""
    return str(queue.DB_PATH.with_name("shipyard_checkpoints.sqlite"))


async def _run_graph(graph_input, delivery_id: str, kwargs: dict) -> dict:
    """Invoke the graph on the thread named after the delivery, using a SQLite checkpointer unless one is injected."""
    kwargs = dict(kwargs)
    saver = kwargs.pop("checkpointer", None)
    run_config = {"recursion_limit": 50, "configurable": {"thread_id": delivery_id}}
    if saver is not None:
        out = await build_supervisor(checkpointer=saver, **kwargs).ainvoke(graph_input, config=run_config)
    else:
        async with aiosqlite.connect(checkpoint_path()) as connection:
            saver = AsyncSqliteSaver(connection, serde=STATE_SERDE)
            out = await build_supervisor(checkpointer=saver, **kwargs).ainvoke(graph_input, config=run_config)
    return {"route": out.get("route"), "pr_number": out.get("pr_number"), "head_sha": out.get("head"),
            "outcomes": out.get("outcomes", []), "notes": [mask(n) for n in out.get("notes", [])],
            "waiting_for_approval": bool(out.get("__interrupt__"))}


async def handle_event(event: GitHubEvent, **kwargs) -> dict:
    """Run one normalized event through the supervisor graph. Used by the webhook worker and the CLI."""
    return await _run_graph({"event": event}, event.delivery_id, kwargs)


async def resume_approval(delivery_id: str, answer: dict, **kwargs) -> dict:
    """Resume a graph paused at human_approval. `answer` is {"approved": bool, "by": str}."""
    return await _run_graph(Command(resume=answer), delivery_id, kwargs)
