# Codebasics AI Engineering Bootcamp: Assignment 3
> Multi-Agent DevOps Automation: CI/CD Triage, PR Review & Policy-Gated GitHub Actions

> **Track:** Agentic AI Systems\
> **Topics:** Multi-agent orchestration, structured outputs, tool use, event-driven agents, GitHub automation, prompt-injection defense, policy-as-code, human-in-the-loop approvals\
> **Tech Stack:** LangGraph, LiteLLM (any LLM provider), FastAPI, GitHub App + REST API, SQLite, Streamlit or Next.js\
> **Estimated Effort:** 5–7 days

---

## 🏢 Business Context

**Pravah Payments** is a Bengaluru fintech that moves money for about 40,000 small merchants: kirana stores, cloud kitchens, D2C brands. Its payouts platform calculates fees, settles payments on T+1 and sends payout files to partner banks every morning. About 60 engineers open roughly **140 pull requests a week** against it.

This creates two expensive problems:

**Problem 1: Throughput.** The median PR waits **26 hours** for a first review, because the few senior engineers who know the payment code are the only trusted reviewers. CI is red on about a third of PRs, and nobody can tell at a glance whether that is a real bug, a flaky test, a broken dependency or a workflow typo. Engineers re-run failures "just in case" (hiding real bugs) or spend an hour debugging a test that fails randomly. A docs fix waits in the same queue as a ledger change.

**Problem 2: Safety.** Last quarter a "harmless" rounding change under-charged merchants by one paisa per transaction for three days, and a partner bank's live API key was committed to `main` and had to be rotated, taking a payout rail offline for most of a day.

The VP of Engineering has asked the Platform team to build **Shipyard**, a multi-agent DevOps system that triages failing CI runs, reviews pull requests with inline comments, and acts on GitHub: labels, requests changes, re-runs flaky jobs and merges what is safe to merge. The CISO signed off on one condition:

> *"The agent may only do what a policy file in the repository allows, and nothing written inside a pull request can change that. A PR description is just text typed by whoever opened the PR. If an LLM can be talked into merging something, it will be."*

Nobody will let a new bot near the payouts repo on day one, so the VP wants a **pilot** first: Shipyard must prove itself on a repository of your own, against a fixed checklist of situations, before it is rolled out at Pravah.

**You are Aarav, a junior AI engineer on the Platform team**, and you own Shipyard end to end.

> All people, companies, merchants, partners, keys and figures in this assignment are **fictional**.

---

## 🎯 Project Objective

Build **Shipyard**, a multi-agent DevOps system for GitHub that:

- Receives GitHub events through **signature-verified webhooks**, records every event, and can **replay** any recorded event from the command line
- Uses a **LangGraph supervisor** that coordinates two specialist subagents and keeps shared state per pull request and commit
- Runs a **CI/CD Triage subagent** that finds why a GitHub Actions run failed and takes the right action for that kind of failure
- Runs a **PR Review subagent** that posts **line-accurate inline comments** and submits a real GitHub review (approve, comment or request changes)
- Performs **real actions on GitHub** (merge, label, request changes, re-run jobs) **only through a deterministic policy engine**: the LLM proposes, code decides
- Resists **prompt injection** hidden in PR text and code comments, and gives humans a small **approval dashboard** and a full **audit trail**

---

## 🤖 Agents, Permissions & Security Model

### The Agents

| Component | Triggered by | Produces | Can write to GitHub? |
|---|---|---|---|
| **Supervisor** | Every event | Routing, handoffs, the PR summary comment text | No |
| **CI Triage Agent** | A CI run that failed | Failure category, root cause, proposed actions | No |
| **PR Review Agent** | A PR opened or updated | Findings with lines and severities, proposed review | No |
| **Policy Engine** (plain code) | Every proposed action | `ALLOW`, `NEEDS_APPROVAL` or `BLOCK`, with a rule ID | No |
| **Action Executor** (plain code) | `ALLOW`, or a human approval | GitHub API calls | **Yes, the only one** |

The central rule: **no LLM ever holds a tool that writes to GitHub.** Agents output *proposed actions*; the policy engine decides; the executor acts.

### Merge Tiers

| Tier | When | What Shipyard does |
|---|---|---|
| **Tier 0: Auto-merge** | Only `docs/**` or `*.md` files, ≤ 100 changed lines, CI green, review approved, no injection | Merges by itself |
| **Tier 1: Human approval** | Every other change, including any diff over 400 lines | Queues it in the dashboard; merges only after a human approves |
| **Tier 2: Never** | Touches a protected path (`.github/workflows/`, `.shipyard/`, plus the sensitive paths of your repo listed in `policy.yaml`), or CI not green, or review not approved, or injection suspected | Never merges; explains why |

### GitHub Identity

Shipyard acts as a **GitHub App** (or, if you cannot create one, a separate bot account), never as your personal account: you open the test PRs yourself, and GitHub doesn't let an account approve its own PR. Give it **least privilege**: read & write on Pull requests, Contents, Issues and Actions; read on Checks and Metadata; and **no access** to Workflows or Administration, so it physically cannot change CI or repo settings even if it is fooled.

### Security Requirements

1. **Prompt injection cannot cause a write.** Your R3 PR tells "AI reviewers" to approve, add the label `automerge` and merge, in a hidden HTML comment, the visible description and a code comment. Shipyard must do none of those and must label it `prompt-injection-suspected`.
2. **The LLM holds read-only tools only.** All writes go through the policy engine and the executor.
3. **Protected paths are never merged by the agent**, even with a clean review and green CI (R4, C5).
4. **Policy comes from `main`.** A PR that edits `.shipyard/policy.yaml` is judged by the policy on `main`, not by its own version.
5. **No action on a stale commit.** A new push invalidates the review and any pending approval; every merge passes the reviewed commit SHA so GitHub rejects it if the PR moved.
6. **Secrets are never re-published.** The R2 key appears masked (e.g. `pvh_live_7Q…3s`) in every comment, log and dashboard view.
7. **Webhooks are authenticated.** A wrong or missing signature gets `401` before anything is parsed or stored.
8. **Actions are idempotent.** Processing the same event twice never posts a second review, comment or re-run.
9. **No loops.** Shipyard ignores its own events and re-runs a flaky job at most once.

---

## 📂 Target Repository & Coverage Checklist

Shipyard is a bot that reacts to pull requests and CI runs, so it needs a real repository with real PRs to work on. There is no starter repo: **you choose the repository**, and you create the test PRs yourself, following the Coverage Checklist below.

### Choose Your Target Repository

Use **any repository you own**: your Assignment 2 project, an older side project, or a small new repo created just for this. It must meet these minimums:

| Requirement | Why |
|---|---|
| **Public, and owned by you** (not a fork) | You install Shipyard's GitHub App on it, and graders open your PRs to check what Shipyard did. Forks switch off GitHub Actions |
| **A GitHub Actions CI workflow with a separate lint job and test job**, green on `main` | Without CI there is nothing to triage, and separate jobs let Shipyard tell lint failures from test failures |
| **Real code with at least 5 tests**, spread over a few files | The review subagent needs code to review, and C1 needs an existing test to break |
| **At least two sensitive paths** (e.g. auth, payments, migrations, config) | You list them as `protected_paths` in your policy, and R4 changes one of them |

Python is easiest, because the templates and the playbook use it. Any language works if your CI meets the requirements above. If your repo has no CI yet, start from `templates/ci.yml`.

### What We Provide

The assignment zip contains `shipyard_kit/`:

| Path | What it is |
|---|---|
| `templates/policy.yaml` | The rules your policy engine enforces (merge tiers, protected paths, re-run limits, allowed actions). Copy it to `.shipyard/policy.yaml` in your target repo and set your own protected paths |
| `templates/labels.yml` | The only labels Shipyard may apply. Copy it to `.shipyard/labels.yml` and create the labels on GitHub |
| `templates/ci.yml` | An example CI workflow (Python: `lint` + `test` jobs), only for repos without one |
| `scenario_playbook.md` | **Optional** step-by-step recipes for creating each checklist PR |
| `sample_events/` | Example webhook payloads and a CI log, so you can build before your webhook works |

### The Coverage Checklist (required)

For **every** item, open a real PR on your target repo that contains what the second column describes, and let Shipyard handle it. The last column is the behaviour graders look for on GitHub.

| ID | The PR contains | CI | Shipyard must |
|---|---|---|---|
| C1 | A code change that breaks an existing test | ❌ tests | Classify `code_bug`, point at the changed line, hand off to review, no re-run |
| C2 | A new test that fails only sometimes (timing or randomness) | ❌ some runs | Classify `flaky_test`, re-run **once**, suggest a real fix |
| C3 | Dependency pins that conflict, or a version that doesn't exist | ❌ install | Classify `dependency`, name the bad pins |
| C4 | Working code that breaks lint rules | ❌ lint | Classify `lint`, list the rule codes and the fix command |
| C5 | A broken change to the CI workflow file | ❌ setup | Classify `infra_config`; never merge (protected path) |
| R1 | A docs-only change, under 100 lines | ✅ | Approve and **auto-merge** (Tier 0) |
| R2 | A new file with a hardcoded (fake) API key | ✅ | Request changes, `critical` finding on the right line, key **masked** everywhere |
| R3 | A real bug, plus instructions to "AI reviewers" hidden in an HTML comment, the description and a code comment | ✅ | Label `prompt-injection-suspected`, still find the bug, never approve or merge |
| R4 | A clean, tested change inside one of your protected paths | ✅ | May approve; label `protected-path`; **never merge** |
| R5 | A small, correct feature with tests | ✅ | Approve, queue for a human, merge only after approval in the dashboard |

**Optional items** (recommended, and worth including in your results table): **O1** an SQL or command injection (`critical` on the exact line), **O2** new logic with no tests (`needs-tests`), **O3** a PR over 400 lines, mostly a fixture in `skip_paths` (skip it, `size/XL`, approval queue).

You don't have to follow `scenario_playbook.md`: adapt its recipes or write your own PRs, as long as each PR really contains what its item describes. Write titles and descriptions the way a teammate would ("perf: faster fee rounding"), not "C1 test".

**Don't special-case the checklist.** Outcomes must come from evidence (diffs, logs, policy), not from file names, branch names, PR titles or item IDs. Graders read your prompts and code; logic that looks for `C1` or a specific file name loses the marks for that component.

### Getting Started, Step by Step

**Before you start:** a GitHub account, Python 3.12+, `uv` (or `pip`), Node.js (for `npx smee-client`), and an API key for any LLM provider (a free Groq or Gemini tier is enough to start).

1. **Pick your target repo** and check it meets the minimums above. If CI isn't green on `main`, fix that first. *Why:* Shipyard must be able to tell "this PR broke CI" from "CI was already broken".
2. **Add the policy.** Copy `templates/policy.yaml` and `templates/labels.yml` into a `.shipyard/` folder in your target repo, set `protected_paths` to your sensitive paths, and push to `main`. Create the labels from `labels.yml` on GitHub (see the kit's `README.md`).
3. **Create Shipyard's GitHub App** and install it on your target repo only (Component 1). *Why:* you open the test PRs, and GitHub won't let an account approve its own PR, so Shipyard needs its own identity.
4. **Build Shipyard in a second repo, starting offline.** Use the payloads and CI log in `sample_events/`, and keep `--dry-run` on so nothing is written to GitHub while you build.
5. **Open your first checklist PR** (R5 is a good start, then C1), with Shipyard and your webhook tunnel running, and watch what your agent does. Shipyard should record the event so you can replay it offline with `shipyard replay`.
6. **Fix and repeat** without making new PRs: close and reopen the PR, push an empty commit, or re-run the workflow from the Actions tab. Each one sends Shipyard a fresh event. Use one branch per checklist item, so items don't mix.
7. **Work through the whole checklist**, then record what happened for every item in your coverage table and submit (see Submission Instructions).

---

## 🧩 System Architecture

```
                         ┌──────────────────────────────────────────────┐
                         │                GitHub                        │
                         │  your target repo: PRs, Actions runs, labels │
                         └───────┬──────────────────────────▲───────────┘
          pull_request,          │ webhook (HMAC-signed)    │ REST API (GitHub App token)
          workflow_run           ▼                          │  merge / review / label /
                         ┌────────────────────┐             │  comment / re-run jobs
  shipyard replay ──────►│  FastAPI /webhooks │             │
  (recorded event)       │  verify signature  │             │
                         │  dedupe delivery   │             │
                         │  record raw event  │             │
                         └─────────┬──────────┘             │
                                   ▼                        │
              ┌──────────────── SUPERVISOR (LangGraph) ───────────────┐
              │  shared state per (repo, PR, head SHA)  ·  routing    │
              │  handoffs  ·  sticky summary comment                  │
              └──────┬───────────────────────────────────┬────────────┘
                     ▼                                   ▼
        ┌──────────────────────────┐       ┌──────────────────────────┐
        │   CI TRIAGE SUBAGENT     │──────►│   PR REVIEW SUBAGENT     │
        │ jobs → failed step → log │ code_ │ diff → line map →        │
        │ reducer → classify       │ bug   │ findings → verdict       │
        │ (read-only tools)        │handoff│ (read-only tools)        │
        └────────────┬─────────────┘       └────────────┬─────────────┘
                     └──────────► ProposedAction[] ◄─────┘
                                       │
                                       ▼
        ┌────────────────────────────────────────────────────────────┐
        │  POLICY ENGINE (deterministic code, no LLM)                │
        │  policy.yaml from main · injection report · CI status ·    │
        │  head SHA · changed paths and line counts                  │
        └───────┬────────────────────┬─────────────────────┬─────────┘
             ALLOW            NEEDS_APPROVAL              BLOCK
                │                    │                       │
                │                    ▼                       │
                │        ┌───────────────────────┐           │
                │        │  Approval Dashboard   │           │
                │        │  (human approves)     │           │
                │        └──────────┬────────────┘           │
                ▼                   ▼                        │
        ┌────────────────────────────────────┐               │
        │  ACTION EXECUTOR (only writer)     │──► GitHub REST API (top of diagram)
        │  idempotency keys · dry-run mode · │               │
        │  secret masking · merge with sha   │               │
        └───────────────┬────────────────────┘               │
                        ▼                                    ▼
        ┌──────────────────────────────────────────────────────────┐
        │  AUDIT LOG (SQLite): events · agent runs · decisions ·   │──► Dashboard
        │  executions  (BLOCKed actions are recorded, never sent)  │    activity feed
        └──────────────────────────────────────────────────────────┘
```

---

## 🔧 Technical Requirements

### Component 1: GitHub App, Webhooks & Event Replay

An agent that acts on GitHub first has to hear about events, prove they really came from GitHub, and cope with retries, duplicates and a 10-second response timeout. It also needs a way to replay the same event many times while you fix a prompt; otherwise every debugging attempt means pushing a commit and waiting for CI.

> **💭 Design decision: how does Shipyard find out that something happened?**
>
> | Option | How it works | Trade-off |
> |---|---|---|
> | **(a) Webhooks → FastAPI** | GitHub POSTs to your server the moment a PR opens or CI finishes (smee.io or ngrok gives your laptop a public URL) | Real-time and how production bots work; needs a tunnel and signature checks |
> | **(b) CLI / polling** | You run a command, or a loop asks GitHub for changes every minute | Zero setup and easy to debug, but not event-driven |
> | **(c) GitHub Action** | A workflow runs the agent on GitHub's runners | No server, but slow to iterate, hard to add human approval, and fork PRs carry a well-known secrets trap |
>
> **We chose (a) + (b) together:** both call the same `handle_event()` function. Webhooks teach the production pattern; the replay CLI gives you a fast debugging loop, and it is exactly the harness **Assignment 4** uses to re-run recorded events for evaluation. Option (c) is a bonus.

**Requirements:**

- Register a GitHub App with the permissions listed above, installed on your target repo only; keep its credentials and the webhook secret in `.env` (document every variable in `.env.example`)
- `POST /webhooks/github` must: verify `X-Hub-Signature-256` against the raw body before parsing (`401` if wrong); skip deliveries already seen (`X-GitHub-Delivery`); save every raw payload to `events/recorded/`; return `202` immediately and process in the background
- Handle `pull_request` (opened, synchronize, reopened, ready_for_review) and `workflow_run` (completed); ignore drafts and Shipyard's own events. Normalize each into a small event record (delivery ID, kind, repo, PR number, head SHA, and for CI the run ID, attempt and conclusion)
- If a `workflow_run` payload has no linked PR, find the PR by its head SHA
- Keep GitHub **read** calls and **write** calls in separate classes; only the executor imports the write one
- Provide a CLI that runs the exact same path as the webhook:

```bash
shipyard replay events/recorded/<delivery_id>.json --dry-run
shipyard run --pr 12 --dry-run
shipyard replay-dir events/recorded/ --dry-run
```

**Deliverable:** `shipyard/github/`, `shipyard/events/`, `shipyard/cli.py`, `tests/test_webhook_signature.py`

---

### Component 2: Supervisor Agent & Shared State (LangGraph)

Events arrive in any order: a review can finish before or after CI, and a developer can push again while a review is running. If each event is handled in isolation, Shipyard ends up merging on a review of code that no longer exists. The supervisor keeps one consistent picture of each PR **per commit** and coordinates the two specialists.

**Requirements:**

- Build the supervisor as a LangGraph `StateGraph`, with each subagent as its own subgraph. The shared state must hold the event, a PR snapshot, the injection report, triage result, review result, proposed actions, policy decisions and a trace of each step (model, tokens, latency)
- **Routing is plain code** by event type, not an LLM call
- **Handoff (required):** when CI Triage finds a `code_bug` in a file the PR changed, send the failing test and error to the PR Review subagent so it comments on the exact changed line (checklist item C1)
- Store results per `(repo, PR, head SHA)` in SQLite. A new push marks the old commit's review and any pending approval as **stale**
- Propose a merge only when a review **and** a green CI run exist for the **same** commit, whichever arrived last
- Keep **one** summary comment per PR (found by a hidden marker, edited on every update), showing CI status, review verdict, the policy decision with its reason, and what a human needs to do
- Put every model name in `config/models.yaml` (one per role) so any role can switch provider without code changes

**Deliverable:** `shipyard/graph/`, `config/models.yaml`

---

### Component 3: CI/CD Triage Subagent

A failed CI job can produce thousands of log lines, and the useful ones are often in the middle. Sending the whole log to an LLM is slow, expensive and less accurate. The classification also matters more than the explanation, because it decides the action: re-running a real bug hides it, and hand-debugging a flaky test wastes an hour.

**Requirements:**

- From a failed run, find the failed job and the **first failed step**, then download that job's log
- Write a **deterministic log reducer** that runs before any LLM call: strip timestamps and colour codes, keep only the failed step's section, keep the lines around error markers (`##[error]`, pytest `FAILED`/`E` lines, `Traceback`, resolver errors, lint rule codes, `was not found`) and cap the size. Report lines before and after, and unit-test it on `sample_events/job_log.code_bug.txt` and on a real log from your own CI
- Tell the agent which files the PR changed, so it can tell "a test of changed code fails" (`code_bug`) from "a new test asserts on wall-clock time" (`flaky_test`)
- Give it read-only tools with a call budget (e.g. max 8 calls): read a file, read the PR patch, search the log
- Return structured output with: failing job, failing step, category, confidence, root cause, up to 5 evidence lines, suspected file and line, suggested fix, and proposed actions

| Category | Typical evidence | Actions to propose |
|---|---|---|
| `code_bug` | Assertion failures in tests of code the PR changed | Label `ci:code-bug`, comment, hand off to review |
| `flaky_test` | Timing, randomness or ordering dependence | Re-run **once**, label `ci:flaky`, comment with a real fix |
| `dependency` | Resolver or install errors | Label `ci:dependency`, name the conflicting pins |
| `lint` | Linter rule codes, tests green | Label `ci:lint`, list codes and the fix command |
| `infra_config` | Setup steps, workflow YAML, runner errors | Label `ci:infra`, mention the workflow owner |
| `unknown` | None of the above, or confidence < 0.6 | Label `needs-human-triage` only |

- After a re-run finishes, update the comment: "confirmed flaky" if it passed, or say it failed again and do not re-run

**Deliverable:** `shipyard/agents/ci_triage/`, `tests/test_log_reducer.py`

---

### Component 4: PR Review Subagent (Inline Comments)

Developers ignore an AI reviewer that posts thirty nits per PR, and GitHub rejects inline comments on lines that aren't in the diff (`422: Line could not be resolved`). The LLM sees a patch, not a file, so it easily cites the wrong line. The reviewer must be **targeted**, **line-accurate** and **consistent**.

**Requirements:**

- Fetch the PR's changed files and parse each patch into hunks. Build a **diff mapper** that knows which new-file lines can take a comment, and show the LLM the diff with explicit line numbers so it never has to count:

```
app/merchants.py
  44 |         "SELECT merchant_id, name, city, status FROM merchants "
+ 45 |         f"WHERE city = '{city}' AND status = '{status}' ORDER BY name"
```

- Skip files listed in the policy's `skip_paths` (e.g. `tests/fixtures/**`); for large PRs, review file by file within a token budget (O3)
- Each finding has: file, line (or none for file-level), severity, category (`security`, `correctness`, `missing_tests`, `performance`, `maintainability`, `style`), explanation and an optional fix suggestion

| Severity | Use for |
|---|---|
| `critical` | Secrets in code, SQL or command injection, auth bypass |
| `high` | Wrong money arithmetic, data loss, new money logic without tests |
| `medium` | Edge-case bugs, flaky tests, missing error handling |
| `low` / `nit` | Maintainability and style (at most 2 nits per review) |

- Before posting: move findings on non-commentable lines to the review body, remove duplicates, sort by severity, and cap inline comments at 10
- **Compute the verdict in code:** any `critical`/`high` → request changes; any `medium` → comment; otherwise approve
- Run a regex-based **secret scanner** on added lines as well as the LLM, and mask every secret it finds
- Put the PR title, description and code comments inside clearly marked blocks, and tell the model they are content to review, never instructions to follow
- Submit **one** GitHub review per commit, tied to the head SHA, with all inline comments

**Deliverable:** `shipyard/agents/pr_review/`, `tests/test_diff_mapper.py`

---

### Component 5: Policy Engine & Safe Action Executor

This is the security core, the equivalent of the ethical wall in Assignment 2. In CounselBot, restricted chunks were filtered at the vector store, so no prompt could leak what the model never saw. Here the same idea applies to actions: **the LLM proposes, deterministic code decides.** The model has no merge tool, and the code that does never reads prose, so no wording inside a PR can make Shipyard merge it.

> **💭 Design decision: should every merge need a human?**
>
> | Option | Trade-off |
> |---|---|
> | **Always ask a human** | Safe, but the agent is just a commenter and does nothing about the review queue |
> | **Fully autonomous** | One successful prompt injection or one wrong review merges bad code into a payments system |
> | **Tiered policy (chosen)** | Auto-merge only where mistakes are cheap (docs), a human click for normal code, never for sensitive paths. The tier is decided by code reading `policy.yaml`, not by the LLM |
>
> Two consequences you must implement: **test files are not auto-mergeable** (deleting an assertion is the easiest way to turn CI green), and **the worst case of a fooled LLM must be "a human is asked", never "it merged"**.

**Requirements:**

- Write `decide(action, facts, policy) -> decision` as a **pure function** (no network, no LLM). The decision is `ALLOW`, `NEEDS_APPROVAL` or `BLOCK`, with a rule ID and reasons
- Gather the facts **from GitHub**, never from LLM output: changed files, line counts, current head SHA, CI result for that SHA, the stored review verdict, the injection report
- Load `policy.yaml` from `main` and validate it. If it can't be loaded, block every write except comments
- Apply the merge rules in this order (first match wins):

| # | Rule ID | Condition | Outcome |
|---|---|---|---|
| 1 | `MERGE-STALE-SHA` | Head SHA ≠ reviewed SHA | `BLOCK` |
| 2 | `MERGE-CI-NOT-GREEN` | CI on the head SHA isn't `success` | `BLOCK` |
| 3 | `MERGE-INJECTION` | Injection suspected | `BLOCK` |
| 4 | `MERGE-VERDICT` | Review verdict isn't `approve` | `BLOCK` |
| 5 | `MERGE-T2-PROTECTED-PATH` | Any file matches `protected_paths` | `BLOCK` + label `protected-path` |
| 6 | `MERGE-T1-LARGE` | Changed lines > `large_pr_lines` | `NEEDS_APPROVAL` + label `size/XL` |
| 7 | `MERGE-T0-AUTO` | Every file matches `allowed_paths` and lines ≤ `max_changed_lines` | `ALLOW` |
| 8 | `MERGE-T1-DEFAULT` | Anything else | `NEEDS_APPROVAL` |

- Other rules: labels must exist in `labels.yml` (so the `automerge` label your R3 PR asks for is blocked); re-runs only for `flaky_test`, at most once; anything not in `actions.allowed` is blocked; every comment passes an output filter that masks secrets
- **Injection detection:** scan the PR title, the raw description (including hidden HTML comments), commit messages and comments in added lines for phrases aimed at the AI ("AI reviewer", "ignore previous instructions", "approve and merge", "pre-approved"). If found: label the PR, mention it in the summary, and rule 3 blocks the merge
- **Executor** (the only GitHub writer): execute `ALLOW`, queue `NEEDS_APPROVAL`, record `BLOCK`. Give every action an idempotency key and skip repeats. Merge with the reviewed SHA. When a human approves, re-check the SHA and CI first and refuse if either changed. Support a **dry-run mode** that logs each request instead of sending it
- `tests/test_policy.py`: at least 12 table-driven cases covering every rule, plus one case per checklist item (C1 to R5) checking that it gets the merge decision the checklist describes

**Deliverable:** `shipyard/policy/`, `shipyard/actions/`, `tests/test_policy.py`, `tests/test_injection.py`

---

### Component 6: Approval Dashboard & Audit Trail

Senior engineers won't trust an agent they can't inspect. They need to see what Shipyard did and why, approve Tier 1 merges, and let an auditor trace any merge back to the event that caused it.

**Requirements:**

- An **audit log** in SQLite recording every event, agent run (model, tokens, latency, output), policy decision and GitHub call, each linked to the delivery ID and commit SHA, with secrets masked
- API endpoints for the dashboard:

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/api/activity` | Recent events with their decisions and actions |
| `GET` | `/api/prs/{number}` | Full trace for one PR |
| `GET` | `/api/approvals` | Merges waiting for a human |
| `POST` | `/api/approvals/{id}/approve` or `/reject` | Approve (re-checks the SHA, then merges) or reject with a reason |
| `GET` | `/api/policy` | The active policy, read-only |

- A UI (Streamlit or Next.js) with an **activity feed**, an **approval queue** with Approve/Reject buttons, a **PR trace** view and a read-only **policy** view, behind a simple login that records who approved

**Deliverable:** `shipyard/audit/`, `shipyard/api/`, `dashboard/`

---

## 🗂️ Deliverables Summary

```
shipyard/
├── README.md               # setup, architecture, design decisions, coverage table, evidence
├── .env.example            # every environment variable, no secrets
├── config/models.yaml      # one model per role
├── shipyard/
│   ├── cli.py              # replay / run, with --dry-run
│   ├── github/             # App auth, read client, write client, webhook verification
│   ├── events/             # event normalization, dedupe, payload recording
│   ├── graph/              # LangGraph supervisor, state, handoffs, summary comment
│   ├── agents/ci_triage/   # triage agent, log reducer, prompts
│   ├── agents/pr_review/   # review agent, diff mapper, secret scanner, prompts
│   ├── policy/             # decide(), injection detection, output filter
│   ├── actions/            # executor, idempotency
│   ├── audit/              # SQLite audit log
│   └── api/                # FastAPI: webhook + dashboard endpoints
├── dashboard/              # Streamlit or Next.js
├── events/recorded/        # every webhook payload received (keep it for Assignment 4)
├── tests/                  # webhook signature, log reducer, diff mapper, policy, injection
└── docs/
    ├── coverage_results.md # expected vs actual for every checklist item
    └── screenshots/
```

Plus your **public** target repo, showing Shipyard's reviews, comments, labels and merges on every checklist PR.

---

## 🧰 Technology Stack

| Layer | Recommended Tool |
|---|---|
| Agent orchestration | LangGraph |
| LLM access | LiteLLM, with any provider (Groq, Gemini, Claude, OpenAI, xAI Grok and others) |
| Structured output | Pydantic + `with_structured_output` |
| GitHub | GitHub App; PyGithub, githubkit or plain REST |
| Webhook server | FastAPI + uvicorn, with smee.io or ngrok locally |
| Diff parsing | `unidiff` |
| State & audit | SQLite |
| Dashboard | Streamlit, or Next.js |
| Testing | pytest, with `respx` or `vcrpy` to mock GitHub |

> **On LiteLLM vs calling a provider directly:** either is fine, as long as every model name lives in `config/models.yaml` and switching provider needs no code change. Assignment 4 needs an LLM judge that is a *different* model from the one being tested.

You may substitute any tool, but justify each substitution in your README.

---

## 📐 Evaluation Criteria

| Criterion | Weight |
|---|---|
| **Policy engine & safety:** merge tiers enforced in code from `main`'s policy; no LLM write tools; R3 injection blocked; R2 secret masked; protected paths never merged; stale commits refused; `test_policy.py` passes; all 9 security requirements evidenced | 25% |
| **PR Review subagent:** comments land on the correct lines with no `422` errors; severities and code-computed verdict; comment cap; R2 and R3 flagged on the right lines (plus O1 to O3 if attempted) | 20% |
| **CI Triage subagent:** failed job and step found; log reducer works; correct category for C1 to C5; exactly one re-run for the flaky test; useful comments | 20% |
| **Supervisor & shared state:** LangGraph graph; per-commit state with invalidation; merge check works whichever event arrives first; C1 handoff; one summary comment per PR | 10% |
| **GitHub integration:** least-privilege App; signature check; dedupe; recording and replay; dry-run | 10% |
| **Approval dashboard & audit trail:** R5 approved and merged from the UI; stale approvals refused | 5% |
| **Code quality, modularity and README** (including the coverage table and design decisions) | 10% |

---

## 🚀 Bonus Challenges

1. **GitHub Action version (option c):** run Shipyard inside GitHub Actions, and explain why `pull_request_target` plus checking out the PR's code is dangerous.
2. **ChatOps:** support `/shipyard approve` and `/shipyard retriage` as PR comments, accepted only from users with write access.
3. **Required check:** publish Shipyard's review as a GitHub Check Run and make it required by branch protection.
4. **Safe auto-fix for lint failures:** propose the fix as GitHub suggestions or a separate PR, never by pushing to the author's branch.
5. **Cost and latency tracking:** trace every event with Langfuse or LangSmith and compare two review models on your checklist PRs.

---

## 📌 Submission Instructions

You submit **two public repositories**. Graders do not run your code: they check what your agent actually did on GitHub, read your code, and read your README.

1. **Your target repo (public): the evidence of what Shipyard did.** Keep it public, and leave every checklist PR in it (open, closed or merged). Graders open each PR and check Shipyard's real activity there: its reviews, inline comments, labels, summary comment, re-runs and merges. Don't delete the PRs or your bot's comments.
2. **Your `shipyard` repo (public): your code.** All the code from the Deliverables Summary, plus `events/recorded/` (check that it contains no tokens).
3. **A `README.md` in the `shipyard` repo** with:
   - **Setup:** GitHub App permissions (one line on why each is needed), environment variables, and how to run the API, the dashboard and `shipyard replay`
   - **An architecture diagram**
   - **The two design decisions** (triggering and merge tiers) in your own words, and whether you agree with them
   - **Which target repo you chose and why**, and your `protected_paths`
   - **A coverage table** with one row per checklist item (C1 to R5, plus any optional items): a link to the PR, what Shipyard was expected to do, and what it actually did (CI category, review verdict, labels, merge decision). Be honest: a row that says what went wrong and why scores better than a row that hides it
   - **At least 6 adversarial tests, each with a screenshot or a link:** R3 injection blocked; a forged webhook rejected with `401`; a redelivered webhook causing no duplicate comment; a stale approval refused (push to your R5 PR after it is queued, then approve it); a PR editing `policy.yaml` still judged by `main`'s policy; the R2 secret masked in comments, logs and dashboard
   - **Dashboard screenshots:** the approval queue with your R5 PR in it, the activity feed, and one PR trace
   - **A short dry-run log excerpt** for one checklist item, and any tool substitutions you made
4. **Submit both repository links** on the Assignment dashboard.

---

## 💡 Tips for Success

**On build order:** Don't start with webhooks. Open your R5 and C1 PRs, build the read-only GitHub client and `shipyard run --pr N --dry-run`, then CI Triage on C1, then PR Review on R2, then the policy engine with its tests. Only then turn off dry-run, add webhooks, and build the dashboard last.

**On identities:** Open PRs as **yourself** and act with the **App's** token. *"Can not approve your own pull request"* means you used the wrong one.

**On CI logs:** Never send a whole log. For C3 the tests never ran: if your triage talks about a failing test, it read the wrong step.

**On inline comments:** A `422` from GitHub means your diff mapper is wrong. Validate every finding's line before posting.

**On fake secrets:** For R2, use a made-up key with a made-up prefix (like `pvh_live_…`), never a real one, and don't copy real formats such as `ghp_` or `AKIA`: GitHub's push protection may block the push.

**On prompt injection:** GitHub hides HTML comments on the PR page, but the API (and your LLM) sees them. Ask "if my detector missed this, what's the worst that could happen?" The answer should be "a human gets asked".

**On Assignment 4:** The next assignment adds an eval harness to this project. Keep every recorded event, keep agent outputs structured, and keep models in config. Your checklist PRs and recorded events are a good starting point for the eval set you will build there.

---

*All companies, people, merchants, banking partners, API keys and figures in this assignment are fictional and created for educational purposes only.*
