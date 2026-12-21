# Shipyard

## PR Review specialist

The existing `code_review(event)` entry point invokes a read-only LangGraph specialist:

```text
validate_input → fetch_and_prepare → review_chunk (repeat) → aggregate_findings → revalidate_sha
```

The graph uses the existing GitHub App authentication and normalized event. It checks the head SHA before and after collecting metadata, paginated file patches, and commit messages, and checks again after review. LangChain formats JSON-encoded untrusted content and requests structured Pydantic findings from Groq. The LLM has no tools and cannot authorize a merge. Set `SHIPYARD_PR_REVIEW_MODEL` to override the current `openai/gpt-oss-120b` model; the existing `GROQ_API_KEY` supplies authentication.

`ReviewLimits` controls the character budget per patch chunk, total chunks, metadata size, and optional skip paths. A file counts as reviewed only after all its chunks succeed. A mismatch with GitHub's changed-file count, a skipped file, a missing patch, or an invalid model response prevents approval. Binary patches are reported as binary when identifiable; omitted patches without a binary marker are reported as missing rather than guessed. Regex-based secret and injection checks are not exhaustive. Run `python -m pytest -q` from the project directory in its virtual environment to test with mocked GitHub and model calls.

## Webhook and SQLite worker

From the project root, run `python -m uvicorn service.main:app` in the project virtual environment. Configure `WEBHOOK_SECRET`, the existing GitHub App credentials, and `GROQ_API_KEY` before accepting live deliveries. Set `SHIPYARD_DB_PATH` in the process environment to point at a private writable database, rather than using the repository's default database file for live data.

`POST /webhooks/github` (or the legacy `/github/events`) verifies the signature, validates the event shape, and stores the delivery before returning `202`. The application's lifespan worker polls SQLite; it can recover unfinished deliveries after their claims expire. Work is bounded by a ten-minute timeout and an eleven-minute claim lease. `COMPLETED` and `IGNORED` deliveries are terminal. Redeliver an identical `FAILED` delivery to retry it, or call `service.event_store.retry_event(delivery_id)` locally; failures are not retried in a tight loop.

PR status is keyed by repository, PR number, and head SHA. Migration copies valid old rows and retains the old table as `pull_request_status_legacy`. A workflow with no uniquely identified PR stays in the event store, discoverable via `list_unlinked_workflows(repository, head_sha)`; it is not applied to a PR by guessing from the SHA alone. Keep the database private because it contains raw signed payloads. The single CI status field is informational in this phase; required-workflow and rerun ordering rules are not implemented here.

## CI Triage specialist (standalone)

Call `await triage_ci(event)` from `agents.CI_Triage_Agent` with the existing normalized `GitHubEvent`. The graph verifies a completed, failed workflow's repository, run ID, attempt, and head SHA before listing jobs for that attempt. A PR association is optional. CI Triage is not dispatched by the webhook worker and does not persist results in SQLite.

```text
validate_event → fetch_attempt_and_jobs → collect_evidence
               → diagnose_job (repeat) → validate_and_aggregate
```

The reader uses the existing GitHub App installation token (Actions: read) for GitHub API calls. It prefers individual failed-job logs, with a bounded ZIP fallback from the verified attempt only when the missing job can be matched unambiguously by name. Redirect requests run without the installation token. `TriageLimits` bounds job enumeration, downloads, archive handling, model input, and network/model time. Deterministic extraction and best-effort redaction run before a tool-free LangChain model call. Configure `GROQ_API_KEY` and optionally `SHIPYARD_CI_TRIAGE_MODEL` for the default model adapter. Excerpts sent to the provider and returned in the result may still contain sensitive material; use only with logs approved for that processing.

`CiTriageResult` contains the workflow identity, classified root-cause hypotheses, confidence, redacted log evidence, log-derived source references, remediation advice, and job coverage with typed gaps. Source references are not verified against repository files. Status semantics:

- `complete`: at least one evidence-cited diagnosis and no detected coverage gaps.
- `partial`: at least one evidence-cited diagnosis and a coverage gap, including a failed model response or incomplete job enumeration.
- `insufficient_evidence`: no supported diagnosis and no GitHub/model error that prevented assessment.
- `github_error` or `model_error`: no supported diagnosis and that stage prevented some or all assessment; GitHub errors take precedence when both occurred.
- `not_applicable` or `invalid_input`: the event is outside this specialist's scope or lacks valid workflow identity.

Remediation is plain-text advice only. CI Triage cannot modify code, write to GitHub, or rerun workflows. Run `python -m pytest -q tests/test_ci_triage_graph.py` for the focused mocked suite.

## Supervisor (standalone)

Call `await coordinate(event)` from `agents.Supervisor_Agent` with a normalized `GitHubEvent`. To combine two deliveries, pass the first invocation's `SupervisorResult` as `prior` to the second: `await coordinate(second_event, prior=first_result)`. This works for either PR-first or CI-first delivery. The Supervisor does not retain results, deduplicate calls, or change the existing webhook worker or SQLite schema.

The LangGraph validates the event, checks correlation, routes to `code_review()` for supported PR actions or `triage_ci()` for completed failures, then validates and combines the typed results. It reuses counterpart results from `prior` only for the same repository, PR number, and head SHA. CI results must match the exact workflow run and attempt. If the same context and run already have a newer attempt, the Supervisor skips triage, marks the incoming delivery `stale` with an `older_attempt` gap, and reports the retained newer attempt and its evidence. The delivery ID still identifies the incoming delivery. A failed workflow with no PR number can still be triaged, but it is not linked to a PR by matching SHA alone. The caller must resolve the association authoritatively before requesting a linked result.

PR Review coverage is complete only when the reviewed and current SHAs match the event, no files were skipped, and the known expected file count matches the unique reviewed-file list. A verified zero-file review counts as complete; an unknown count does not.

`SupervisorResult` includes event and workflow identity, the observed conclusion when available, nested specialist results, per-specialist states, overall orchestration status, typed gaps, a summary, and proposed follow-ups. `complete` means all applicable analysis in this invocation and its matching context is complete; it does not mean the workflow passed, required checks are satisfied, or a merge is authorized. `partial` retains available analysis despite gaps. `incomplete`, `failed`, and `stale` distinguish unavailable analysis, errors, and outdated or mismatched results; unsupported events return `not_applicable`, and malformed events return `invalid_input`. The caller supplies the context; there is no global run ordering, current-head lookup by the Supervisor, or approval decision. Policy enforcement, GitHub writes, merge logic, and human approvals remain out of scope.
