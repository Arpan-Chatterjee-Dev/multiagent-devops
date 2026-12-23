"""Runtime configuration: model names per role, paths and feature flags."""

import os
from functools import lru_cache
from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]
MODELS_FILE = Path(os.getenv("SHIPYARD_MODELS_FILE", PROJECT_ROOT / "config" / "models.yaml"))
RECORDED_DIR = Path(os.getenv("SHIPYARD_RECORDED_DIR", PROJECT_ROOT / "events" / "recorded"))
SUMMARY_MARKER = "<!-- shipyard:summary -->"
DEFAULT_MODEL = "groq:openai/gpt-oss-120b"


@lru_cache(maxsize=1)
def _roles() -> dict[str, str]:
    """Read the role -> model mapping from models.yaml."""
    try:
        data = yaml.safe_load(MODELS_FILE.read_text(encoding="utf-8")) or {}
    except OSError:
        return {}
    roles = data.get("roles", {})
    return {str(k): str(v) for k, v in roles.items()} if isinstance(roles, dict) else {}


def model_for(role: str) -> str:
    """Return the provider-qualified model name for a role; an env var wins over models.yaml."""
    override = os.getenv(f"SHIPYARD_{role.upper()}_MODEL")
    if override:
        return override if ":" in override else f"groq:{override}"
    return _roles().get(role, DEFAULT_MODEL)


def chat_model(role: str, **kwargs):
    """Build the chat model configured for a role."""
    from langchain.chat_models import init_chat_model

    return init_chat_model(model_for(role), **kwargs)


def dry_run_default() -> bool:
    """Live writes need an explicit SHIPYARD_DRY_RUN=false."""
    return os.getenv("SHIPYARD_DRY_RUN", "true").strip().lower() not in {"0", "false", "no"}


def bot_login() -> str:
    """Return the GitHub login of the bot, whose own events are ignored."""
    return os.getenv("SHIPYARD_BOT_LOGIN", "shipyard[bot]").casefold()


def target_repo() -> str | None:
    """Return the configured target repository."""
    return os.getenv("SHIPYARD_TARGET_REPO")
