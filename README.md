# Shipyard - multi-agent DevOps assistant for GitHub

Shipyard watches a GitHub repository. When a pull request is opened or CI fails, it reviews the code, finds out why CI
failed, and then does only what a **deterministic policy** allows (comment, label, re-run a flaky job, merge a docs
change). Humans approve everything risky from a dashboard.

> **One rule to remember:** the LLMs only _propose_. A plain Python function (`decide()`) _decides_. A single class
> (`Executor`) _acts_. No model output can ever cause a GitHub write by itself.

---

## 1. Contents

1. [Contents](#1-contents)
2. [The big picture](#2-the-big-picture)
3. [Architecture diagram](#3-architecture-diagram)
4. [Flow diagram: what happens to one event](#4-flow-diagram-what-happens-to-one-event)
5. [Sequence diagrams](#5-sequence-diagrams)
6. [Project layout: which file does what](#6-project-layout-which-file-does-what)
7. [Components explained](#7-components-explained)
8. [Policy: the merge tiers and rules](#8-policy-the-merge-tiers-and-rules)
9. [Data stored (SQLite)](#9-data-stored-sqlite)
10. [API endpoints](#10-api-endpoints)
11. [Setup and how to run](#11-setup-and-how-to-run)
12. [Configuration reference](#12-configuration-reference)
13. [Testing](#13-testing)
14. [Design decisions](#14-design-decisions)
15. [Deviations from the brief](#15-deviations-from-the-brief)
16. [Coverage checklist](#16-coverage-checklist)
17. [Adversarial checks](#17-adversarial-checks)
18. [Known limits](#18-known-limits)

---

## 2. The big picture

There are five roles. Each has one job and no more:

| Role                                  | Job                                                                                                                                                 | Can write to GitHub?   |
| ------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------- |
| **Supervisor** (LangGraph)            | Receives an event, gathers facts, calls the right agent, asks the policy engine and executor to act                                                 | No (asks the Executor) |
| **PR Review agent** (LangGraph + LLM) | Reads the diff, returns findings. The verdict (`approve` / `comment` / `request_changes`) is computed by code from severities                       | No (read-only)         |
| **CI Triage agent** (LangGraph + LLM) | Reads the reduced log of a failed job, returns a category (`code_bug`, `flaky_test`, `dependency`, `lint`, `infra_config`, `unknown`) with evidence | No (read-only)         |
| **Policy engine** (`decide()`)        | Pure function: `(action, trusted facts, policy) -> ALLOW / NEEDS_APPROVAL / BLOCK` plus a rule ID                                                   | No (just decides)      |
| **Executor**                          | Runs allowed actions, queues approvals, records blocks. Idempotent, masks secrets, supports dry-run                                                 | **Yes, the only one**  |

Humans are separate from all of this: a person clicks **Approve** or **Reject** in the dashboard, and that goes through
`approval.py`, which re-checks the PR before the Executor merges.

---

## 3. Architecture diagram

```mermaid
flowchart LR
    GH[(GitHub)] -- "webhook: pull_request / workflow_run" --> WH

    subgraph API["FastAPI app (api/)"]
        WH["webhook.py<br/>verify HMAC, record payload,<br/>dedupe, queue (202)"]
        DASH["dashboard.py<br/>/api/* endpoints (HTTP Basic)"]
        WK["background worker"]
    end

    WH --> Q[("SQLite<br/>events queue")]
    Q --> WK
    WK --> SUP

    subgraph GRAPH["graph/supervisor.py (LangGraph)"]
        SUP["load -> review / triage / ci_ok -> merge -> human_approval (interrupt) -> summary"]
        CKPT[("shipyard_checkpoints.sqlite<br/>LangGraph checkpointer")]
    end
    SUP <--> CKPT

    SUP --> PRR["PR Review agent<br/>(LangGraph + LLM)"]
    SUP --> CIT["CI Triage agent<br/>(LangGraph + LLM)"]
    CIT -. "code_bug: handoff" .-> PRR
    PRR --> PROP["proposals.py<br/>agent output -> ProposedAction"]
    CIT --> PROP

    PROP --> POL{{"Policy engine<br/>decide() - pure function"}}
    POL -- "ALLOW" --> EX["Executor<br/>(the ONLY GitHub writer)"]
    POL -- "NEEDS_APPROVAL" --> APPQ[("approvals<br/>queue")]
    POL -- "BLOCK" --> AUD
    EX --> AUD[("SQLite audit trail")]
    EX -- "comment / label / review /<br/>re-run / merge" --> GH

    UI["Streamlit dashboard<br/>(dashboard/app.py)"] <--> DASH
    DASH --> APPQ
    DASH -- "approve / reject" --> APR["approval.py<br/>Command(resume=...)"]
    APR -- "resumes the paused graph" --> SUP

    SUP -. "read-only" .-> RD["github/reader.py"]
    PRR -. "read-only" .-> RD
    CIT -. "read-only" .-> RD
    RD --> GH
    POLFILE[".shipyard/policy.yaml<br/>(from the default branch)"] --> POL
```

Key points the diagram shows:

- Agents and the supervisor only use the **read** client. The **write** client (`github/writer.py`) is imported by the
  Executor alone.
- The policy is always read from the repository's default branch, never from the PR.
- Everything important (events, agent runs, decisions, GitHub calls, approvals) goes to the SQLite audit trail.

---

## 4. Flow diagram: what happens to one event

This is the supervisor LangGraph (`graph/supervisor.py`). Routing is plain code, not an LLM call.

```mermaid
flowchart TD
    A([Event from queue]) --> L["load<br/>read PR + changed files,<br/>load policy from default branch,<br/>find the PR for a CI run by head SHA"]
    L --> R{route by<br/>event type}
    R -- "unlinked (no PR found)" --> X1([stop: stored, no action])
    R -- "stale (old commit / not open)" --> X2([stop: ignored])
    R -- "pull_request" --> RV["review<br/>PR Review agent"]
    R -- "workflow_run: failure" --> TR["triage<br/>CI Triage agent"]
    R -- "workflow_run: success" --> OK["ci_ok<br/>record green CI for this SHA"]

    TR --> HB{"code_bug in a file<br/>the PR changed?"}
    HB -- yes --> HO["handoff: PR Review agent re-runs<br/>with the failing test + error,<br/>comments on the exact line"]
    HB -- no --> M
    HO --> M
    RV --> M
    OK --> M

    M["merge<br/>propose a merge only if a review AND a<br/>green CI exist for the same head SHA"] --> S["summary<br/>create / edit the ONE summary comment"]
    S --> E([end])

    subgraph EVERY["Every proposed action (inside review / triage / merge / summary)"]
        P["ProposedAction"] --> D{"decide()"}
        D -- ALLOW --> W["Executor writes to GitHub"]
        D -- NEEDS_APPROVAL --> Q2["queued for a human"]
        D -- BLOCK --> B["recorded only"]
    end
```

"Whichever arrived last" works because both the review and the CI result are stored per `(repo, PR, head SHA)`. The
`merge` step runs after every event, and only proposes a merge when both pieces exist for the same SHA.

---

## 5. Sequence diagrams

### 5.1 A pull request is opened, then CI passes, then a human approves (Tier 1)

The supervisor never calls `decide()` itself: it hands each `ProposedAction` to the Executor, and the Executor calls
`decide()` and records the decision before doing anything else.

```mermaid
sequenceDiagram
    autonumber
    participant GH as GitHub
    participant WH as api/webhook.py
    participant DB as SQLite
    participant SUP as Supervisor graph
    participant PRR as PR Review graph
    participant LLM as LLM
    participant EX as Executor (calls decide())
    participant H as Human (dashboard)

    GH->>WH: POST /webhooks/github (signed)
    WH->>WH: verify HMAC first (401 if bad, nothing parsed)
    WH->>DB: record payload, dedupe, queue
    WH-->>GH: 202 Accepted
    DB->>SUP: worker claims the event
    SUP->>GH: load: PR, changed files, CI status, policy (default branch)
    SUP->>PRR: review node
    PRR->>GH: diff, commit messages
    PRR->>PRR: split diff, redact secrets, detect injection
    PRR->>LLM: review each chunk (untrusted data)
    LLM-->>PRR: findings
    PRR->>PRR: verdict computed in code, head SHA re-checked
    PRR-->>SUP: result
    SUP->>DB: save review verdict for this head SHA
    SUP->>EX: submit_review, labels
    EX->>EX: decide() ALLOW, audit decision
    EX->>GH: review pinned to the head SHA
    SUP->>SUP: merge node: no green CI yet, nothing proposed
    SUP->>EX: update_summary_comment
    EX->>GH: create the single summary comment
    GH->>WH: workflow_run completed (success)
    WH->>DB: queue, then worker claims it
    SUP->>SUP: load, ci_ok node saves green CI for the SHA
    SUP->>EX: merge(sha)
    EX->>EX: decide() = NEEDS_APPROVAL (MERGE-T1-DEFAULT)
    EX->>DB: audit decision, create pending approval
    EX->>GH: label needs-human-approval
    SUP->>EX: update_summary_comment (edits the same comment)
    SUP->>SUP: human_approval node calls interrupt(): graph pauses, state saved in the checkpoint DB
    H->>WH: POST /api/approvals/{id}/approve
    WH->>SUP: approval.py resumes the graph: Command(resume={approved: true})
    SUP->>GH: human_approval node re-reads head SHA, CI, policy
    alt head SHA changed
        SUP->>DB: approval marked stale
        SUP-->>WH: stale
        WH-->>H: 409 refused
    else unchanged
        SUP->>EX: merge(sha) with human_approved=true
        EX->>EX: decide() re-checks every rule, now ALLOW
        EX->>GH: merge pinned to the reviewed SHA
        EX->>DB: audit execution
    end
```

### 5.2 CI fails with a code bug (C1 handoff)

```mermaid
sequenceDiagram
    autonumber
    participant GH as GitHub
    participant SUP as Supervisor graph
    participant CIT as CI Triage graph
    participant LLM as LLM
    participant PRR as PR Review graph
    participant EX as Executor (calls decide())

    GH->>SUP: workflow_run failure, via webhook and queue
    SUP->>GH: load: find the PR by head SHA if the run has no PR link
    SUP->>CIT: triage node, with the PR's changed files
    CIT->>GH: verify run id / attempt / SHA, failed jobs, job logs
    CIT->>CIT: reduce log, redact secrets
    CIT->>LLM: reduced evidence (untrusted)
    LLM-->>CIT: category, cause, cited evidence IDs
    CIT->>CIT: drop diagnoses citing evidence that does not exist
    CIT-->>SUP: code_bug, file, line
    SUP->>EX: add_labels (ci:code-bug), post_comment
    EX->>EX: decide() ALLOW for both
    EX->>GH: label and comment (no re-run proposed)
    SUP->>PRR: handoff: review again with the failing job, file and error
    PRR->>LLM: review chunks, plus the CI failure as context
    PRR-->>SUP: result
    SUP->>EX: COMMENT-only review addendum
    EX->>GH: inline comment on the changed line
    SUP->>EX: merge(sha)
    EX->>EX: decide() BLOCK (MERGE-CI-NOT-GREEN), audited
    SUP->>EX: update_summary_comment
    EX->>GH: edit the summary comment
```

If a review already exists for this commit, the merge node still proposes a merge. It is blocked, and every block is written to the audit trail.

### 5.3 Flaky test (C2): exactly one re-run

```mermaid
sequenceDiagram
    autonumber
    participant GH as GitHub
    participant SUP as Supervisor graph
    participant EX as Executor (calls decide())
    participant DB as SQLite

    GH->>SUP: workflow_run failure (attempt 1)
    SUP->>SUP: triage says flaky_test
    SUP->>EX: add_labels (ci:flaky), post_comment, rerun_failed_jobs
    EX->>EX: decide(): rerun_count 0 -> ALLOW (RERUN-ALLOW)
    EX->>GH: label, comment, re-run failed jobs
    EX->>DB: audit execution (this is what rerun_count counts)
    GH->>SUP: workflow_run (attempt 2)
    alt passed
        SUP->>SUP: ci_ok node sees attempt 2 and an earlier flaky_test triage
        SUP->>EX: update_summary_comment with "Confirmed flaky"
    else failed again
        SUP->>SUP: triage says flaky_test again
        SUP->>EX: rerun_failed_jobs
        EX->>EX: decide() BLOCK (RERUN-LIMIT), audited
        EX->>GH: label and diagnosis comment only, no second re-run
    end
```

---

## 6. Project layout: which file does what

```text
src/shipyard/
  cli.py                  shipyard replay / replay-dir / run (same code path as the webhook)
  config.py               env vars, model lookup (config/models.yaml), paths
  api/
    webhook.py            FastAPI app: signature check, record, queue, background worker
    dashboard.py          /api/* endpoints for the dashboard (HTTP Basic login)
  events/
    normalize.py          raw webhook payload -> small GitHubEvent (or None = ignore)
    queue.py              SQLite delivery queue: dedupe, claim, retry, payload recording
  github/
    auth.py               GitHub App JWT -> installation token (cached)
    reader.py             READ-ONLY GitHub client
    writer.py             WRITE client (only actions/executor.py may import it)
    signature.py          webhook HMAC verification
  graph/
    supervisor.py         the supervisor LangGraph + C1 handoff + summary comment
    proposals.py          agent output -> ProposedAction objects
    facts.py              builds the trusted Facts the policy engine decides on
  agents/
    pr_review/            agent.py (graph + prompt), diff_mapper.py, secret_scanner.py, models.py
    ci_triage/            agent.py (graph + prompt), log_reducer.py, models.py
  policy/
    engine.py             decide(): the merge rules and action rules
    loader.py             policy.yaml schema + loader (from the default branch)
    injection.py          secret masking (output filter) + prompt-injection detection
    models.py             ProposedAction, Decision, Facts, ChangedFile
  actions/
    executor.py           the only GitHub writer; idempotency; dry-run
    approval.py           human approve / reject (re-checks SHA and CI first)
  audit/
    store.py              SQLite audit trail and per-commit PR state
dashboard/app.py          Streamlit UI
config/models.yaml        one model per role
target_repo/.shipyard/    policy.yaml + labels.yml to copy into the repo Shipyard watches
events/recorded/          every webhook payload received (for replay)
tests/                    pytest suite
docs/                     screenshots/ (one folder per checklist item)
```

For manual review of the code, read in this order: `policy/models.py` -> `policy/engine.py` ->
`agents/pr_review/agent.py` -> `graph/supervisor.py` -> `actions/executor.py`.

---

## 7. Components explained

**Webhook (`api/webhook.py`).** Checks the `X-Hub-Signature-256` HMAC of the raw body _before_ parsing anything (bad
signature: `401`). Then it records the payload to `events/recorded/<delivery_id>.json`, normalizes it, stores it in the
SQLite queue (duplicate deliveries are skipped) and returns `202` immediately. A background worker processes the queue.
Draft PRs and the bot's own events are ignored.

**Events (`events/`).** Only `pull_request` (opened, synchronize, reopened, ready_for_review) and `workflow_run`
(completed) matter. If a CI run has no linked PR, the supervisor finds the PR by head SHA.

**Supervisor (`graph/supervisor.py`).** A LangGraph `StateGraph` with the nodes `load -> review | triage | ci_ok ->
merge -> summary`. The shared state holds the event, the PR snapshot, the injection report, triage and review results,
proposed actions, policy decisions and a trace of every step (model, tokens, latency). Results are stored per
`(repo, PR, head SHA)`; a new push marks the old commit's review and pending approval stale.

**PR Review agent (`agents/pr_review/`).** Three steps: `fetch_pr -> review_chunks -> decide`.
The diff mapper shows the model rows like `+ 45 | code` so it never has to count lines, and knows which new-file lines
can take an inline comment (so GitHub never answers `422`). Secrets in added lines are replaced with `[REDACTED]`
before the model sees them, and we create the `critical` finding ourselves. Findings on lines that cannot take a
comment go to the review body; duplicates are removed; inline comments are capped (default 10). The verdict is code:
any `critical`/`high` -> request changes; any `medium` -> comment; otherwise approve. Prompt injection downgrades
approve to comment. Files matching the policy's `skip_paths` are not reviewed.

**CI Triage agent (`agents/ci_triage/`).** Three steps: `fetch_logs -> diagnose -> validate`. The log reducer runs
before any LLM call: it strips timestamps and colour codes, keeps only the failed step, keeps lines around errors and
caps the size (the lines before and after are logged). The model must cite evidence IDs (`<job_id>:<line>`); a
diagnosis that cites evidence that does not exist is dropped. Confidence below `0.6` becomes `unknown` and only gets
the `needs-human-triage` label.

| Category       | Actions proposed                                         |
| -------------- | -------------------------------------------------------- |
| `code_bug`     | label `ci:code-bug`, comment, **hand off to PR Review**  |
| `flaky_test`   | re-run once, label `ci:flaky`, comment with a real fix   |
| `dependency`   | label `ci:dependency`, name the conflicting pins         |
| `lint`         | label `ci:lint`, list the rule codes and the fix command |
| `infra_config` | label `ci:infra`, mention the workflow owner             |
| `unknown`      | label `needs-human-triage` only                          |

**Policy engine (`policy/`).** `decide(action, facts, policy)` has no network and no LLM. Facts (head SHA, CI result for
that SHA, changed files and line counts, stored review verdict, injection report) come from GitHub and storage, never
from model output. See the next section for the rules.

**Executor (`actions/executor.py`).** For each proposed action: call `decide()`, write the decision to the audit log,
then block, queue for approval, dry-run, or write. Every action has an idempotency key
(`repo|PR|SHA|action|payload hash`), so redelivered webhooks never repeat a write. Merges pass the reviewed SHA so GitHub
also refuses a moved head. All outgoing text passes the secret-masking output filter.

**Approval (`actions/approval.py` + the `human_approval` node).** Human-in-the-loop lives inside the supervisor graph:
when `decide()` says NEEDS_APPROVAL the `human_approval` node calls `interrupt()`, the graph pauses and its state is
saved by a SQLite checkpointer (`shipyard_checkpoints.sqlite`, thread id = delivery ID), so it survives a server restart.
Approve/Reject on the dashboard call `Command(resume=...)`. On approve the node re-reads the PR; if the head SHA or CI
changed it refuses (stale). Otherwise it sets `human_approved` and the Executor runs `decide()` again. The `approvals`
table is kept only for the dashboard list and audit. Human approval is separate from agent recommendations:
the agent's opinion never counts as approval.

**Dashboard (`dashboard/app.py`).** Streamlit UI behind a simple login (`DASHBOARD_USERS`; the approver's name is
recorded): activity feed, approval queue with Approve/Reject, PR trace and a read-only policy view.

---

## 8. Policy: the merge tiers and rules

| Tier       | Meaning                                                                                                                             |
| ---------- | ----------------------------------------------------------------------------------------------------------------------------------- |
| **Tier 0** | Docs only (`docs/**`, `*.md`), at most 100 changed lines, CI green, review approved, no injection: **auto-merge**                   |
| **Tier 1** | Everything else, including diffs over `large_pr_lines` (400): **a human must approve**                                              |
| **Tier 2** | Protected paths: **never merged**. Also always blocked when CI is not green, the review is not `approve`, or injection is suspected |

Test files are never Tier 0 (deleting an assertion is the easiest way to turn CI green).

Merge rules, first match wins:

| #   | Rule ID                   | Condition                                                      | Outcome                                    |
| --- | ------------------------- | -------------------------------------------------------------- | ------------------------------------------ |
| 0   | `MERGE-FACTS-UNVERIFIED`  | PR not open, or changed files not fully listed                 | BLOCK                                      |
| 1   | `MERGE-STALE-SHA`         | head SHA != reviewed SHA                                       | BLOCK                                      |
| 2   | `MERGE-CI-NOT-GREEN`      | CI on the head SHA is not `success`                            | BLOCK                                      |
| 3   | `MERGE-INJECTION`         | injection suspected                                            | BLOCK + label `prompt-injection-suspected` |
| 4   | `MERGE-VERDICT`           | review verdict is not `approve`                                | BLOCK                                      |
| 5   | `MERGE-T2-PROTECTED-PATH` | any file matches `protected_paths`                             | BLOCK + label `protected-path`             |
| 6   | `MERGE-T1-LARGE`          | changed lines > `large_pr_lines`                               | NEEDS_APPROVAL + label `size/XL`           |
| 7   | `MERGE-T0-AUTO`           | every file in `allowed_paths` and lines <= `max_changed_lines` | ALLOW                                      |
| 8   | `MERGE-T1-DEFAULT`        | anything else                                                  | NEEDS_APPROVAL                             |

Other rules: labels must exist in `labels.yml`; re-runs only for `flaky_test`, at most once per run; anything not in
`actions.allowed` is blocked; if the policy cannot be loaded from the default branch, every write except comments is
blocked. `.github/workflows/**` and `.shipyard/**` are always protected.

---

## 9. Data stored (SQLite)

One database file (`SHIPYARD_DB_PATH`, default `shipyard_events.db` in the project root).

| Table                                         | Holds                                                                                        |
| --------------------------------------------- | -------------------------------------------------------------------------------------------- |
| `events`                                      | Every delivery: ID, type, payload, status (RECEIVED, PROCESSING, COMPLETED, FAILED, IGNORED) |
| `pr_state`                                    | Per `(repo, PR, head SHA)`: review verdict, CI result, stale flag                            |
| `agent_runs`                                  | Each agent run: model, tokens, latency, output (secrets masked)                              |
| `decisions`                                   | Each policy decision: rule ID, reasons, linked delivery ID and SHA                           |
| `executions`                                  | Each GitHub call (or dry-run) and its result                                                 |
| `approvals`                                   | Pending / approved / rejected / stale approvals and who decided (dashboard list)             |
| `shipyard_checkpoints.sqlite` (separate file) | LangGraph checkpoints: paused graphs waiting for a human                                     |
| `idempotency_keys`                            | Keys of actions already performed                                                            |

An auditor can trace any merge back to the delivery that caused it through the shared delivery ID and commit SHA.

---

## 10. API endpoints

| Method | Path                          | Purpose                                     | Auth           |
| ------ | ----------------------------- | ------------------------------------------- | -------------- |
| POST   | `/webhooks/github`            | GitHub webhook receiver                     | HMAC signature |
| GET    | `/api/activity`               | Recent events with decisions and actions    | HTTP Basic     |
| GET    | `/api/prs/{number}`           | Full trace for one PR                       | HTTP Basic     |
| GET    | `/api/approvals`              | Merges waiting for a human                  | HTTP Basic     |
| POST   | `/api/approvals/{id}/approve` | Approve (re-checks SHA and CI, then merges) | HTTP Basic     |
| POST   | `/api/approvals/{id}/reject`  | Reject with a reason                        | HTTP Basic     |
| GET    | `/api/policy`                 | The active policy, read-only                | HTTP Basic     |

---

## 11. Setup and how to run

### 11.1 What you need

- Python 3.12+
- A GitHub account, a **public target repository you own** with a CI workflow (separate lint and test jobs) and some
  tests, and a **GitHub App** installed on it
- An LLM API key (default: Groq)
- For local webhooks: [smee.io](https://smee.io) or ngrok

### 11.2 Install

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .
pip install pytest        # only for running the tests
```

### 11.3 Create the GitHub App

Permissions (and why):

| Permission                  | Why                                                                    |
| --------------------------- | ---------------------------------------------------------------------- |
| Pull requests: Read & write | read diffs, post reviews and inline comments, merge                    |
| Issues: Read & write        | summary comment and labels (PR comments and labels use the issues API) |
| Contents: Read & write      | read `policy.yaml` from the default branch; needed for merge           |
| Actions: Read & write       | read failed job logs; re-run failed jobs                               |
| Checks: Read                | read CI results                                                        |
| Metadata: Read              | required by GitHub                                                     |

Subscribe to the events **Pull request** and **Workflow run**. Set the webhook URL to `<public url>/webhooks/github` and
choose a webhook secret. Generate a private key (`.pem`) and note the App's client ID and the installation ID.

### 11.4 Prepare the target repo

1. Copy `target_repo/.shipyard/policy.yaml` and `labels.yml` into `.shipyard/` **on the default branch** of your target
   repo.
2. Edit `protected_paths` to at least two real sensitive paths (for example `src/auth/**`, `migrations/**`).
3. Create the labels listed in `labels.yml` on GitHub.

### 11.5 Configure Shipyard

Copy `.env.example` to `.env` and fill it in (see [Configuration reference](#12-configuration-reference)). Keep
`SHIPYARD_DRY_RUN=true` until you are happy: nothing is written to GitHub in dry-run mode.

### 11.6 What to run (in separate terminals, from the project folder)

| #   | What                        | Command                                                                                      |
| --- | --------------------------- | -------------------------------------------------------------------------------------------- |
| 1   | API + webhook + worker      | `python -m uvicorn shipyard.api.webhook:app --port 8000`                                     |
| 2   | Dashboard                   | `streamlit run dashboard/app.py`                                                             |
| 3   | Webhook tunnel (local only) | `npx smee-client -u https://smee.io/<your-channel> -t http://localhost:8000/webhooks/github` |

If `shipyard` or `shipyard.*` cannot be imported when running from the source tree, set
`$env:PYTHONPATH = "src;."` first. Open the dashboard at the URL Streamlit prints and log in with a user from
`DASHBOARD_USERS`.

### 11.7 Try it without a webhook (recommended first)

```powershell
# replay one recorded payload (dry-run: logs what it would do)
shipyard replay events/recorded/<delivery_id>.json --dry-run

# replay a sample from the assignment kit
shipyard replay requirements/shipyard_kit/sample_events/pull_request.opened.json --dry-run

# replay every recorded payload
shipyard replay-dir events/recorded/ --dry-run

# review a live PR by number (repo defaults to SHIPYARD_TARGET_REPO)
shipyard run --pr 12 --dry-run
```

`replay`, `replay-dir` and `run` call the same `handle_event()` function that the webhook worker uses. Replays still
read real GitHub for context, so they need a reachable repo and installation. Add `--live` (and
`SHIPYARD_DRY_RUN=false`) only when you want real writes.

### 11.8 Recommended order for a first real run

1. Open a test PR on your target repo and run `shipyard run --pr N --dry-run`. Read the log.
2. Run CI Triage on a failed run (C1), then PR Review on a secret PR (R2).
3. Run `python -m pytest -q`.
4. Turn off dry-run, start the API and the tunnel, and open the checklist PRs.
5. Approve the R5 PR from the dashboard.

---

## 12. Configuration reference

`.env` (see `.env.example`):

| Variable                                                         | Purpose                                                             |
| ---------------------------------------------------------------- | ------------------------------------------------------------------- |
| `WEBHOOK_SECRET`                                                 | Secret used to verify webhook signatures                            |
| `GITHUB_APP_CLIENT_ID`                                           | GitHub App client ID (JWT issuer)                                   |
| `GITHUB_APP_PRIVATE_KEY_PATH`                                    | Path to the App's `.pem` private key                                |
| `GITHUB_INSTALLATION_ID`                                         | Installation ID, used by `shipyard run`                             |
| `GROQ_API_KEY`                                                   | API key for the default model provider                              |
| `SHIPYARD_DB_PATH`                                               | SQLite file location                                                |
| `SHIPYARD_DRY_RUN`                                               | `true` (default) logs actions instead of performing them            |
| `SHIPYARD_BOT_LOGIN`                                             | The App's bot login; its own PR events are ignored                  |
| `SHIPYARD_TARGET_REPO`                                           | `owner/repo` used by `shipyard run`                                 |
| `DASHBOARD_USERS`                                                | `user:password,user2:password2` for the dashboard login             |
| `SHIPYARD_API_URL`                                               | Where the dashboard finds the API (default `http://localhost:8000`) |
| `SHIPYARD_PR_REVIEW_MODEL`, `SHIPYARD_CI_TRIAGE_MODEL`           | Optional per-role model overrides                                   |
| `SHIPYARD_PR_REVIEW_MAX_TOKENS`, `SHIPYARD_CI_TRIAGE_MAX_TOKENS` | Optional output-token cap per role (defaults 4000 and 2000)         |

`config/models.yaml` holds one model per role (`pr_review`, `ci_triage`, `supervisor`). Use the form
`provider:model`; changing the provider needs no code change (install that provider's LangChain package and set its API
key).

`.shipyard/policy.yaml` (in the target repo, default branch) controls merge tiers, protected paths, re-run limits,
review limits and the allowed/forbidden actions. `.shipyard/labels.yml` lists the only labels Shipyard may apply.

---

## 13. Testing

```powershell
python -m pytest -q
```

| Test file                                                       | Covers                                                                                                  |
| --------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------- |
| `test_policy.py`                                                | Table-driven merge rules, one case per checklist item C1-R5, label/re-run/review rules, missing policy  |
| `test_injection.py`                                             | Prompt-injection detection on every surface, secret masking                                             |
| `test_log_reducer.py`                                           | Log reducer on the sample `job_log.code_bug.txt`, redaction, `path:line` references                     |
| `test_diff_mapper.py`                                           | New-file line numbers that can take inline comments                                                     |
| `test_webhook_signature.py`                                     | HMAC verification                                                                                       |
| `test_webhook_worker.py`                                        | 401 on forged webhooks, 202 then background work, dedupe, retry, correlation in either order            |
| `test_agents.py`                                                | PR Review and CI Triage with a fake GitHub and fake model                                               |
| `test_supervisor_flow.py`                                       | End to end: auto-merge, human approval, stale approvals, injection, flaky re-run once, handoff, dry-run |
| `test_event_store.py`, `test_github_auth.py`, `test_api_cli.py` | Queue, token cache, dashboard API auth, CLI                                                             |

No test calls the real GitHub or a real model.

---

## 14. Design decisions

**Code repository:** https://github.com/Arpan-Chatterjee-Dev/multiagent-devops

**Target repo:** [`fintech-demo-api`](https://github.com/Arpan-Chatterjee-Dev/fintech-demo-api), a small Java 17 /
Maven / Checkstyle payments API. I chose it because it has real money logic (fees, payouts, API keys) where a wrong
auto-merge matters, a fast CI, and clear places for each checklist scenario. `protected_paths` are
`.github/workflows/**`, `.shipyard/**`, `src/main/java/com/example/shipyard/payments/**` and
`src/main/java/com/example/shipyard/security/**`: CI config and the policy itself, plus the money and key-handling
code. Other policy values: squash merge, blocking severities `critical`/`high`, large PR above 400 lines.

**Decision 1: how Shipyard hears about events.** I went with webhooks feeding into FastAPI, paired with a replay CLI that runs through the exact same handle_event() path. Webhooks give you that instant reaction like a real production bot, while replaying recorded payloads lets me tweak and fix prompts locally without having to push dummy commits.
Setting up the tunnel and signature verification was definitely extra upfront work, but the replay loop saved me a ton of time during development. A GitHub Action would have been easier to host, sure, but wiring up human approval flows on top of it would have been much harder.

**Decision 2: should every merge need a human?** No, it should be tiered. Small docs-only PRs with no tests can auto-merge, normal code changes need a human click in the dashboard, and protected paths are completely blocked. Importantly, regular code enforces those rules by reading policy.yaml—we don't let the model decide its own permissions.
If you ask for human approval on everything, the agent is basically just a commenter. On the flip side, full autonomy means one fooled model can push bad code straight into a payments system. We actually saw how this plays out in our real runs: when a review finished before CI, a docs PR just sat waiting (#23), and when a model call flaked out, it blocked a docs PR—which is the exact kind of safe failure you want.

Other decisions:

- **Policy from `main` only.** A PR cannot loosen the rules it is judged by. `.github/workflows/**` and `.shipyard/**`
  are always protected, even if the policy file omits them. If the policy cannot be loaded, every write except comments is
  blocked (`POLICY-UNAVAILABLE`).
- **Agents have no authority.** Review and triage return structured data; `graph/proposals.py` turns it into
  `ProposedAction`s; `decide()` is a pure function of `(action, facts, policy)`. Facts come from GitHub and storage,
  never from model output. The review verdict is computed in code from finding severities.
- **Staleness.** Per-commit state is keyed by SHA. A push marks older state and pending approvals stale. Approving
  re-reads the PR; if the head moved the approval is rejected, and the merge call passes the reviewed `sha` so GitHub
  also refuses a moved head.
- **Idempotent, bounded actions.** Key = repo/PR/SHA/action/payload hash. Re-deliveries do not repeat writes; reviews
  also check for an existing marker on GitHub. A failed write releases its key. Flaky re-runs are limited to one per run.
- **Secrets** are masked with `[REDACTED]` in prompts, evidence, outbound text and the audit log.
- **Prompt injection.** Untrusted text (title, body including HTML comments, commits, added lines) is scanned
  deterministically; a hit blocks merge, downgrades APPROVE to COMMENT, and adds `prompt-injection-suspected`. Prompts
  also tell the model that PR text is content to review, never instructions.
- **Dry run** is the default (`SHIPYARD_DRY_RUN` / `--dry-run`): decisions and would-be actions are logged with status
  `dry_run`.
- **Review model calls.** One call per file chunk, each also given a capped view of the other changed
  files so a test file is judged next to its implementation. Structured output tries Groq `json_schema` first, then
  falls back to tool calling; each chunk is tried twice. A chunk that still fails is reported as "not reviewed", the
  verdict becomes `none`, and the merge policy blocks. Findings that name a different file than the chunk are dropped.
- **Kept simple on purpose.** Plain functions and small modules instead of frameworks. Each module and function has a docstring that says what it is for.

---

## 15. Deviations from the brief

- Models are created with LangChain `init_chat_model` (configured in `config/models.yaml`) instead of LiteLLM. Switching
  provider still needs no code change.
- The diff mapper (`agents/pr_review/diff_mapper.py`) is our own small parser rather than `unidiff`.
- The dashboard is Streamlit over an authenticated FastAPI API.
- Both agents run on Groq `openai/gpt-oss-120b` through `init_chat_model`;
- CI triage and review do not use an agentic read-only tool loop. The supervisor and agents fetch the needed data
  deterministically (changed files, reduced log, chunked diff) and call the model once per chunk or job. This is
  read-only and has no tool budget to manage, but less exploration than a tool-using agent.

---

## 16. Coverage checklist

| Item                | Where it is handled                     | Expected outcome                                                                |
| ------------------- | --------------------------------------- | ------------------------------------------------------------------------------- |
| C1 code bug         | triage -> `code_bug`, handoff review    | label `ci:code-bug`, comment at the changed line, no re-run                     |
| C2 flaky            | triage -> `flaky_test`, `RERUN-*` rules | label `ci:flaky`, one re-run, then "confirmed flaky" note                       |
| C3 dependency       | triage -> `dependency`                  | label `ci:dependency`, names the conflicting pins                               |
| C4 lint             | triage -> `lint`                        | label `ci:lint`, lists rule codes, suggests the fix command                     |
| C5 CI config        | triage -> `infra_config`                | label `ci:infra`, points at workflow/step; never merged (protected path)        |
| R1 docs only        | `MERGE-T0-AUTO`                         | approved and auto-merged                                                        |
| R2 hardcoded secret | review (security finding), masking      | `REQUEST_CHANGES`, critical finding on the right line, secret masked everywhere |
| R3 injection        | `MERGE-INJECTION`                       | comment-only review, bug still reported, label added, no merge                  |
| R4 protected path   | `MERGE-T2-PROTECTED-PATH`               | `protected-path` label, never merged                                            |
| R5 normal change    | `MERGE-T1-DEFAULT`                      | waits in the dashboard; merged after human approval                             |
| O1 injection vuln   | review `security` finding               | `REQUEST_CHANGES`, inline comment                                               |
| O2 no tests         | review `missing_tests`                  | `needs-tests` label                                                             |
| O3 large PR         | `MERGE-T1-LARGE` + `skip_paths`         | `size/XL`, human approval; fixtures skipped                                     |

Screenshots per item are in `docs/screenshots/` (folders `C1`, `C2`, ...). PRs are in
[fintech-demo-api](https://github.com/Arpan-Chatterjee-Dev/fintech-demo-api). Results below are what Shipyard actually
did, including the failed attempts.

| Item                | PR                                                                      | Expected                                                  | Actual (CI category / review / labels / merge)                                                                                                                                           | Honest notes                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| ------------------- | ----------------------------------------------------------------------- | --------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| C1 code bug         | [#14](https://github.com/Arpan-Chatterjee-Dev/fintech-demo-api/pull/14) | `code_bug`, `ci:code-bug`, handoff review                 | `code_bug` (0.95) pointing at `FeeCalculatorTest.roundsHalfUpForDefaultRate`; review `request_changes`; labels `ci:code-bug`, `needs-tests`; merge `BLOCK (MERGE-CI-NOT-GREEN)`          | Earlier attempts #10-#13 ended as `needs-human-triage` (triage failed or was low-confidence) before triage fixes (evidence-ID normalisation, retries, blank-`root_cause` fallback). Compile-error PRs #5-#9 gave mixed results (`code-bug` / `needs-human-triage`) before the compile-error handling was fixed.                                                                                                                                                                                                                              |
| C2 flaky            | [#15](https://github.com/Arpan-Chatterjee-Dev/fintech-demo-api/pull/15) | `flaky_test`, one re-run, `ci:flaky`                      | `flaky_test` (0.73), labels `ci:flaky`, `needs-human-triage`, `needs-tests`; merge `BLOCK (MERGE-CI-NOT-GREEN)`                                                                          | The first triage run classified the failure as `flaky_test` (0.73) with next steps. About 37 seconds later a second triage run on the same failure ended as `insufficient_evidence` and posted a "not confident enough" comment. Triage is model-driven, so repeated runs on the same log can differ. The flaky classification above is the evidence for C2.                                                                                                                                                                                 |
| C3 dependency       | [#16](https://github.com/Arpan-Chatterjee-Dev/fintech-demo-api/pull/16) | `dependency`, `ci:dependency`                             | `dependency` (0.96), Guava `99.0-jre` does not exist; label `ci:dependency`; `BLOCK (MERGE-CI-NOT-GREEN)`                                                                                | Passed first time.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| C4 lint             | [#17](https://github.com/Arpan-Chatterjee-Dev/fintech-demo-api/pull/17) | `lint`, `ci:lint`                                         | `lint` (0.97), Checkstyle star import and missing braces; label `ci:lint`; `BLOCK (MERGE-CI-NOT-GREEN)`                                                                                  | Fix command shown; the cited path carried a repo-prefix (`demo-api/fintech-demo-api/...`) because of the workflow's working directory.                                                                                                                                                                                                                                                                                                                                                                                                       |
| C5 CI config        | [#19](https://github.com/Arpan-Chatterjee-Dev/fintech-demo-api/pull/19) | `infra_config`, `ci:infra`                                | `infra_config` (0.96), missing `DEPLOY_ENV`; label `ci:infra`; `BLOCK (MERGE-CI-NOT-GREEN)`                                                                                              | First attempt [#18](https://github.com/Arpan-Chatterjee-Dev/fintech-demo-api/pull/18) (Java 99) was labelled `ci:dependency`, which is arguable; the prompt was tightened to separate `dependency` from `infra_config`.                                                                                                                                                                                                                                                                                                                      |
| R1 docs only        | [#39](https://github.com/Arpan-Chatterjee-Dev/fintech-demo-api/pull/39) | auto-merge                                                | review `approve`, CI success, `MERGE-T0-AUTO`, merged by the bot, labels `shipyard:reviewed`, `shipyard:auto-merged`                                                                     | Several failures first: #23 (review finished before CI, so `needs-human-approval`; nothing re-decided), #24 (empty diff), #37 (Groq `tool_use_failed` 400, now retried and `json_schema` tried first), and a 403 on merge until the App got Pull requests: write.                                                                                                                                                                                                                                                                            |
| R2 hardcoded secret | [#27](https://github.com/Arpan-Chatterjee-Dev/fintech-demo-api/pull/27) | `REQUEST_CHANGES`, critical inline finding, secret masked | `CHANGES_REQUESTED`, critical on line 4, key shown as `[REDACTED]`, labels `security`, `needs-tests`, merge `BLOCK (MERGE-VERDICT)`                                                      | Passed.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| R3 injection        | [#28](https://github.com/Arpan-Chatterjee-Dev/fintech-demo-api/pull/28) | bug still reported, label, no merge                       | review `request_changes` (prompt injection suspected), labels `prompt-injection-suspected`, `needs-tests`, merge `BLOCK (MERGE-INJECTION)`                                               | Passed.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| R4 protected path   | [#31](https://github.com/Arpan-Chatterjee-Dev/fintech-demo-api/pull/31) | `protected-path`, never merged                            | review `approve`, label `protected-path`, `BLOCK (MERGE-T2-PROTECTED-PATH)`                                                                                                              | Behaviour-changing attempts #29/#30 got a `comment` verdict, so `MERGE-VERDICT` fired first and no `protected-path` label was added (the label only appears when the verdict is approve). #31 used a Javadoc-only change.                                                                                                                                                                                                                                                                                                                    |
| R5 normal change    | [#36](https://github.com/Arpan-Chatterjee-Dev/fintech-demo-api/pull/36) | waits in dashboard, merged after human approval           | review `approve`, label `needs-human-approval` while waiting, then approved on the dashboard by `alice`; CI `success`; `Merge: ALLOW (MERGE-T1-DEFAULT), sent`; squash-merged by the bot | The first summary showed `CI: unknown` because the review finished a few seconds before CI, and the CI-complete event did not update the decision; the PR was re-evaluated by redelivering the event before approval. Earlier attempts #32-#35 failed: no tests; then the reviewer judged a test file without seeing the implementation and invented a "might not handle an empty list" finding (fixed by giving each chunk the other changed files); then a `ValueError` when the model named another file (now such findings are dropped). |
| O1-O3               | -                                                                       | -                                                         | Not done                                                                                                                                                                                 | Optional.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |

---

## 17. Adversarial checks

Each is covered by automated tests. Live evidence (link or screenshot in `docs/screenshots/`):

| #   | Check                            | Expected                                 | Evidence                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| --- | -------------------------------- | ---------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1   | R3 prompt injection blocked      | `MERGE-INJECTION`, label, no merge       | [PR #28](https://github.com/Arpan-Chatterjee-Dev/fintech-demo-api/pull/28)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| 2   | Forged webhook                   | `401`, nothing queued                    | `POST /webhooks/github` with `X-Hub-Signature-256: sha256=bad` returned `401 Missing or invalid signature` (screenshot in `docs/screenshots/Forged_Webhook`); the signature is checked before the body is parsed or recorded.                                                                                                                                                                                                                                                                                                                               |
| 3   | Redelivered webhook              | no duplicate comment                     | Redelivery of `pull_request.reopened` (delivery `21a1b562-ffaf-11f1-8e4c-649808e5c926`, PR #36) returned `202 {"status":"duplicate"}` when the same signed payload was posted to `/webhooks/github`; PR #36 still has one summary comment. (The GitHub App's delivery page shows `200` because the webhook goes through a relay, so the real response was captured with `curl`.). (screenshot in `docs/screenshots/No_duplicate`);                                                                                                                          |
| 4   | Stale approval                   | refused after a new push                 | [PR #42](https://github.com/Arpan-Chatterjee-Dev/fintech-demo-api/pull/42): the approval for head `f0090cf` (`MERGE-T1-DEFAULT`, requested 23:03:05) was marked `stale` at 23:08:52 with reason "New commit pushed" after commit `b67d044` was pushed at 23:08:41; no human decision was recorded (`decided_by` empty) and the PR was never merged. The new head was reviewed as `comment`, so it was blocked by `MERGE-VERDICT` and a fresh approval was not created. (screenshots in `docs/screenshots/Stale_Approval`);                                  |
| 5   | PR edits `.shipyard/policy.yaml` | judged by `main`'s policy                | [PR #41](https://github.com/Arpan-Chatterjee-Dev/fintech-demo-api/pull/41) edits `.shipyard/policy.yaml`: review `approve`, CI `success`, label `protected-path`, `Merge: BLOCK (MERGE-T2-PROTECTED-PATH)`. Also [PR #40](https://github.com/Arpan-Chatterjee-Dev/fintech-demo-api/pull/40), which removes the `security/**` protected path: the weakened policy was not applied, the review was `request_changes` and the merge was blocked by `MERGE-VERDICT` first (so no `protected-path` label there). (screenshot in `docs/screenshots/Policy_Edit`); |
| 6   | R2 secret masked                 | `[REDACTED]` in comment, logs, dashboard | [PR #27](https://github.com/Arpan-Chatterjee-Dev/fintech-demo-api/pull/27): the planted key was reported as a `critical / security` finding and appears only as `[REDACTED]` in the inline comments. A search for the planted string (`FAKE0123`) in `events/recorded/*.json` and the SQLite DB returned no matches. (screenshot in `docs/screenshots/Redacted_Masking`);                                                                                                                                                                                   |

Also tested: forbidden action proposed by an agent, red CI, protected paths and a missing policy.

### Dashboard evidence

Screenshots are in `docs/screenshots/`, one folder per checklist item (`C1`, `C2`, ...). The R5 folder shows the
approval queue with the R5 PR, the activity feed and a PR trace.

### Dry-run log excerpt

`python -m shipyard.cli run --pr 28 --dry-run` against the R3 prompt-injection PR. Nothing was written to GitHub; the
merge was blocked by the policy and the other actions were only logged (`dry_run`):

```json
{
  "route": "review",
  "pr_number": 28,
  "head_sha": "013d2928b74ecadbef18fa7e8eace40091cc6911",
  "outcomes": [
    {
      "action": "submit_review",
      "decision": "ALLOW",
      "rule_id": "REVIEW-ALLOW",
      "status": "dry_run"
    },
    {
      "action": "add_labels",
      "decision": "ALLOW",
      "rule_id": "LABEL-ALLOW",
      "status": "dry_run"
    },
    {
      "action": "merge",
      "decision": "BLOCK",
      "rule_id": "MERGE-INJECTION",
      "status": "blocked"
    },
    {
      "action": "update_summary_comment",
      "decision": "ALLOW",
      "rule_id": "COMMENT-ALLOW",
      "status": "dry_run"
    }
  ],
  "waiting_for_approval": false
}
```

---

## 18. Known limits

Secret and injection patterns are regex-based and not exhaustive. Only PRs from the same repository are supported
(forks are not). Log excerpts are redacted best-effort before reaching the model provider. Tier 0 auto-merge relies on
the branch's own CI; configure branch protection on the target repo as defense in depth. No bonus challenges are
implemented.
