"""policy.yaml schema and the loader that reads it (and labels.yml) from the default branch."""

import logging
from fnmatch import fnmatchcase
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

LOGGER = logging.getLogger(__name__)


ALWAYS_PROTECTED = (".github/workflows/**", ".shipyard/**")
COMMENT_ACTIONS = {"post_comment", "update_summary_comment"}
POLICY_PATH = ".shipyard/policy.yaml"
LABELS_PATH = ".shipyard/labels.yml"


class _Model(BaseModel):
    """Base for policy sections: unknown keys are ignored."""

    model_config = ConfigDict(extra="ignore")


class AutoMerge(_Model):
    """Tier 0 settings: which changes may merge without a human."""

    enabled: bool = False
    allowed_paths: list[str] = Field(default_factory=list)
    max_changed_lines: int = Field(default=100, ge=0)
    require_ci: str = "success"
    require_review_verdict: Literal["approve"] = "approve"


class MergeCfg(_Model):
    """Merge settings, including the protected paths that always block."""

    method: Literal["squash", "merge", "rebase"] = "squash"
    auto_merge: AutoMerge = Field(default_factory=AutoMerge)
    protected_paths: list[str]
    large_pr_lines: int = Field(default=400, gt=0)


class Rerun(_Model):
    """When a failed CI run may be re-run automatically."""

    allowed_categories: list[str] = Field(default_factory=lambda: ["flaky_test"])
    max_reruns_per_run: int = Field(default=1, ge=0)


class CiTriageCfg(_Model):
    """CI triage categories and the confidence needed to act."""

    categories: list[str]
    rerun: Rerun = Field(default_factory=Rerun)
    min_confidence_to_act: float = Field(default=0.6, ge=0, le=1)


class ReviewCfg(_Model):
    """PR review limits."""

    max_inline_comments: int = Field(default=10, ge=0)
    severities: list[str] = Field(default_factory=lambda: ["critical", "high", "medium", "low", "nit"])
    blocking_severities: list[str] = Field(default_factory=lambda: ["critical", "high"])
    skip_paths: list[str] = Field(default_factory=list)


class ActionsCfg(_Model):
    """Allow and deny lists of action types."""

    allowed: list[str]
    forbidden: list[str] = Field(default_factory=list)


class Policy(_Model):
    """The validated contents of .shipyard/policy.yaml."""

    version: int
    merge: MergeCfg
    ci_triage: CiTriageCfg
    review: ReviewCfg = Field(default_factory=ReviewCfg)
    actions: ActionsCfg
    allowed_labels: list[str] = Field(default_factory=list)  # from labels.yml, filled by the loader

    def effective_protected_paths(self) -> list[str]:
        """The two mandatory protected paths cannot be dropped by editing the policy."""
        return list(dict.fromkeys([*ALWAYS_PROTECTED, *self.merge.protected_paths]))


class PolicyError(Exception):
    """Raised when policy.yaml or labels.yml cannot be used."""


def matches_any(path: str, patterns: list[str] | tuple[str, ...]) -> bool:
    """Return True when the path matches any glob pattern (path separators normalised)."""
    path = path.replace("\\", "/")
    if path.startswith("./"):
        path = path[2:]
    return any(fnmatchcase(path, pattern) for pattern in patterns)


def parse_policy(policy_text: str, labels_text: str | None = None) -> Policy:
    """Validate policy.yaml (and labels.yml); raise PolicyError if either is unusable."""
    try:
        data = yaml.safe_load(policy_text)
        policy = Policy.model_validate(data)
        labels: list[str] = []
        if labels_text:
            parsed = yaml.safe_load(labels_text) or []
            labels = [str(item["name"]) for item in parsed if isinstance(item, dict) and "name" in item]
    except (yaml.YAMLError, ValidationError, KeyError, TypeError, AttributeError) as exc:
        raise PolicyError(f"Invalid policy files: {type(exc).__name__}") from exc
    return policy.model_copy(update={"allowed_labels": labels})


async def load_policy(reader, repo: str) -> Policy | None:
    """Return the validated policy from the default branch, or None so the engine blocks non-comment writes."""
    try:
        branch = await reader.default_branch(repo)
        policy_text = await reader.file_text(repo, POLICY_PATH, branch)
        if policy_text is None:
            return None
        labels_text = await reader.file_text(repo, LABELS_PATH, branch)
        return parse_policy(policy_text, labels_text)
    except PolicyError:
        LOGGER.warning("Policy on the default branch is invalid")
    except Exception as exc:
        LOGGER.warning("Policy could not be loaded (%s)", type(exc).__name__)
    return None
