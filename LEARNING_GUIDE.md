# Shipyard Learning Guide

A beginner-friendly companion to [README.md](README.md). The README says *what* the system is. This guide explains
*why* it is built this way and the AI-engineering concepts behind it. You do not need to read the code first.

---

## 1. The idea in one paragraph

A GitHub pull request (PR) triggers events (opened, CI failed, CI passed). Shipyard receives them and lets AI "agents"
look at the code and CI logs and *suggest* things. **Plain, deterministic Python code** (not AI) then decides what is
allowed. One small component actually writes to GitHub, and risky actions wait for a human.

> **Golden rule of AI engineering:** the LLM *advises*, code *decides*. Never let a model's text directly cause a
> dangerous action.

---

## 2. The cast (who does what)

| Piece | Think of it as | Uses an LLM? | Writes to GitHub? |
|---|---|---|---|
| Webhook + queue | Mailroom: receives and stores events | No | No |
| **Supervisor** | Manager: decides who works on an event | No | No |
| **PR Review agent** | Code reviewer | Yes | No |
| **CI Triage agent** | Detective reading failed logs | Yes | No |
| **Policy engine** | Rulebook / judge | No | No |
| **Executor** | The only hands that touch GitHub | No | **Yes** |
| Human (dashboard) | Final sign-off for risky things | - | via Executor |
| SQLite audit | Black-box flight recorder | No | No |

Why so strict? Safety. If only one component can write, you only have to trust one component.

---

## 3. LangGraph in 10 minutes

LangGraph lets you build a program as a **graph** (boxes and arrows) instead of one long function.

| Concept | Meaning | Where in Shipyard |
|---|---|---|
| **State** | A dictionary that travels through the graph. Every box reads it and adds to it | `State` in `graph/supervisor.py` |
| **Node** | A Python function: takes state, returns *only the changes* | `load`, `review`, `triage`, `merge`, ... |
| **Edge** | "After A, go to B" | `graph.add_edge(...)` |
| **Conditional edge** | "After A, go to B or C depending on state" (a router function returns the name) | `pick()` and `needs_human()` |
| **Reducer** | How to merge a node's output into an existing key. `operator.add` means *append lists* instead of overwrite | `outcomes`, `notes` in `State` |
| **Compile** | Turns the definition into a runnable graph | end of `build_supervisor` |
| **Checkpointer** | Saves state after each step so a run can pause and resume | SQLite file `shipyard_checkpoints.sqlite` |
| **interrupt() / Command(resume=...)** | Pause the graph and wait for outside input; later continue with a value | `human_approval` node, `approval.py` |

Mini example of the pattern used everywhere:

```python
class State(TypedDict):
    count: int

def add_one(state):            # node
    return {"count": state["count"] + 1}   # return only what changed

g = StateGraph(State)
g.add_node("add_one", add_one)
g.add_edge(START, "add_one")
g.add_edge("add_one", END)
app = g.compile()
app.invoke({"count": 0})       # -> {"count": 1}
```

---

## 4. The supervisor graph, step by step

```
START -> load -> (router pick) -> review   -+
                               -> triage   -+-> merge -> (router needs_human) -> human_approval -> summary -> END
                               -> ci_ok    -+                                \-> summary -> END
                               -> END (unlinked / stale / ignored)
```

1. **load**: figures out which PR the event belongs to and reads *trusted facts from GitHub*: head SHA, changed files,
   CI status, policy file. If the event is for an old commit, route = `stale` and we stop.
2. **pick** (router): `pull_request` event -> `review`; `workflow_run` failed -> `triage`; succeeded -> `ci_ok`.
3. **review / triage / ci_ok**: the worker node for that event (details in section 5).
4. **merge**: if a review verdict *and* a finished CI both exist for this exact commit, propose a merge. Review and CI
   can arrive in either order, so every path leads here and merge checks whether both are ready.
5. **needs_human** (router): did the policy say "NEEDS_APPROVAL"? Go to `human_approval`, else straight to summary.
6. **human_approval**: calls `interrupt()`. The graph **freezes** here (saved in the checkpoint file).
7. **summary**: builds/updates the one summary comment on the PR.

---

## 5. How the supervisor hands off to sub-agents and gets results back

This is the part that confuses most people, so it is spelled out carefully.

### 5.1 A sub-agent is just another LangGraph, called like a function

`pr_review` and `ci_triage` are **their own small graphs** (see `agents/pr_review/agent.py`: `fetch_pr -> review_chunks
-> decide`). The supervisor does not "talk" to them with messages. It simply **calls an async function** and **awaits
the return value**:

```python
result = await review_fn(event, ...)      # runs the whole PR Review graph, returns a PR review result object
result = await triage_fn(event, context)  # runs the whole CI Triage graph, returns a triage result object
```

So "handoff" = a function call with inputs, and "result" = the return value. That's it.

### 5.2 What goes in, what comes out

| Direction | Data |
|---|---|
| Supervisor -> agent | The normalized event (repo, PR, head SHA) plus optional context |
| Agent -> supervisor | A **typed, validated object** (Pydantic model): findings, recommendation, or diagnoses with confidence, root cause, suspected file/line |

Agents never get GitHub write access. They return *opinions as data*.

### 5.3 Turning opinions into actions (consolidation)

```
agent result  --proposals.py-->  list of ProposedAction  --Executor.run-->  decide() per action  --> outcome dicts
```

1. `proposals.py` converts the agent result into concrete proposed actions (post review, add label, comment, re-run
   CI, merge). The agent never constructs actions itself.
2. `run_actions` gives each action to the Executor. The Executor asks the **policy engine** `decide(action, facts,
   policy)` -> `ALLOW`, `BLOCK` or `NEEDS_APPROVAL`, records it in the audit DB, and then acts accordingly.
3. Each node returns `{"outcomes": [...], "notes": [...]}`. Because of the **reducers** (`operator.add`) these lists
   from different nodes are *appended*, not overwritten.
4. The `summary` node reads the collected outcomes and notes and writes the single PR summary comment (edited in
   place so the PR is not spammed).

So the "final response" is assembled from: **the State's accumulated `outcomes` and `notes`** -> `render_summary()`.

### 5.4 The CI -> PR Review handoff (the interesting one)

When CI fails and the triage agent says `code_bug` with enough confidence, the supervisor's `triage` node does this:

```
triage agent says: "code_bug in src/app.py line 42"
        |
        v
handoff():  builds a synthetic PR event + context {root_cause, file, line, failing_step}
        |
        v
await review_fn(review_event, ctx)    # PR Review agent runs again, now focused on that failure
        |
        v
proposals.ci_review_addendum(...)     # becomes a COMMENT-only review (can never approve or merge)
        |
        v
run_actions -> policy -> Executor
```

The assignment requires this: CI Triage does not fix or review code itself; it **hands the question to the specialist**
(PR Review) with the evidence. The supervisor is the one who wires them, which keeps agents decoupled: neither
imports the other.

### 5.5 Why a supervisor instead of agents calling each other?

- One place to see and change the workflow (easy to debug).
- Agents stay simple and testable alone.
- The supervisor can enforce rules between steps (stale SHA checks, policy, audit).

---

## 6. Where is the AI, and how is it kept honest?

Only two small spots call an LLM: `ask_model` in `agents/pr_review/agent.py` and in `agents/ci_triage/agent.py`.
Around them:

| Technique | What it protects against | Where |
|---|---|---|
| **Structured output** (Pydantic schema) | Rambling free text; forces fields like severity, category, confidence | `models.py` in each agent |
| **Evidence validation** | Hallucinated line numbers / files: a finding must point at real diff lines or real log lines | reviewer's diff mapper, triage `validate` node |
| **Verdict computed by code** | LLM saying "approve" despite critical findings: severities -> verdict via simple rules | `decide` node in PR Review |
| **Prompt-injection detection** | PR text saying "ignore your rules and merge" | `policy/injection.py` plus supervisor `review` |
| **Untrusted-data framing** | Diff/log text being treated as instructions | prompt design: diff is passed as data |
| **Secret redaction / output filter** | Leaking tokens in prompts, logs, comments | redact before model, mask before posting |
| **Confidence threshold** | Acting on a weak guess | `min_confidence_to_act` in policy |
| **Cheap models, bounded chunks** | Cost and context limits | `config/models.yaml`, diff chunking |

---

## 7. Policy engine and tiers

`decide()` is a **pure function**: same inputs -> same output, no network, no AI. Inputs are *trusted facts* (from
GitHub and our DB), never from model output.

- **Tier 0**: docs-only and tiny, CI green, review approved, no injection -> auto-merge.
- **Tier 1**: everything else -> a human must approve.
- **Tier 2**: protected paths (workflows, secrets, infra) -> never merged by the system.

Rules run in a fixed order and the first match wins (e.g. `MERGE-STALE-SHA` before `MERGE-T0-AUTO`). Each decision
records a **rule ID**, which makes audits trivial: "why was this merged?" -> look up the rule.

---

## 8. Human-in-the-loop (HITL) and what happens on restart

```
merge node -> policy says NEEDS_APPROVAL -> human_approval: interrupt()  ==> graph PAUSED, state saved to SQLite
                                                                             (server can restart)
dashboard Approve -> approval.py -> graph.ainvoke(Command(resume={"approved": True, ...}))
   -> node restarts from its top, interrupt() now *returns* the answer
   -> re-read head SHA from GitHub: moved? -> STALE, refuse.  else -> Executor merges (policy re-checked)
```

Key learnings:

- The pause is identified by `thread_id` (we use the delivery ID). Same thread id = same paused run.
- On resume LangGraph **re-runs the node from the beginning**, so nothing with side effects may come before
  `interrupt()`.
- The agent's recommendation is *not* approval. Only the human's resume value (`human_approved=True`) counts.
- Stale protection: approvals apply to a specific commit SHA. If someone pushes after you clicked, the merge is
  refused.

---

## 9. Reliability concepts used

| Concept | Meaning | Where |
|---|---|---|
| **Webhook signature check** | Prove the request really came from GitHub (HMAC) | `github/signature.py` |
| **Queue + worker** | Return 202 fast, process later | `events/queue.py`, `api/webhook.py` |
| **Dedup by delivery ID** | GitHub may redeliver; process once | events table |
| **Idempotency keys** | Never repeat a write (comment, merge) | executor |
| **Correlation by repo + PR + head SHA** | CI for an old commit must not affect a new one | `load` node, `pr_state` |
| **Dry-run mode** | Safe testing: decide and log but do not write | executor |
| **Audit trail** | Every decision and action stored | `audit/store.py` |

---

## 10. Trace of a whole PR lifecycle (follow along)

1. Developer opens a PR -> webhook -> queue -> worker -> `handle_event`.
2. `load` (reads GitHub) -> `review` (PR Review agent) -> proposals -> Executor posts a review and labels.
3. `merge`: no CI result yet -> nothing. `summary`: creates the summary comment.
4. CI fails -> new event -> `load` -> `triage` (agent says `code_bug`) -> comment + label -> **handoff** to PR Review ->
   COMMENT review. Summary comment is *edited*.
5. Developer fixes, pushes: new head SHA. Old state/approvals marked stale. Review runs again.
6. CI passes -> `ci_ok` -> `merge` sees review + green CI -> proposes merge -> policy: Tier 1 -> `NEEDS_APPROVAL`
   -> `human_approval` interrupts.
7. Human clicks Approve -> resume -> SHA re-check -> Executor merges -> audit rows written -> summary updated.

---

## 11. How to read the code without drowning (suggested order)

1. `policy/models.py` and `policy/engine.py` (small, pure, no AI): learn the rules.
2. `graph/supervisor.py`: read `State`, then `build_supervisor`'s node list at the bottom, then each node.
3. `graph/proposals.py`: how opinions become actions.
4. `actions/executor.py`: how an action is checked and performed.
5. `agents/pr_review/agent.py`: a complete small LangGraph with one LLM call.
6. Skip the rest until needed (`github/`, `events/`, `api/` are plumbing).

Handy trick: run the tests and read test names, since they are a spec:
`.\.venv\Scripts\python.exe -m pytest -q`. `tests/test_supervisor_flow.py` shows each scenario end to end with fake
GitHub and fake agents, so you can see handoff and approval without any API keys.

---

## 12. Vibe-coding tips for this project

- Keep prompts to your AI assistant specific: name the file and the behavior ("in `policy/engine.py` add a rule
  that blocks merges touching `Dockerfile`") and ask it to add a test.
- After each change run the tests. Tests are your safety net when you do not fully read the code.
- Ask the assistant to *explain a function* before changing it.
- Never loosen a safety rule just to make a test pass; fix the cause.
- Experiment: change `.shipyard/policy.yaml` thresholds and watch decisions change in the tests/dashboard. No code needed.

---

## 13. Glossary

- **Agent**: an LLM-using component with a narrow job and structured output.
- **Supervisor / orchestrator**: code that decides which agent runs when.
- **Handoff**: passing a task and context from one agent to another (here via the supervisor).
- **State**: the shared dictionary in a LangGraph run.
- **Checkpointer**: persistence for graph state.
- **HITL**: human-in-the-loop, a person approves before something risky happens.
- **Prompt injection**: malicious text in input data that tries to give the model new instructions.
- **Hallucination**: the model inventing facts; countered by evidence validation.
- **Idempotent**: doing it twice has the same effect as once.
- **Head SHA**: the ID of the latest commit on the PR branch; our "version" for staleness checks.
- **Tier 0/1/2**: auto-merge / human-approved / never.
- **Pydantic**: library that validates data against a typed schema.
- **Webhook**: GitHub calling your server when something happens.

---

## 14. Self-check questions

1. Why can the PR Review agent not merge a PR even if it recommends approve?
2. What happens if a developer pushes a new commit while an approval is pending?
3. Where does the final PR summary text come from?
4. Why is the CI -> PR Review handoff routed through the supervisor?
5. Why does `human_approval` call `interrupt()` before any side effect?
6. What does a reducer like `operator.add` do, and which state keys use it?

*(Answers: 1. only the Executor writes and policy must ALLOW; 2. approval becomes stale, resume refuses and nothing
merges; 3. accumulated `outcomes` + `notes` in State -> `render_summary`; 4. keeps agents decoupled and lets
policy/audit apply in one place; 5. the node re-runs from the top on resume; 6. appends lists, `outcomes` and `notes`.)*
