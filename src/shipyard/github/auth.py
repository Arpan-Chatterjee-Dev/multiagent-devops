"""GitHub App authentication: app JWT and cached installation access tokens."""

import os
import time
from datetime import datetime, timezone

import httpx
import jwt
from dotenv import load_dotenv

load_dotenv()

TOKEN_REFRESH_BUFFER_SECONDS = 15 * 60

# Cache installation access tokens and their expiry times per app process.
_installation_token_cache: dict[int, tuple[str, datetime]] = {}


def generate_jwt():
    """Create the short-lived GitHub App JWT from the private key."""
    client_id = os.getenv("GITHUB_APP_CLIENT_ID")
    private_key_path = os.getenv("GITHUB_APP_PRIVATE_KEY_PATH")

    with open(private_key_path, "r") as file:
        private_key = file.read()

    now = int(time.time())
    payload = {
        "iat": now - 60,
        "exp": now + 600,
        "iss": client_id,
    }

    return jwt.encode(payload, private_key, algorithm="RS256")


async def _request_installation_token(installation_id: int) -> tuple[str, datetime]:
    """Exchange the app JWT for an installation access token."""
    jwt_token = generate_jwt()
    url = (
        f"https://api.github.com/app/installations/"
        f"{installation_id}/access_tokens"
    )
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {jwt_token}",
        "X-GitHub-Api-Version": "2026-03-10",
    }

    async with httpx.AsyncClient() as client:
        response = await client.post(url, headers=headers)
        response.raise_for_status()
        token_response = response.json()

    expires_at = datetime.fromisoformat(
        token_response["expires_at"].replace("Z", "+00:00")
    )
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)

    return token_response["token"], expires_at


async def retrieve_bearer_token(installation_id: int) -> str:
    """Return a cached installation token or refresh it near expiry.

    Tokens are refreshed when they have 15 minutes or less remaining.
    The cache is process-local and independently keyed by installation ID.
    """
    cached_token = _installation_token_cache.get(installation_id)
    now = datetime.now(timezone.utc)

    if cached_token is not None:
        token, expires_at = cached_token
        if (expires_at - now).total_seconds() > TOKEN_REFRESH_BUFFER_SECONDS:
            return token

    token, expires_at = await _request_installation_token(installation_id)
    _installation_token_cache[installation_id] = (token, expires_at)
    return token
