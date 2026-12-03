from __future__ import annotations

import hmac
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import AfterValidator, BaseModel, Field, StringConstraints, ValidationError
from starlette.concurrency import run_in_threadpool

from tokentracker.api.security import is_direct_local
from tokentracker.collector.config import Settings, get_settings
from tokentracker.collector.models import ActivityEvent, UsageEvent
from tokentracker.collector.database import UsageDatabase
from tokentracker.collector.pricing import (
    LONG_PROMPT_THRESHOLD,
    PRICING_SOURCE_DATE,
    US_INFERENCE_MULTIPLIER,
    WEB_SEARCH_USD_PER_REQUEST,
    Pricing,
)

__all__ = ["router"]

router = APIRouter()


def get_database(request: Request) -> UsageDatabase:
    """The app's shared database handle, opened once by `create_app`."""
    return request.app.state.database


def _filters(
    window: str | None = Query(None),
    model: str | None = Query(None),
    project: str | None = Query(None),
    thread_id: str | None = Query(None),
    provider: str | None = Query(None),
    host: str | None = Query(None),
    tz: str | None = Query(None, max_length=64),
) -> dict[str, str | None]:
    return {
        "window": window,
        "model": model,
        "project": project,
        "thread_id": thread_id,
        "provider": provider,
        "host": host,
        "tz": tz,
    }


# Endpoints to auto-register (route name = database method name)
_ROUTE_METHODS = {
    "stats",
    "highlights",
    "daily",
    "series",
    "models",
    "providers",
    "projects",
    "threads",
    "timeline",
}


def _make_route(method: str):
    """Factory that generates a FastAPI route for *method*."""

    @router.get(f"/{method}")
    def _route(
        criteria: dict = Depends(_filters),
        database: UsageDatabase = Depends(get_database),
    ) -> Any:
        return getattr(database, method)(**criteria)

    return _route


# Auto-register all CRUD routes
for _method in _ROUTE_METHODS:
    _make_route(_method)


# ── special endpoints (don't follow the pattern) ────────────────────────


@router.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/hosts")
def hosts(database: UsageDatabase = Depends(get_database)) -> list[dict]:
    return database.hosts()


# ── ingest: events pushed from another machine ──────────────────────────

MAX_INGEST_BATCH = 1000
MAX_INGEST_BYTES = 8 * 1024 * 1024  # a 500-event batch is about 0.3 MB
# Bounds of a pushed field. They are far above real values, and they keep the SQL sums inside 64 bits.
MAX_COUNT = 10**12
MAX_COST_USD = 10_000.0
MAX_TEXT = 1024
MAX_METADATA = 4096
EARLIEST = datetime(2020, 1, 1, tzinfo=timezone.utc)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _recent(value: datetime) -> datetime:
    aware = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not EARLIEST <= aware <= _now() + timedelta(days=1):
        raise ValueError("the timestamp must be from 2020-01-01 to one day after now")
    return value


def _in_range(value: object, top: float) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= top


def _pricing_metadata(value: str) -> str:
    """Accept a JSON object whose pricing keys hold sane numbers, because the pricing code trusts them."""
    try:
        data = json.loads(value)
    except (ValueError, RecursionError):
        raise ValueError("metadata_json must be a JSON object") from None
    if not isinstance(data, dict):
        raise ValueError("metadata_json must be a JSON object")
    if "reported_cost_usd" in data and not _in_range(data["reported_cost_usd"], MAX_COST_USD):
        raise ValueError(f"reported_cost_usd must be a number from 0 to {MAX_COST_USD:.0f}")
    for key in ("cache_write_1h_tokens", "web_search_requests"):
        if key in data and not (isinstance(data[key], int) and _in_range(data[key], MAX_COUNT)):
            raise ValueError(f"{key} must be an integer from 0 to {MAX_COUNT}")
    return value


Count = Annotated[int, Field(ge=0, le=MAX_COUNT)]
Text = Annotated[str, Field(max_length=MAX_TEXT)]
SourceId = Annotated[str, Field(min_length=1, max_length=MAX_TEXT)]
Timestamp = Annotated[datetime, AfterValidator(_recent)]
Cost = Annotated[float, Field(ge=0, le=MAX_COST_USD, allow_inf_nan=False)]
Metadata = Annotated[str, Field(max_length=MAX_METADATA), AfterValidator(_pricing_metadata)]


class WireEvent(BaseModel):
    """A pushed `UsageEvent`, with bounds on each field. The dataclass has none: the collector does not load pydantic."""

    source_id: SourceId
    timestamp: Timestamp = Field(default_factory=_now)
    thread_id: Text | None = None
    conversation_id: Text | None = None
    project: Text | None = None
    provider: Text = "claude"
    host: Text | None = None
    model: Text | None = None
    prompt_tokens: Count = 0
    completion_tokens: Count = 0
    cache_read_tokens: Count = 0
    cache_write_tokens: Count = 0
    reasoning_tokens: Count = 0
    total_tokens: Count = 0
    latency_ms: Count | None = None
    cost_usd: Cost | None = None
    metadata_json: Metadata = "{}"


class WireActivity(BaseModel):
    """A pushed `ActivityEvent`, with bounds on each field."""

    source_id: SourceId
    kind: Text
    timestamp: Timestamp = Field(default_factory=_now)
    name: Text | None = None
    thread_id: Text | None = None
    project: Text | None = None
    provider: Text = "claude"
    host: Text | None = None
    model: Text | None = None


class IngestBatch(BaseModel):
    host: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    events: list[WireEvent] = Field(max_length=MAX_INGEST_BATCH)
    activity: list[WireActivity] = Field(default_factory=list, max_length=MAX_INGEST_BATCH)


class IngestToken:
    """The shared secret that remote trackers must present. It is read again only when its file changes."""

    def __init__(self, path: Path | None):
        self.path = path
        self._signature: tuple[int, int, int] | None = None
        self._token: str | None = None

    def get(self) -> str | None:
        """Return the token, or None when ingest is off."""
        token = os.environ.get("TOKEN_TRACKER_INGEST_TOKEN")
        if token:
            return token.strip() or None
        try:
            stat = self.path.stat() if self.path is not None else None
        except OSError:
            stat = None
        signature = (stat.st_ino, stat.st_size, stat.st_mtime_ns) if stat else None
        if signature != self._signature:
            self._signature, self._token = signature, None
            if signature is not None:
                try:
                    self._token = self.path.read_text(encoding="utf-8").strip() or None
                except (OSError, ValueError):
                    self._signature = None
        return self._token


def load_ingest_token(settings: Settings) -> str | None:
    """The shared secret remote trackers must present; None means ingest is off."""
    return IngestToken(settings.ingest_token_file).get()


def authorized(authorization: str | None, token: str) -> bool:
    if not authorization:
        return False
    scheme, _, presented = authorization.partition(" ")
    # Bytes, not str: compare_digest refuses a str with non-ASCII characters.
    return scheme.lower() == "bearer" and hmac.compare_digest(presented.strip().encode(), token.encode())


async def read_body(request: Request) -> bytes:
    """Read the request body, and stop with 413 as soon as it is larger than MAX_INGEST_BYTES."""
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > MAX_INGEST_BYTES):
        raise HTTPException(status_code=413, detail="batch too large")
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():  # a chunked body has no Content-Length
        size += len(chunk)
        if size > MAX_INGEST_BYTES:
            raise HTTPException(status_code=413, detail="batch too large")
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/events")
async def ingest(request: Request) -> dict[str, int]:
    """Accept usage events from another machine (see `tracker link`).

    This path is public when exposed through Tailscale Funnel, so the token is
    checked before the body is read or validated: an unauthenticated caller
    learns nothing about the request format.
    """
    settings = request.app.state.settings
    token = request.app.state.ingest_token.get()
    if token is None:
        raise HTTPException(status_code=404, detail="Not Found")
    if not authorized(request.headers.get("authorization"), token):
        raise HTTPException(status_code=401, detail="bad or missing bearer token")
    body = await read_body(request)
    try:
        batch = IngestBatch.model_validate_json(body)
    except ValidationError as error:
        detail = error.errors(include_url=False, include_context=False, include_input=False)
        raise HTTPException(status_code=422, detail=detail) from None
    database = get_database(request)
    # A remote machine must not pose as this one. A tool on this machine (not behind a proxy) may use its name.
    if batch.host.casefold() == database.hostname.casefold() and not is_direct_local(request.client, request.headers):
        raise HTTPException(status_code=422, detail="the host label is the name of this machine")
    events = [UsageEvent(**event.model_dump()) for event in batch.events]
    activity_rows = [ActivityEvent(**row.model_dump()) for row in batch.activity]
    # Priced here with this machine's rates: the collector reprices stored rows
    # only when the rates change, so it would never correct a sender's prices.
    pricing = Pricing.load(settings.pricing_file)
    accepted = await run_in_threadpool(database.ingest_events, batch.host, pricing.price_events(events))
    activity = await run_in_threadpool(database.ingest_activity, batch.host, activity_rows)
    # A sender marks its activity rows as sent only when the reply has "activity":
    # a tracker from before activity collection ignores the field and does not confirm it.
    return {"accepted": accepted, "received": len(batch.events), "activity": activity}


@router.get("/pricing")
def pricing(database: UsageDatabase = Depends(get_database)) -> dict:
    """The rate table behind `cost_usd`, for the dashboard's cost explainer."""
    values = get_settings()
    table = Pricing.load(values.pricing_file)
    override = values.pricing_file
    return {
        "source_date": PRICING_SOURCE_DATE,
        "source_url": "https://platform.claude.com/docs/en/about-claude/pricing",
        "override_file": str(override) if override else None,
        "override_active": bool(override and override.is_file()),
        "long_prompt_threshold": LONG_PROMPT_THRESHOLD,
        "us_inference_multiplier": US_INFERENCE_MULTIPLIER,
        "web_search_usd_per_request": WEB_SEARCH_USD_PER_REQUEST,
        "rates": {model: table.table[model] for model in sorted(table.table)},
        "unpriced_models": database.unpriced_models(),
    }


@router.get("/settings")
def settings(database: UsageDatabase = Depends(get_database)) -> dict:
    values = get_settings()
    return database.settings() | {
        "claude_dir": str(values.claude_dir),
        "host": values.host,
        "port": values.port,
    }