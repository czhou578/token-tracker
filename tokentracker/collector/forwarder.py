"""Push local usage events to another tracker over HTTPS.

Used on a second machine (a laptop) so its usage shows up on the main tracker.
Events are sent in batches with a bearer token; rows are marked `synced` only
after the server accepts them, so an offline laptop catches up on reconnect.
Only a whitelist of metadata keys leaves the machine. Source ids and session
ids leave as salted hashes, and project names can be replaced by one too.
The token goes only to an https URL, and a redirect is never followed.

Activity rows (replies, tool calls, scheduled runs) go the same way, in their
own batches. They carry the tool name of a tool call, and no arguments or
results.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import time
from dataclasses import asdict, replace
from collections.abc import Callable
from typing import Any

from tokentracker.collector.config import Settings, remote_url_allowed, save_config
from tokentracker.collector.database import UsageDatabase
from tokentracker.collector.models import ActivityEvent, UsageEvent

log = logging.getLogger("tokentracker.forwarder")

# Metadata that affects pricing or dedupe; paths, titles and cwd never leave the machine.
METADATA_WHITELIST = (
    "message_id", "cache_write_1h_tokens", "speed", "inference_geo", "web_search_requests",
    "reported_cost_usd", "cost_source", "ended_at",
)
BATCH_SIZE = 500
MAX_BATCHES_PER_FLUSH = 10
BACKOFF_START = 30.0
BACKOFF_MAX = 600.0
# A remote tracker from before activity collection does not confirm activity rows. They are offered again this much later.
ACTIVITY_RETRY_SECONDS = 3600.0
META_LAST_OK = "forward_last_ok"
META_LAST_ERROR = "forward_last_error"
# The highest event id when source ids were first hashed. A row up to it may be on the remote under its plain id.
META_HASHED_IDS = "forward_hashed_ids_after_v1"
# Hermes rows are the only rows that the collector upserts (service.py), so only they go again after a first send.
UPSERT_SOURCE_PREFIX = "hermes:"


def hashed_project(project: str | None, salt: str) -> str | None:
    if not project:
        return project
    digest = hashlib.sha256(f"{salt}:{project}".encode("utf-8")).hexdigest()
    return f"proj-{digest[:10]}"


def hashed_id(value: str | None, salt: str) -> str | None:
    """A salted hash of a source id or a session id: the remote can match equal ids, but cannot read them."""
    if not value:
        return value
    return "h-" + hmac.new(salt.encode("utf-8"), value.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def model_label(model: str | None) -> str | None:
    """A model id that is a file path (a local model server without a model name) loses its folders."""
    if model and (model.startswith(("/", "~")) or "\\" in model):
        return model.replace("\\", "/").rstrip("/").rpartition("/")[2] or model
    return model


def export_event(event: UsageEvent, settings: Settings, keep_source_id: bool = False) -> dict[str, Any]:
    """The wire form of an event: pricing metadata only, ids hashed, project hashed when configured.

    *keep_source_id* sends the plain source id of a row that the remote may already store under it.
    """
    try:
        metadata = json.loads(event.metadata_json or "{}")
    except json.JSONDecodeError:
        metadata = {}
    if not isinstance(metadata, dict):
        metadata = {}
    kept = {key: metadata[key] for key in METADATA_WHITELIST if key in metadata}
    project = event.project
    if settings.project_labels == "hash":
        project = hashed_project(project, settings.project_salt)
    salt = settings.project_salt
    data = asdict(event)
    data["source_id"] = event.source_id if keep_source_id else hashed_id(event.source_id, salt)
    data["thread_id"] = hashed_id(event.thread_id, salt)
    data["conversation_id"] = hashed_id(event.conversation_id, salt)
    data["model"] = model_label(event.model)
    data["timestamp"] = event.timestamp.isoformat()
    data["project"] = project
    data["host"] = settings.hostname
    data["metadata_json"] = json.dumps(kept, separators=(",", ":")) if kept else "{}"
    return data


def export_activity(event: ActivityEvent, settings: Settings) -> dict[str, Any]:
    """The wire form of an activity row: ids hashed, project hashed when configured."""
    data = asdict(event)
    data["source_id"] = hashed_id(event.source_id, settings.project_salt)
    data["thread_id"] = hashed_id(event.thread_id, settings.project_salt)
    data["model"] = model_label(event.model)
    data["timestamp"] = event.timestamp.isoformat()
    data["host"] = settings.hostname
    if settings.project_labels == "hash":
        data["project"] = hashed_project(event.project, settings.project_salt)
    return data


class RemoteTooOld(Exception):
    """The remote tracker accepted a batch and did not confirm its activity rows."""


class Forwarder:
    def __init__(self, settings: Settings, database: UsageDatabase):
        if settings.remote_url and settings.remote_token and not settings.project_salt:
            # A link made with environment variables only: the hashes need a secret salt that never changes.
            settings = replace(settings, project_salt=secrets.token_hex(16))
            save_config(settings.data_dir, project_salt=settings.project_salt)
        self.settings = settings
        self.database = database
        self._legacy_after: int | None = None  # see META_HASHED_IDS
        self._next_attempt = 0.0
        self._backoff = BACKOFF_START
        self._warned = False
        # Unknown at start, so the first flush looks. After that, only new local
        # events or an unfinished backlog make a flush query the database.
        self._pending = True
        self._activity_after = 0.0  # monotonic time before which activity rows are not offered

    @property
    def enabled(self) -> bool:
        return bool(self.settings.remote_url and self.settings.remote_token)

    def notify(self) -> None:
        """Record that local events were written, so the next flush sends them."""
        self._pending = True

    def flush(self) -> int:
        """Send pending events; return how many the remote accepted this call."""
        if not self.enabled or not self._pending or time.monotonic() < self._next_attempt:
            return 0
        sent = 0
        drained = True
        database = self.database
        queues = [("events", database.pending_forward, self._export_event, database.mark_forwarded)]
        if time.monotonic() >= self._activity_after:
            export = lambda row_id, row: export_activity(row, self.settings)  # noqa: E731
            queues.append(("activity", database.pending_activity_forward, export, database.mark_activity_forwarded))
        for queue in queues:
            try:
                count, empty = self._drain(*queue)
            except RemoteTooOld:
                # The usage events went; the activity rows stay pending for a later offer.
                self._activity_after = time.monotonic() + ACTIVITY_RETRY_SECONDS
                log.warning("%s does not accept activity rows yet; update the tracker on that machine", self.settings.remote_url)
                continue
            except (OSError, ValueError) as error:  # urllib's URLError and HTTPError are OSErrors
                self._backoff = min(self._backoff * 2, BACKOFF_MAX) if self._warned else BACKOFF_START
                self._next_attempt = time.monotonic() + self._backoff
                self.database.set_meta(META_LAST_ERROR, {"at": time.time(), "error": str(error)[:300]})
                if not self._warned:
                    log.warning("forwarding to %s failed (%s); retrying every %.0f s", self.settings.remote_url, error, self._backoff)
                    self._warned = True
                return sent
            sent += count
            drained = drained and empty
        self._pending = not drained
        if sent:
            self.database.set_meta(META_LAST_OK, {"at": time.time(), "sent": sent})
            if self._warned:
                log.info("forwarding to %s recovered", self.settings.remote_url)
        self._warned = False
        self._backoff = BACKOFF_START
        return sent

    def _drain(self, field: str, pending_rows: Callable, export: Callable, mark: Callable) -> tuple[int, bool]:
        """Send up to MAX_BATCHES_PER_FLUSH batches of one kind of row; return how many went and whether none are left."""
        sent = 0
        for _ in range(MAX_BATCHES_PER_FLUSH):
            pending = pending_rows(BATCH_SIZE)
            if not pending:
                return sent, True
            payload = {"host": self.settings.hostname, "events": []}
            payload[field] = [export(row_id, row) for row_id, row in pending]
            reply = self._post(payload)
            if field != "events" and field not in reply:
                raise RemoteTooOld
            mark([row_id for row_id, _ in pending])
            sent += len(pending)
            if len(pending) < BATCH_SIZE:
                return sent, True
        return sent, False

    def _export_event(self, row_id: int, event: UsageEvent) -> dict[str, Any]:
        """Send a Hermes row from before the hashed ids under its plain id, so the remote updates its row."""
        if self._legacy_after is None:
            value = self.database.get_meta(META_HASHED_IDS)
            if value is None:  # the first flush of this version: rows sent before keep their plain id
                value = self.database.max_event_id() if self.database.get_meta(META_LAST_OK) else 0
                self.database.set_meta(META_HASHED_IDS, value)
            self._legacy_after = int(value)
        keep = row_id <= self._legacy_after and event.source_id.startswith(UPSERT_SOURCE_PREFIX)
        return export_event(event, self.settings, keep_source_id=keep)

    def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        # Imported here: urllib.request loads ssl (about 2.6 MB), and most
        # collectors (the main machine) never forward.
        import urllib.request

        if not remote_url_allowed(self.settings.remote_url or ""):
            raise ValueError("the remote URL must use https")
        request = urllib.request.Request(
            f"{self.settings.remote_url}/api/events",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.settings.remote_token}",
                "User-Agent": "tokentracker-forwarder",
            },
        )
        with _open(request, timeout=20) as response:
            if not 200 <= response.status < 300:
                raise ValueError(f"HTTP {response.status}")
            reply = json.loads(response.read() or b"{}")  # a JSONDecodeError is a ValueError: retried
        return reply if isinstance(reply, dict) else {}


def _open(request, timeout: float):
    """Send *request*. A redirect raises HTTPError: urllib would send the token to the new host."""
    import urllib.request

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    return urllib.request.build_opener(NoRedirect).open(request, timeout=timeout)
