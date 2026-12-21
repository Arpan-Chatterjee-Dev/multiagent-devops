import asyncio
import io
import zipfile
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from langchain_core.runnables import RunnableLambda

from agents import CI_Triage_Agent, ci_logs
from agents.CI_Triage_Agent import CiTriageResult, DiagnosisDraft, JobAssessment, triage_ci
from agents.ci_evidence import extract_evidence
from agents.ci_logs import GitHubCIReader, Job, JobLog, LogLimit, LogUnavailable, TriageLimits
from service.main import GitHubEvent, WorkflowEvent


SHA = "a" * 40
REPO = "example/repo"
BASE = f"/repos/{REPO}/actions"


def event(conclusion="failure"):
    return GitHubEvent(delivery_id="one", kind="workflow_run", repo=REPO, installation_id=1,
                       workflow_event=WorkflowEvent(action="completed", status="completed", conclusion=conclusion,
                                                    run_id=10, run_attempt=2, head_sha=SHA))


def attempt():
    return {"repository": {"full_name": REPO}, "id": 10, "run_attempt": 2, "head_sha": SHA,
            "status": "completed", "conclusion": "failure"}


def job(number, *, name=None, conclusion="failure", run_attempt=2):
    return Job(id=number, name=name or f"job{number}", status="completed", conclusion=conclusion,
               run_id=10, run_attempt=run_attempt, head_sha=SHA)


def reader(*jobs):
    return Mock(attempt=AsyncMock(return_value=attempt()), jobs=AsyncMock(return_value=(list(jobs), False, len(jobs))),
                job_log=AsyncMock(return_value=b"src/lib.py:12:3: error: missing import\n"),
                attempt_logs=AsyncMock(side_effect=LogUnavailable))


async def assess(items):
    return JobAssessment(diagnoses=[DiagnosisDraft(category="compilation", root_cause="An import is missing",
                                                  confidence="high", evidence_ids=[items[0].id],
                                                  remediation=["Check that the module is imported."])])


def run(api, model=None, *, incoming=None, limits=None):
    model = model or Mock(assess=AsyncMock(side_effect=assess))
    return asyncio.run(triage_ci(incoming or event(), reader=api, diagnoser=model, limits=limits))


def zip_logs(*entries):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, body in entries:
            archive.writestr(name, body)
    return buffer.getvalue()


@pytest.mark.parametrize("conclusion", ["success", "cancelled", None])
def test_non_failure_does_not_call_github(conclusion):
    api = reader()
    assert run(api, incoming=event(conclusion)).status == "not_applicable"
    api.attempt.assert_not_called()


@pytest.mark.parametrize(("key", "value"), [
    ("repository", {"full_name": "other/repo"}), ("id", 11), ("run_attempt", 3), ("head_sha", "b" * 40),
    ("conclusion", "success"),
])
def test_attempt_mismatch_never_lists_jobs_or_reads_logs(key, value):
    api = reader(job(1))
    api.attempt.return_value[key] = value
    assert run(api).status == "github_error"
    api.attempt.assert_awaited_once_with(REPO, 10, 2)
    api.jobs.assert_not_called()
    api.job_log.assert_not_called()
    api.attempt_logs.assert_not_called()


def test_mismatched_job_never_drives_log_request():
    api = reader(job(1, run_attempt=3))
    assert run(api).status == "github_error"
    api.job_log.assert_not_called()


def test_paginates_fetches_only_failed_jobs_and_needs_no_pr():
    api = reader()
    api.jobs.side_effect = [([job(1, conclusion="success")], True, 2), ([job(2)], False, 2)]
    result = run(api)
    assert result.status == "complete"
    assert result.pr_number is None
    assert result.run_attempt == 2
    assert [call.args for call in api.jobs.await_args_list] == [(REPO, 10, 2, 1), (REPO, 10, 2, 2)]
    assert result.coverage.failed_job_ids == result.coverage.analyzed_job_ids == [2]
    assert result.diagnoses[0].source_references[0].model_dump() == {"path": "src/lib.py", "line": 12, "column": 3}
    assert CiTriageResult.model_validate_json(result.model_dump_json()) == result
    api.job_log.assert_awaited_once_with(REPO, 2, TriageLimits().job_bytes)
    api.attempt_logs.assert_not_called()


@pytest.mark.parametrize("truncated", [True, False])
def test_incomplete_job_enumeration_is_partial(truncated):
    api = reader(job(1))
    api.jobs.return_value = ([job(1)], truncated, 2)
    result = run(api, limits=TriageLimits(max_pages=1))
    assert result.status == "partial"
    assert result.coverage.job_enumeration_incomplete
    assert result.coverage.gaps[0].reason == ("budget_exhausted" if truncated else "github_error")


def test_archive_used_once_only_for_missing_logs():
    api = reader(job(1), job(2))
    api.job_log.side_effect = [b"src/lib.py:12: error: missing import", LogUnavailable()]
    api.attempt_logs.side_effect = None
    api.attempt_logs.return_value = zip_logs(("0_job1.txt", "error: ignored archive copy"),
                                             ("1_job2.txt", "src/test.py:4: error: missing import"))
    result = run(api)
    assert result.status == "complete"
    assert [item.source for item in result.evidence] == ["job_log", "attempt_archive"]
    assert result.diagnoses[0].job_ids == [1, 2]
    assert len(result.diagnoses[0].evidence_ids) == 2
    api.attempt_logs.assert_awaited_once_with(REPO, 10, 2, TriageLimits().archive_bytes)


@pytest.mark.parametrize("case", ["duplicate_job", "duplicate_entry", "expanded_bytes", "entries", "download"])
def test_archive_rejects_ambiguous_or_oversize_fallback(case):
    api = reader(job(1), job(2, name="job1", conclusion="success")) if case == "duplicate_job" else reader(job(1))
    api.job_log.side_effect = LogUnavailable
    api.attempt_logs.side_effect = None
    entries = [("0_job1.txt", "error: incomplete configuration")]
    if case in {"duplicate_entry", "entries"}:
        entries.append(("1_job1.txt", "error: other cause"))
    api.attempt_logs.return_value = zip_logs(*entries)
    limits = TriageLimits(**{"expanded_bytes": {"archive_expanded_bytes": 10}, "entries": {"archive_entries": 1},
                            "download": {"archive_bytes": 10}}.get(case, {}))
    result = run(api, limits=limits)
    assert result.status == "insufficient_evidence"
    assert not result.evidence


def test_partial_model_failure_and_total_model_failure():
    async def flaky(items):
        if items[0].job_id == 2:
            raise RuntimeError("model unavailable")
        return await assess(items)

    model = Mock(assess=AsyncMock(side_effect=flaky))
    result = run(reader(job(1), job(2)), model)
    assert result.status == "partial"
    assert result.coverage.analyzed_job_ids == [1]
    assert result.coverage.gaps[0].model_dump() == {"job_id": 2, "reason": "model_error"}
    assert run(reader(job(2)), model).status == "model_error"


def test_distinct_causes_and_job_budget_are_reported():
    async def diagnose(items):
        if items[0].job_id == 1:
            return await assess(items)
        return JobAssessment(diagnoses=[DiagnosisDraft(category="test_failure", root_cause="An assertion failed",
                                                      confidence="medium", evidence_ids=[items[0].id])])

    api = reader(job(1), job(2), job(3))
    result = run(api, Mock(assess=AsyncMock(side_effect=diagnose)), limits=TriageLimits(max_jobs=2))
    assert result.status == "partial"
    assert [item.category for item in result.diagnoses] == ["compilation", "test_failure"]
    assert result.coverage.gaps[0].model_dump() == {"job_id": 3, "reason": "budget_exhausted"}
    assert [call.args[1] for call in api.job_log.await_args_list] == [1, 2]


def test_default_langchain_adapter_sends_only_redacted_evidence(monkeypatch):
    async def inspect_prompt(prompt):
        messages = prompt.to_messages()
        assert "untrusted data" in messages[0].content
        assert "raw-secret-value" not in messages[1].content
        assert "[REDACTED]" in messages[1].content
        return JobAssessment(diagnoses=[DiagnosisDraft(category="configuration", root_cause="Authorization failed",
                                                      confidence="medium", evidence_ids=["1:1"])])

    groq = Mock()
    groq.return_value.with_structured_output.return_value = RunnableLambda(inspect_prompt)
    monkeypatch.setattr(CI_Triage_Agent, "ChatGroq", groq)
    api = reader(job(1))
    api.job_log.return_value = b"error: Authorization failed (Bearer raw-secret-value)"
    result = asyncio.run(triage_ci(event(), reader=api))
    assert result.status == "complete"
    groq.return_value.with_structured_output.assert_called_once_with(JobAssessment)


def test_rejects_fabricated_citations_and_handles_ambiguous_logs():
    model = Mock(assess=AsyncMock(return_value=JobAssessment(diagnoses=[
        DiagnosisDraft(category="dependency", root_cause="Fake cause", confidence="high", evidence_ids=["99:1"]),
    ])))
    assert run(reader(job(1)), model).status == "model_error"
    api = reader(job(1))
    api.job_log.return_value = b"##[error]Process completed with exit code 1."
    model.assess.reset_mock()
    assert run(api, model).status == "insufficient_evidence"
    model.assess.assert_not_called()


def test_deterministic_redaction_and_line_references():
    log = JobLog(b"notice\n\x1b[31msrc/a.ts:17:2: error: Authorization: Bearer secret-value\x1b[0m\n"
                 b"error https://example.com/log?sig=sensitive\n", "job_log")
    evidence, truncated = extract_evidence(4, log, 3)
    assert not truncated
    assert [item.log_line for item in evidence] == [2, 3]
    assert evidence[0].source_references[0].line == 17
    assert all("secret-value" not in item.excerpt and "sensitive" not in item.excerpt for item in evidence)


@pytest.mark.parametrize("archive", [False, True])
def test_installation_credentials_never_follow_download_redirect(monkeypatch, archive):
    monkeypatch.setattr(ci_logs, "retrieve_bearer_token", AsyncMock(return_value="private-installation-token"))
    calls = []

    def handle(request):
        calls.append(request.url.host)
        assert request.method == "GET"
        if request.url.host == "api.github.com":
            assert request.headers["Authorization"] == "Bearer private-installation-token"
            assert request.url.path == BASE + ("/runs/10/attempts/2/logs" if archive else "/jobs/1/logs")
            return httpx.Response(302, headers={"Location": "https://download.example/file?sig=one",
                                                "Set-Cookie": "private=value; Secure"})
        assert "Authorization" not in request.headers
        assert "Cookie" not in request.headers
        assert "Referer" not in request.headers
        if request.url.path == "/file":
            return httpx.Response(302, headers={"Location": "/actual?sig=two", "Set-Cookie": "download=value; Secure"})
        return httpx.Response(200, content=b"error: diagnostic log")

    api = GitHubCIReader(1, transport=httpx.MockTransport(handle))
    task = api.attempt_logs(REPO, 10, 2, 1024) if archive else api.job_log(REPO, 1, 1024)
    assert asyncio.run(task) == b"error: diagnostic log"
    assert calls == ["api.github.com", "download.example", "download.example"]


def test_http_reader_uses_exact_attempt_paths_and_bounds_body(monkeypatch):
    monkeypatch.setattr(ci_logs, "retrieve_bearer_token", AsyncMock(return_value="test-token"))

    def handle(request):
        assert request.method == "GET"
        if request.url.path == BASE + "/runs/10/attempts/2":
            return httpx.Response(200, json=attempt())
        if request.url.path == BASE + "/runs/10/attempts/2/jobs":
            assert request.url.params["page"] == "1"
            return httpx.Response(200, json={"total_count": 1, "jobs": [job(1).model_dump()]})
        assert request.url.path == BASE + "/jobs/1/logs"
        return httpx.Response(200, content=b"error: diagnostic log")

    api = GitHubCIReader(1, transport=httpx.MockTransport(handle))
    assert run(api).status == "complete"
    with pytest.raises(LogLimit):
        asyncio.run(api.job_log(REPO, 1, 4))