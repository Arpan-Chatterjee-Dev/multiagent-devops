"""Command line entry point: replay recorded webhook payloads through the same code path as the live service."""

import argparse
import asyncio
import json
import sys
from pathlib import Path

from dotenv import load_dotenv


def load_event(path: Path, delivery_id: str | None = None, repo: str | None = None):
    """Load a recorded webhook payload and normalize it."""
    from shipyard.events import normalize_event

    payload = json.loads(path.read_text(encoding="utf-8"))
    kind = next((key for key in ("pull_request", "workflow_run") if key in payload), None)
    if kind is None:
        raise SystemExit(f"{path}: not a pull_request or workflow_run payload")
    return normalize_event(delivery_id or path.stem, kind, payload)


async def replay(path: Path, dry_run: bool) -> dict:
    """Replay a recorded delivery through the supervisor."""
    from shipyard.graph.supervisor import handle_event

    event = load_event(path)
    if event is None:
        return {"file": path.name, "route": "ignored"}
    return {"file": path.name, **await handle_event(event, dry_run=dry_run)}


async def run_pr(repo: str | None, number: int, dry_run: bool) -> dict:
    """Review a live PR by building the same event GitHub would have sent. `repo` defaults to SHIPYARD_TARGET_REPO."""
    from shipyard.config import target_repo
    from shipyard.events import GitHubEvent, PREvent
    from shipyard.github.reader import GitHubReader
    from shipyard.graph.supervisor import handle_event
    import os

    repo = repo or target_repo()
    if not repo:
        raise SystemExit("Pass --repo owner/name or set SHIPYARD_TARGET_REPO")
    installation = int(os.environ["GITHUB_INSTALLATION_ID"])
    pr = await GitHubReader(installation).pull_request(repo, number)
    event = GitHubEvent(delivery_id=f"cli-{repo.replace('/', '_')}-{number}-{pr['head']['sha'][:7]}", kind="pull_request",
                        repo=repo, installation_id=installation,
                        pr_event=PREvent(action="synchronize", pr_number=number, head_sha=pr["head"]["sha"].lower(),
                                         title=pr.get("title", ""), author=pr["user"]["login"]))
    return await handle_event(event, dry_run=dry_run)


def main(argv: list[str] | None = None) -> int:
    """Command-line entry point."""
    load_dotenv()
    parser = argparse.ArgumentParser(prog="shipyard")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (("replay", "replay one recorded payload"), ("replay-dir", "replay every payload in a folder")):
        item = sub.add_parser(name, help=help_text)
        item.add_argument("path", type=Path)
        item.add_argument("--dry-run", action="store_true", help="log actions without writing to GitHub")
        item.add_argument("--live", action="store_true", help="really write (default follows SHIPYARD_DRY_RUN)")
    run = sub.add_parser("run", help="review a live PR")
    run.add_argument("--repo", help="owner/name (defaults to SHIPYARD_TARGET_REPO)")
    run.add_argument("--pr", type=int, required=True)
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--live", action="store_true")
    args = parser.parse_args(argv)

    from shipyard.config import dry_run_default
    dry = True if args.dry_run else (False if args.live else dry_run_default())
    if args.command == "replay":
        results = [asyncio.run(replay(args.path, dry))]
    elif args.command == "replay-dir":
        results = [asyncio.run(replay(path, dry)) for path in sorted(args.path.glob("*.json"))]
    else:
        results = [asyncio.run(run_pr(args.repo, args.pr, dry))]
    print(json.dumps(results, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
