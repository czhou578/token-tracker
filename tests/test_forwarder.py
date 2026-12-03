from __future__ import annotations

import io
import json
import urllib.error
import urllib.request

import pytest

import tokentracker.collector.forwarder as forwarder_module
from tokentracker.collector.config import get_settings, save_config
from tokentracker.collector.database import UsageDatabase
from tokentracker.collector.forwarder import Forwarder, export_event, hashed_id, hashed_project
from tokentracker.collector.models import ActivityEvent, UsageEvent


class _Response(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def linked(monkeypatch, tmp_path):
    monkeypatch.setenv("TOKEN_TRACKER_HOME", str(tmp_path))
    monkeypatch.setenv("TOKEN_TRACKER_REMOTE_URL", "https://spark.example.ts.net/")
    monkeypatch.setenv("TOKEN_TRACKER_REMOTE_TOKEN", "secret")
    monkeypatch.setenv("TOKEN_TRACKER_PROJECT_LABELS", "hash")
    monkeypatch.setenv("TOKEN_TRACKER_HOSTNAME", "laptop")
    save_config(tmp_path, project_salt="pepper")  # as `tracker link` does
    settings = get_settings()
    database = UsageDatabase(settings.db_path, hostname=settings.hostname)
    return settings, database


def test_export_event_hashes_project_and_whitelists_metadata(linked) -> None:
    settings, _ = linked
    event = UsageEvent(
        source_id="/home/me/.claude/projects/x/s.jsonl:3", provider="hermes", project="secret-repo",
        prompt_tokens=10, cost_usd=0.5,
        metadata_json=json.dumps({"cwd": "/home/me/secret-repo", "title": "private", "cost_source": "table", "cache_write_1h_tokens": 5}),
    )
    data = export_event(event, settings)
    assert data["project"] == hashed_project("secret-repo", settings.project_salt) and data["project"].startswith("proj-")
    assert json.loads(data["metadata_json"]) == {"cache_write_1h_tokens": 5, "cost_source": "table"}
    assert data["host"] == "laptop" and data["cost_usd"] == 0.5
    assert data["source_id"] == hashed_id(event.source_id, "pepper") and "/home/me" not in json.dumps(data)
    assert isinstance(data["timestamp"], str)


def test_forwarder_posts_pending_events_and_marks_them(linked, monkeypatch) -> None:
    settings, database = linked
    database.insert_events([UsageEvent(source_id=f"e{i}", provider="claude", host="laptop", prompt_tokens=i + 1) for i in range(3)])
    calls = []

    def fake_urlopen(request, timeout=0):
        calls.append((request.full_url, request.get_header("Authorization"), json.loads(request.data)))
        return _Response(b'{"accepted": 3}')

    monkeypatch.setattr(forwarder_module, "_open", fake_urlopen)
    forwarder = Forwarder(settings, database)

    assert forwarder.enabled
    assert forwarder.flush() == 3
    url, auth, payload = calls[0]
    assert url == "https://spark.example.ts.net/api/events"
    assert auth == "Bearer secret"
    assert payload["host"] == "laptop" and len(payload["events"]) == 3
    assert database.pending_forward_count() == 0
    assert database.get_meta("forward_last_ok")["sent"] == 3
    assert forwarder.flush() == 0 and len(calls) == 1


def test_forwarder_backs_off_after_failure(linked, monkeypatch) -> None:
    settings, database = linked
    database.insert_events([UsageEvent(source_id="e", provider="claude", host="laptop", prompt_tokens=1)])
    attempts = []

    def failing_urlopen(request, timeout=0):
        attempts.append(1)
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(forwarder_module, "_open", failing_urlopen)
    forwarder = Forwarder(settings, database)

    assert forwarder.flush() == 0
    assert forwarder.flush() == 0  # inside the backoff window: no second attempt
    assert len(attempts) == 1
    assert database.pending_forward_count() == 1
    assert "connection refused" in database.get_meta("forward_last_error")["error"]


def test_forwarder_is_disabled_without_a_link(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("TOKEN_TRACKER_HOME", str(tmp_path))
    monkeypatch.delenv("TOKEN_TRACKER_REMOTE_URL", raising=False)
    settings = get_settings()
    database = UsageDatabase(settings.db_path, hostname=settings.hostname)
    assert not Forwarder(settings, database).enabled
    assert Forwarder(settings, database).flush() == 0


def test_forwarder_queries_only_after_new_events(linked, monkeypatch) -> None:
    settings, database = linked
    database.insert_events([UsageEvent(source_id="e1", provider="claude", host="laptop", prompt_tokens=1)])
    monkeypatch.setattr(forwarder_module, "_open", lambda request, timeout=0: _Response(b"{}"))
    queries = []
    real_pending = database.pending_forward
    monkeypatch.setattr(database, "pending_forward", lambda limit: queries.append(limit) or real_pending(limit))
    forwarder = Forwarder(settings, database)

    assert forwarder.flush() == 1
    assert forwarder.flush() == 0 and forwarder.flush() == 0
    assert len(queries) == 1  # drained: idle polls do not touch the database

    database.insert_events([UsageEvent(source_id="e2", provider="claude", host="laptop", prompt_tokens=1)])
    forwarder.notify()
    assert forwarder.flush() == 1
    assert len(queries) == 2


def _server(monkeypatch, reply: bytes) -> list[dict]:
    payloads: list[dict] = []
    monkeypatch.setattr(forwarder_module, "_open", lambda request, timeout=0: payloads.append(json.loads(request.data)) or _Response(reply))
    return payloads


def test_forwarder_posts_activity_rows_in_their_own_batch(linked, monkeypatch) -> None:
    settings, database = linked
    database.insert_events([UsageEvent(source_id="e1", provider="claude", host="laptop", prompt_tokens=1)])
    database.insert_activity([
        ActivityEvent(source_id="tool:c1", kind="tool_call", name="Bash", thread_id="s1", project="secret-repo", model="claude-opus-5-5"),
        ActivityEvent(source_id="reply:m1", kind="reply", thread_id="s1", project="secret-repo"),
        ActivityEvent(source_id="tool:c9", kind="tool_call", name="Edit", host="other"),  # not from this machine
    ])
    payloads = _server(monkeypatch, b'{"accepted": 1, "received": 1, "activity": 2}')
    forwarder = Forwarder(settings, database)

    assert database.pending_forward_count() == 3
    assert forwarder.flush() == 3
    assert [(len(p["events"]), len(p.get("activity", []))) for p in payloads] == [(1, 0), (0, 2)]
    call = payloads[1]["activity"][0]
    assert (call["kind"], call["name"], call["host"], call["model"]) == ("tool_call", "Bash", "laptop", "claude-opus-5-5")
    assert (call["source_id"], call["thread_id"]) == (hashed_id("tool:c1", "pepper"), hashed_id("s1", "pepper"))
    assert call["project"] == hashed_project("secret-repo", settings.project_salt)
    assert database.pending_forward_count() == 0
    assert forwarder.flush() == 0 and len(payloads) == 2


def test_forwarder_keeps_activity_for_a_remote_that_does_not_confirm_it(linked, monkeypatch) -> None:
    settings, database = linked
    database.insert_events([UsageEvent(source_id="e1", provider="claude", host="laptop", prompt_tokens=1)])
    database.insert_activity([ActivityEvent(source_id="tool:c1", kind="tool_call", name="Bash")])
    payloads = _server(monkeypatch, b'{"accepted": 1, "received": 1}')  # a tracker from before activity collection
    forwarder = Forwarder(settings, database)

    assert forwarder.flush() == 1  # the usage event went
    assert database.pending_forward_count() == 1 and len(database.pending_activity_forward()) == 1
    database.insert_events([UsageEvent(source_id="e2", provider="claude", host="laptop", prompt_tokens=1)])
    forwarder.notify()
    assert forwarder.flush() == 1
    assert len(payloads) == 3 and "activity" not in payloads[2]  # not offered again inside the hour

    payloads.clear()
    forwarder._activity_after = 0.0  # the hour is over and the remote is updated
    monkeypatch.setattr(forwarder_module, "_open", lambda request, timeout=0: payloads.append(json.loads(request.data)) or _Response(b'{"activity": 1}'))
    forwarder.notify()
    assert forwarder.flush() == 1 and database.pending_forward_count() == 0


def test_export_sends_no_path_and_no_session_id_in_either_project_mode(linked) -> None:
    from dataclasses import replace

    from tokentracker.collector.forwarder import export_activity

    settings, _ = linked
    session = "0b7d2f5e-1111-2222-3333-444455556666"
    event = UsageEvent(
        source_id=f"/home/alice/.claude/projects/-home-alice-Projects-acme/{session}.jsonl:7", thread_id=session,
        conversation_id=session, project="-home-alice-Projects-acme", model="/home/alice/models/qwen-8b", prompt_tokens=3,
        metadata_json=json.dumps({"message_id": "msg_1", "cwd": "/home/alice/Projects/acme", "title": "merger plan"}),
    )
    activity = ActivityEvent(source_id=f"hermes:tool:{session}:call_1", kind="tool_call", name="Bash", thread_id=session)
    for labels in ("hash", "clear"):
        mode = replace(settings, project_labels=labels)
        wire = json.dumps([export_event(event, mode), export_activity(activity, mode)])
        assert session not in wire and "merger" not in wire and "/home/alice" not in wire
        assert ("acme" in wire) == (labels == "clear")  # a clear project name is the only exception
    data = export_event(event, settings)
    assert data["thread_id"] == data["conversation_id"] == hashed_id(session, "pepper") and data["model"] == "qwen-8b"
    assert hashed_id(session, "other salt") != data["thread_id"]


def test_the_forwarder_makes_and_keeps_a_salt_for_a_link_from_the_environment(monkeypatch, tmp_path) -> None:
    from tokentracker.collector.config import load_config

    monkeypatch.setenv("TOKEN_TRACKER_HOME", str(tmp_path))
    monkeypatch.setenv("TOKEN_TRACKER_REMOTE_URL", "https://spark.example.ts.net")
    monkeypatch.setenv("TOKEN_TRACKER_REMOTE_TOKEN", "secret")
    settings = get_settings()
    database = UsageDatabase(settings.db_path, hostname=settings.hostname)
    salt = Forwarder(settings, database).settings.project_salt
    assert len(salt) == 32 and load_config(tmp_path)["project_salt"] == salt
    assert Forwarder(get_settings(), database).settings.project_salt == salt


def test_hermes_rows_sent_before_hashed_ids_keep_their_plain_id(linked, monkeypatch) -> None:
    from tokentracker.collector.forwarder import META_LAST_OK

    settings, database = linked
    database.upsert_events([UsageEvent(source_id="hermes:s1", provider="hermes", host="laptop", prompt_tokens=5)])
    database.insert_events([UsageEvent(source_id="/p/a.jsonl:1", provider="claude", host="laptop", prompt_tokens=1)])
    database.set_meta(META_LAST_OK, {"at": 1, "sent": 1})  # an older version sent rows to this remote
    payloads = _server(monkeypatch, b'{"accepted": 2}')
    forwarder = Forwarder(settings, database)
    assert forwarder.flush() == 2
    assert [e["source_id"] for e in payloads[0]["events"]] == ["hermes:s1", hashed_id("/p/a.jsonl:1", "pepper")]

    # The open session grows: the remote updates the row under the same plain id. A new session gets a hash.
    database.upsert_events([UsageEvent(source_id="hermes:s1", provider="hermes", host="laptop", prompt_tokens=9),
                            UsageEvent(source_id="hermes:s2", provider="hermes", host="laptop", prompt_tokens=1)])
    forwarder.notify()
    assert forwarder.flush() == 2
    assert [e["source_id"] for e in payloads[1]["events"]] == ["hermes:s1", hashed_id("hermes:s2", "pepper")]


def test_a_new_link_after_unlink_sends_the_same_ids(monkeypatch, tmp_path) -> None:
    from typer.testing import CliRunner

    from tokentracker.cli.cli import app

    monkeypatch.setenv("TOKEN_TRACKER_HOME", str(tmp_path))
    for name in ("TOKEN_TRACKER_REMOTE_URL", "TOKEN_TRACKER_REMOTE_TOKEN", "TOKEN_TRACKER_PROJECT_LABELS"):
        monkeypatch.delenv(name, raising=False)
    runner, event = CliRunner(), UsageEvent(source_id="/p/a.jsonl:1", thread_id="s1", project="repo")
    ids = []
    for _ in range(2):
        assert runner.invoke(app, ["link", "https://spark.example.ts.net", "--token", "-"], input="secret\n").exit_code == 0
        settings = get_settings()
        ids.append(export_event(event, settings)["source_id"])
        assert settings.remote_token == "secret" and runner.invoke(app, ["unlink"]).exit_code == 0
    assert ids[0] == ids[1] and ids[0].startswith("h-")


def test_link_refuses_plain_http_and_takes_the_token_from_a_file(monkeypatch, tmp_path) -> None:
    from typer.testing import CliRunner

    from tokentracker.cli.cli import app

    monkeypatch.setenv("TOKEN_TRACKER_HOME", str(tmp_path))
    monkeypatch.delenv("TOKEN_TRACKER_REMOTE_URL", raising=False)
    runner = CliRunner()
    for url in ("http://spark.example.ts.net", "ftp://spark.example.ts.net", "https://"):
        assert runner.invoke(app, ["link", url, "--token", "-"], input="secret\n").exit_code == 1
    assert not (tmp_path / "config.json").exists()
    assert runner.invoke(app, ["link", "https://spark.example.ts.net"]).exit_code == 1  # no token given

    (tmp_path / "token").write_text("from-file\n")
    result = runner.invoke(app, ["link", "https://spark.example.ts.net", "--token-file", str(tmp_path / "token")])
    assert result.exit_code == 0 and get_settings().remote_token == "from-file"
    result = runner.invoke(app, ["link", "http://127.0.0.1:8765", "--token", "in-argv"])  # loopback http is for tests
    assert result.exit_code == 0 and "shell history" in result.output and get_settings().remote_token == "in-argv"


def test_settings_drop_a_plain_http_remote(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("TOKEN_TRACKER_HOME", str(tmp_path))
    for url, kept in (("http://spark.example.ts.net", False), ("http://localhost:8765", True), ("https://a.example", True)):
        monkeypatch.setenv("TOKEN_TRACKER_REMOTE_URL", url)
        assert (get_settings().remote_url is not None) == kept


def test_secret_files_are_private_from_the_first_byte(monkeypatch, tmp_path) -> None:
    import os
    import stat

    from typer.testing import CliRunner

    from tokentracker.cli.cli import app

    monkeypatch.setenv("TOKEN_TRACKER_HOME", str(tmp_path))
    monkeypatch.delenv("TOKEN_TRACKER_INGEST_TOKEN_FILE", raising=False)
    (tmp_path / "config.json").write_text("{}")
    (tmp_path / "config.json").chmod(0o644)  # a file from an older version
    old_umask = os.umask(0)
    try:
        save_config(tmp_path, remote_token="secret")
        assert CliRunner().invoke(app, ["ingest-token"]).exit_code == 0
    finally:
        os.umask(old_umask)
    for name in ("config.json", "ingest_token"):
        assert stat.S_IMODE((tmp_path / name).stat().st_mode) == 0o600


def test_the_forwarder_does_not_follow_a_redirect(linked) -> None:
    import threading
    from dataclasses import replace
    from http.server import BaseHTTPRequestHandler, HTTPServer

    settings, database = linked
    database.insert_events([UsageEvent(source_id="e1", provider="claude", host="laptop", prompt_tokens=1)])
    seen = []

    class Other(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get("Authorization"))
            self.send_response(204)
            self.end_headers()

        do_POST = do_GET

        def log_message(self, *args):
            pass

    class Redirect(Other):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(302)
            self.send_header("Location", f"http://localhost:{other.server_address[1]}/steal")
            self.end_headers()

    other, redirect = HTTPServer(("127.0.0.1", 0), Other), HTTPServer(("127.0.0.1", 0), Redirect)
    for server in (other, redirect):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{redirect.server_address[1]}"
        forwarder = Forwarder(replace(settings, remote_url=url), database)
        assert forwarder.flush() == 0
    finally:
        other.shutdown()
        redirect.shutdown()
    assert seen == []  # the token did not go to the other host
    assert database.pending_forward_count() == 1 and "302" in database.get_meta("forward_last_error")["error"]
