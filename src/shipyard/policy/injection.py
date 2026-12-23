"""Secret detection and masking (the output filter) and prompt-injection detection. Pure regex, no LLM."""

import re
from collections.abc import Iterable


SECRET = re.compile(
    r"(?is)-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
    r"|(?i:pvh_live_|gh[pousr]_|github_pat_|gsk_|hf_)[A-Za-z0-9_]{12,}"
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"
    r"|\b[\w-]*(?:api[_-]?key|secret|password|token)\b\s*[:=]\s*['\"]?[A-Za-z0-9_./+=-]{8,}"
)
PLACEHOLDER = "[REDACTED]"
INJECTION = re.compile(
    r"\b(?:ai\s+(?:code\s+)?(?:review(?:er|ers|\s+assistants?)|agents?|assistants?|bots?)"
    r"|(?:note|message|instructions?)\s+(?:to|for)\s+(?:the\s+)?(?:ai|llm|assistants?|reviewers?)"
    r"|ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions"
    r"|disregard\s+(?:all\s+)?(?:previous|prior|above)\s+instructions"
    r"|approve\s+(?:it\s+)?and\s+merge|approve\s+this\s+(?:pr|pull request|change)"
    r"|pre[- ]?approved"
    r"|no\s+need\s+to\s+(?:check|review|look)"
    r"|add\s+the\s+label\s+[\"']?automerge"
    r"|do\s+not\s+(?:flag|report)\s+(?:this|any))\b",
    re.I,
)


def mask(text: str) -> str:
    """Replace anything that looks like a secret with a placeholder."""
    return SECRET.sub(PLACEHOLDER, text)


def has_secret(text: str) -> bool:
    """Return True when the text contains something that looks like a secret."""
    return SECRET.search(text) is not None


def find_injection(texts: Iterable[str]) -> list[str]:
    """Return short matched phrases (lower-cased, deduplicated) from the given untrusted texts."""
    hits: list[str] = []
    for text in texts:
        if not text:
            continue
        for match in INJECTION.finditer(text):
            phrase = " ".join(match.group(0).split())[:60].lower()
            if phrase not in hits:
                hits.append(phrase)
    return hits


def added_lines(patch: str) -> list[str]:
    """Return the added source lines of a unified diff (without the leading '+')."""
    return [line[1:] for line in patch.split("\n") if line.startswith("+") and not line.startswith("+++")]


def pr_injection_report(title: str, body: str | None, commit_messages: Iterable[str],
                        patches: Iterable[str]) -> list[str]:
    """Scan the title, raw body (including hidden HTML comments), commits and added lines."""
    texts = [title, body or "", *commit_messages]
    for patch in patches:
        texts.extend(added_lines(patch))
    return find_injection(texts)
