from __future__ import annotations

from typing import TYPE_CHECKING

import httpx

from service.github_auth import retrieve_bearer_token
from pydantic import BaseModel
from langchain_groq import ChatGroq
from dotenv import load_dotenv

if TYPE_CHECKING:
    from service.main import GitHubEvent

load_dotenv()
llm = ChatGroq(model="openai/gpt-oss-120b")

class PrReviewResult(BaseModel):
    pr_number: int
    recommendation: bool
    comments: str

async def code_review(event:GitHubEvent)->PrReviewResult:
    head_sha = event.pr_event.head_sha if event.pr_event else None
    #fetch code diff from github using head_sha
    code_diff = None
    print("Installation Id: ",event.installation_id)
    token= await retrieve_bearer_token(
            installation_id= event.installation_id
    )
    if head_sha:
        code_diff = await fetch_pr_diff(event, token=token)
        print("Fetched code diff for PR: ", code_diff)
        response= llm.invoke("Please review the following code diff and respond if it is okay to merge it:\n" + (code_diff or ""))
    # Perform code review on the fetched diff
    recommendation = True  # Placeholder for actual review logic
    comments = response.content  # Placeholder for actual review comments
    print("Code review comments: ", comments)
    return PrReviewResult(
        pr_number=event.pr_event.pr_number if event.pr_event else 0,
        recommendation=recommendation,
        comments=comments
    )

async def fetch_pr_diff(event: GitHubEvent, token: str) -> str:

    if event.pr_event is None:
        raise ValueError("GitHubEvent does not contain a PR event")

    repo = event.repo
    pr_number = event.pr_event.pr_number
    expected_sha = event.pr_event.head_sha

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github.diff",
        "X-GitHub-Api-Version": "2022-11-28"
    }

    url = f"https://api.github.com/repos/{repo}/pulls/{pr_number}"

    async with httpx.AsyncClient(timeout=30) as client:

        response = await client.get(url, headers=headers)
        # current_sha = response.json()["head"]["sha"]

        # if expected_sha != current_sha:
        #    print("PR has changed since webhook was received")
        #    return None

        response.raise_for_status()

        diff = response.text

    return diff
    