"""Deterministic CI log reducer, run on the sample code_bug log."""

from shipyard.agents.ci_triage import extract_evidence, redact, reduce_log

SAMPLE_LOG = "requirements/shipyard_kit/sample_events/job_log.code_bug.txt"


def test_log_reduction_keeps_failed_step_and_drops_noise():
    raw = open(SAMPLE_LOG, encoding="utf-8").read()
    lines, step, lines_before = reduce_log(raw)
    assert len(lines) < lines_before
    text = "\n".join(line for _, line in lines)
    assert "assert 235 == 236" in text and "actions/checkout" not in text and "2026-12-11T" not in text
    assert step and "pytest" in step


def test_redaction_and_source_references():
    log = "Authorization: Bearer abc.def\nsrc/x.py:7: AssertionError token=ghp_" + "a" * 36
    cleaned = redact(log)
    assert "abc.def" not in cleaned and "ghp_" not in cleaned
    evidence = extract_evidence(3, list(enumerate(cleaned.split("\n"), 1)))
    assert any(ref.path == "src/x.py" and ref.line == 7 for item in evidence for ref in item.source_references)
