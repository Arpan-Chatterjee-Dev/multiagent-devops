import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from shipyard.github import auth as github_auth


@pytest.fixture(autouse=True)
def clear_installation_token_cache():
    github_auth._installation_token_cache.clear()
    yield
    github_auth._installation_token_cache.clear()


def test_retrieve_bearer_token_reuses_cached_token(monkeypatch):
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=16)
    github_auth._installation_token_cache[123] = ("cached-token", expires_at)

    async def unexpected_refresh(_installation_id):
        pytest.fail("A token with more than 15 minutes remaining should be reused")

    monkeypatch.setattr(github_auth, "_request_installation_token", unexpected_refresh)

    token = asyncio.run(github_auth.retrieve_bearer_token(123))

    assert token == "cached-token"


def test_retrieve_bearer_token_refreshes_within_refresh_window(monkeypatch):
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=10)
    github_auth._installation_token_cache[123] = ("old-token", expires_at)
    refreshed_expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    requests = []

    async def refresh(installation_id):
        requests.append(installation_id)
        return "new-token", refreshed_expiry

    monkeypatch.setattr(github_auth, "_request_installation_token", refresh)

    token = asyncio.run(github_auth.retrieve_bearer_token(123))

    assert token == "new-token"
    assert requests == [123]
    assert github_auth._installation_token_cache[123] == (
        "new-token",
        refreshed_expiry,
    )


def test_retrieve_bearer_token_caches_each_installation_separately(monkeypatch):
    requests = []

    async def refresh(installation_id):
        requests.append(installation_id)
        return f"token-{installation_id}", datetime.now(timezone.utc) + timedelta(hours=1)

    monkeypatch.setattr(github_auth, "_request_installation_token", refresh)

    first_token = asyncio.run(github_auth.retrieve_bearer_token(123))
    second_token = asyncio.run(github_auth.retrieve_bearer_token(456))
    cached_first_token = asyncio.run(github_auth.retrieve_bearer_token(123))

    assert first_token == "token-123"
    assert second_token == "token-456"
    assert cached_first_token == "token-123"
    assert requests == [123, 456]