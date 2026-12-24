"""FastAPI webhook receiver: verifies signatures, stores deliveries and runs the background worker."""

import asyncio
import json
import logging
import os
import sqlite3
import traceback
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request

from shipyard.api.dashboard import router as api_router
from shipyard.events import GitHubEvent, normalize_event
from shipyard.events.queue import claim_next_event, finish_event, record_payload, retry_event, store_events
from shipyard.github.signature import verify_signature

load_dotenv()
logging.basicConfig(level=logging.WARNING)
logging.getLogger("shipyard").setLevel(logging.INFO)  # make Shipyard's own INFO/WARNING lines visible in the console
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET")
LOGGER = logging.getLogger(__name__)
PROCESSING_TIMEOUT = 600
CLAIM_LEASE = PROCESSING_TIMEOUT + 60


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Run the event worker for the lifetime of the app."""
    worker = asyncio.create_task(run_worker())
    try:
        yield
    finally:
        worker.cancel()
        with suppress(asyncio.CancelledError):
            await worker


app = FastAPI(lifespan=lifespan)
app.include_router(api_router)


@app.post("/webhooks/github", status_code=202)
async def digest_webhook_events(request: Request):
    """Webhook endpoint: verify, record, normalize and enqueue a GitHub delivery."""
    raw_body = await request.body()
    if not verify_signature(WEBHOOK_SECRET, raw_body, request.headers.get("X-Hub-Signature-256")):
        raise HTTPException(status_code=401, detail="Missing or invalid signature")

    delivery_id = request.headers.get("X-GitHub-Delivery")
    if not delivery_id:
        raise HTTPException(status_code=400, detail="Missing X-GitHub-Delivery header")
    event_type = request.headers.get("X-GitHub-Event")
    if event_type not in {"pull_request", "workflow_run"}:
        raise HTTPException(status_code=400, detail="Unsupported GitHub event type")
    # Only now, after the signature check, do we parse the JSON
    try:
        payload = raw_body.decode("utf-8")
        event = json.loads(payload)
        normalized = normalize_event(delivery_id, event_type, event)
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=400, detail="Malformed or mismatched GitHub event payload") from exc

    processing_status = "IGNORED" if normalized is None else "RECEIVED"
    await asyncio.to_thread(record_payload, delivery_id, payload)
    event_record = {
        "event_id": delivery_id,
        "event_type": event_type,
        "event_action": event["action"],
        "repository": event["repository"]["full_name"],
        "event_payload": payload,
        "received_at": datetime.now(timezone.utc).isoformat(),
        "processing_status": processing_status,
    }
    try:
        if await asyncio.to_thread(store_events, event_record):
            status = "ignored" if normalized is None else "accepted"
        elif normalized is not None and await asyncio.to_thread(
            retry_event, delivery_id, event_type=event_type, payload=payload,
        ):
            status = "retry_queued"
        else:
            status = "duplicate"
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail="Event storage unavailable") from exc
    return {"status": status, "delivery_id": delivery_id}


async def _process_event(event: GitHubEvent) -> tuple[str, str | None]:
    """Run a claimed delivery through the supervisor. Returns (final status, head SHA if no PR could be linked)."""
    from shipyard.graph.supervisor import handle_event

    result = await handle_event(event)
    if result["route"] == "unlinked":
        return "COMPLETED", event.workflow_event.head_sha if event.workflow_event else None
    if result["route"] == "stale" or result["pr_number"] is None:
        return "IGNORED", None
    return "COMPLETED", None


async def process_next_event() -> bool:
    """Process one persisted delivery. A canceled worker leaves its claim recoverable."""
    # The claim has a lease: if the process dies mid-event, another worker can claim it again after the lease expires.
    claim = await asyncio.to_thread(claim_next_event, CLAIM_LEASE)
    if claim is None:
        return False
    delivery_id = claim["event_id"]
    final, unlinked = "FAILED", None
    try:
        event = normalize_event(delivery_id, claim["event_type"], json.loads(claim["event_payload"]))
    except (ValueError, KeyError, TypeError):
        LOGGER.warning("Stored webhook payload failed validation")
    else:
        try:
            if event is None:
                final = "IGNORED"
            else:
                async with asyncio.timeout(PROCESSING_TIMEOUT):
                    final, unlinked = await _process_event(event)
        except Exception as exc:
            # Log where it failed (file:line:function) but not the message, which could echo sensitive text.
            where = " <- ".join(f"{Path(f.filename).name}:{f.lineno}:{f.name}"
                                for f in reversed(traceback.extract_tb(exc.__traceback__)[-4:]))
            LOGGER.warning("Delivery processing failed (%s) at %s", type(exc).__name__, where)
    finished = await asyncio.to_thread(finish_event, delivery_id, claim["claim_token"], final,
                                       unlinked_head_sha=unlinked)
    if not finished:
        LOGGER.warning("Delivery claim expired before finalization")
    return True


async def run_worker() -> None:
    """Poll the event queue and process deliveries until cancelled."""
    while True:
        try:
            if await process_next_event():
                continue
        except sqlite3.Error as exc:
            LOGGER.warning("Event storage unavailable (%s)", type(exc).__name__)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Keep the worker alive and show why; otherwise the queue silently stops being processed.
            LOGGER.exception("Worker loop error")
        await asyncio.sleep(0.5)