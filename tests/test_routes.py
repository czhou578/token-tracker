from __future__ import annotations

from tokentracker.api.routes import authorized, load_ingest_token
from tokentracker.collector.config import get_settings


def test_authorized_requires_matching_bearer_token() -> None:
    assert authorized("Bearer abc", "abc")
    assert authorized("bearer abc ", "abc")
    assert not authorized("Bearer abd", "abc")
    assert not authorized("Basic abc", "abc")
    assert not authorized(None, "abc")
    assert not authorized("", "abc")
    assert not authorized("Bearer \u00e9t\u00e9", "abc")  # non-ASCII: no TypeError


def test_load_ingest_token_prefers_env_then_file(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("TOKEN_TRACKER_HOME", str(tmp_path))
    monkeypatch.delenv("TOKEN_TRACKER_INGEST_TOKEN", raising=False)
    settings = get_settings()
    assert load_ingest_token(settings) is None
    settings.ingest_token_file.write_text("from-file\n")
    assert load_ingest_token(settings) == "from-file"
    monkeypatch.setenv("TOKEN_TRACKER_INGEST_TOKEN", "from-env")
    assert load_ingest_token(settings) == "from-env"


import json

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(monkeypatch, tmp_path):
    import tokentracker.api.security as security

    monkeypatch.setenv("TOKEN_TRACKER_HOME", str(tmp_path))
    monkeypatch.setenv("TOKEN_TRACKER_HOSTNAME", "main-box")
    monkeypatch.setenv("TOKEN_TRACKER_ALLOWED_HOSTS", "testserver")  # the Host of TestClient
    monkeypatch.setattr(security, "tailscale_dns_name", lambda: "spark.example.ts.net")
    monkeypatch.delenv("TOKEN_TRACKER_INGEST_TOKEN", raising=False)
    from tokentracker.api.main import create_app

    return TestClient(create_app()), tmp_path


EVENT = {"source_id": "s:1", "provider": "claude", "model": "claude-opus-5-5", "prompt_tokens": 10, "timestamp": "2026-10-31T10:00:00Z"}


def test_ingest_is_404_until_a_token_exists(client) -> None:
    http, _ = client
    assert http.post("/api/events", json={"host": "laptop", "events": [EVENT]}).status_code == 404


def test_ingest_checks_the_token_before_reading_the_body(client) -> None:
    http, home = client
    (home / "ingest_token").write_text("secret\n")

    # No token, malformed body: 401, not 422, so the format is not revealed.
    response = http.post("/api/events", content=b"{not json", headers={"Content-Type": "application/json"})
    assert response.status_code == 401
    assert "events" not in response.text
    assert http.post("/api/events", json={"host": "laptop", "events": [EVENT]}, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert http.post("/api/events", headers={"Authorization": "Bearer secret", "Content-Length": str(64 * 1024 * 1024)}, content=b"").status_code == 413

    bad = http.post("/api/events", content=b"{}", headers={"Authorization": "Bearer secret", "Content-Type": "application/json"})
    assert bad.status_code == 422

    ok = http.post("/api/events", json={"host": "laptop", "events": [EVENT]}, headers={"Authorization": "Bearer secret"})
    assert ok.status_code == 200 and ok.json() == {"accepted": 1, "received": 1, "activity": 0}
    hosts = {row["host"]: row["events"] for row in http.get("/api/hosts").json()}
    assert hosts["laptop"] == 1


def test_series_endpoint_uses_the_tz_parameter(client) -> None:
    http, _ = client
    response = http.get("/api/series", params={"window": "today", "tz": "Asia/Kolkata"})
    assert response.status_code == 200
    body = response.json()
    assert body["tz"] == "Asia/Kolkata" and body["unit"] == "hour" and len(body["rows"]) == 24


def test_dashboard_files_are_revalidated(client) -> None:
    http, _ = client
    for path in ("/", "/assets/app.js", "/assets/styles.css"):
        response = http.get(path)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-cache"
    assert "cache-control" not in http.get("/api/health").headers


def test_requests_share_one_database_and_release_memory(client, monkeypatch) -> None:
    import tokentracker.api.main as main
    from tokentracker.collector.database import UsageDatabase

    http, _ = client
    inits: list[UsageDatabase] = []
    releases: list[int] = []
    monkeypatch.setattr(UsageDatabase, "init", lambda self: inits.append(self))
    monkeypatch.setattr(main, "release_memory", lambda: releases.append(1))
    for path in ("/api/stats", "/api/pricing", "/api/settings", "/api/hosts"):
        assert http.get(path).status_code == 200
    assert inits == []
    assert len(releases) == 4


def test_ingest_prices_events_with_this_machines_rates(client) -> None:
    http, home = client
    (home / "ingest_token").write_text("secret\n")
    sent = EVENT | {"source_id": "s:2", "cost_usd": 999.0}
    response = http.post("/api/events", json={"host": "laptop", "events": [sent]}, headers={"Authorization": "Bearer secret"})
    assert response.status_code == 200

    cost = http.get("/api/stats", params={"host": "laptop"}).json()["cost_usd"]
    assert abs(cost - 10 * 4 / 1_000_000) < 1e-12  # claude-opus-5-5 input rate, not the sender's 999


def test_providers_endpoint_shows_the_label_of_a_pushed_source(client) -> None:
    http, home = client
    (home / "ingest_token").write_text("secret\n")
    pushed = {"source_id": "agent-eval:run/1:0", "provider": "agent-eval", "model": "local-model",
              "prompt_tokens": 90, "completion_tokens": 10, "timestamp": "2026-10-31T10:00:00Z"}
    for _ in range(2):  # a second push of the same events adds nothing
        response = http.post("/api/events", json={"host": "laptop", "events": [EVENT, pushed]}, headers={"Authorization": "Bearer secret"})
        assert response.status_code == 200

    rows = {row["provider"]: row for row in http.get("/api/providers").json()}
    assert set(rows) == {"claude", "agent-eval"}
    assert rows["agent-eval"]["total_tokens"] == 100 and rows["agent-eval"]["requests"] == 1
    assert rows["agent-eval"]["cost_usd"] is None  # a local model has no rate card
    assert http.get("/api/providers", params={"provider": "claude"}).json()[0]["total_tokens"] == 10
    assert 'id="providersChart"' in http.get("/").text


def test_ingest_rejects_an_event_with_a_bad_field(client) -> None:
    http, home = client
    (home / "ingest_token").write_text("secret\n")
    bad = EVENT | {"prompt_tokens": "lots"}
    response = http.post("/api/events", json={"host": "laptop", "events": [bad]}, headers={"Authorization": "Bearer secret"})
    assert response.status_code == 422


def test_highlights_endpoint_counts_chats_and_bots(client) -> None:
    http, home = client
    (home / "ingest_token").write_text("secret\n")
    assert http.get("/api/highlights").json() == {
        "chats": 0, "bots_used": 0, "bots_total": 0,
        "replies": 0, "tool_calls": 0, "tools_used": 0, "scheduled_runs": 0,
        "activity_since": {},
    }
    events = [EVENT | {"thread_id": "t1"}, EVENT | {"source_id": "s:2", "thread_id": "t2", "provider": "hermes"}]
    response = http.post("/api/events", json={"host": "laptop", "events": events}, headers={"Authorization": "Bearer secret"})
    assert response.status_code == 200

    body = http.get("/api/highlights").json()
    assert (body["chats"], body["bots_used"], body["bots_total"]) == (2, 2, 2)
    today = http.get("/api/highlights", params={"window": "today", "host": "laptop"}).json()
    assert (today["chats"], today["bots_used"], today["bots_total"]) == (0, 0, 2)  # the events are from 2026-10-31


def test_dashboard_has_the_activity_tiles(client) -> None:
    http, _ = client
    page = http.get("/").text
    for tile in ("chats", "replies", "bots", "toolCalls", "toolsUsed", "scheduledRuns"):
        assert f'id="{tile}"' in page
    assert 'id="threads"' not in page  # the Threads card is now the Chats tile
    script = http.get("/assets/app.js").text
    assert 'get("highlights")' in script and "#threads" not in script


def test_ingest_stores_the_activity_of_another_machine(client) -> None:
    http, home = client
    (home / "ingest_token").write_text("secret\n")
    activity = [
        {"source_id": "tool:c1", "kind": "tool_call", "name": "Bash", "thread_id": "t1", "timestamp": "2026-10-31T10:00:00Z"},
        {"source_id": "tool:c2", "kind": "tool_call", "name": "Edit", "thread_id": "t1", "timestamp": "2026-10-31T10:00:01Z"},
        {"source_id": "reply:m1", "kind": "reply", "thread_id": "t1", "timestamp": "2026-10-31T10:00:02Z"},
        {"source_id": "run:r1", "kind": "scheduled_run", "provider": "hermes", "timestamp": "2026-10-31T10:00:03Z"},
    ]
    for accepted in (4, 0):  # a second push of the same rows adds nothing
        response = http.post("/api/events", json={"host": "laptop", "events": [], "activity": activity}, headers={"Authorization": "Bearer secret"})
        assert response.status_code == 200 and response.json() == {"accepted": 0, "received": 0, "activity": accepted}

    counts = http.get("/api/highlights", params={"host": "laptop"}).json()
    assert (counts["replies"], counts["tool_calls"], counts["tools_used"], counts["scheduled_runs"]) == (1, 2, 2, 1)
    assert set(counts["activity_since"]) == {"claude", "hermes"}
    assert http.get("/api/highlights", params={"host": "desk"}).json()["tool_calls"] == 0
    bad = http.post("/api/events", json={"host": "laptop", "events": [], "activity": [{"kind": "reply"}]}, headers={"Authorization": "Bearer secret"})
    assert bad.status_code == 422


def test_the_forwarder_and_the_ingest_endpoint_agree_on_the_wire_form(client, tmp_path) -> None:
    from dataclasses import replace

    from tokentracker.collector.database import UsageDatabase
    from tokentracker.collector.forwarder import Forwarder
    from tokentracker.collector.models import ActivityEvent, UsageEvent

    http, home = client
    (home / "ingest_token").write_text("secret\n")
    sender = UsageDatabase(tmp_path / "sender.db", hostname="laptop")
    sender.insert_events([UsageEvent(source_id="e1", thread_id="t1", host="laptop", prompt_tokens=5)])
    sender.insert_activity([
        ActivityEvent(source_id="tool:c1", kind="tool_call", name="Bash", thread_id="t1", project="repo", model="m"),
        ActivityEvent(source_id="run:r1", kind="scheduled_run", thread_id="t1"),
    ])
    settings = replace(get_settings(), remote_url="http://main", remote_token="secret", hostname="laptop")
    forwarder = Forwarder(settings, sender)
    forwarder._post = lambda payload: http.post("/api/events", json=payload, headers={"Authorization": "Bearer secret"}).json()

    assert forwarder.flush() == 3 and sender.pending_forward_count() == 0
    counts = http.get("/api/highlights", params={"host": "laptop"}).json()
    assert (counts["chats"], counts["tool_calls"], counts["tools_used"], counts["scheduled_runs"]) == (1, 1, 1, 1)


AUTH = {"Authorization": "Bearer secret"}


@pytest.mark.parametrize("change", [
    {"total_tokens": 2**63 - 1}, {"prompt_tokens": -1_000_000}, {"prompt_tokens": 10**23}, {"latency_ms": -1},
    {"timestamp": "0001-01-01T00:00:00Z"}, {"timestamp": "2099-01-01T00:00:00Z"},
    {"metadata_json": '{"reported_cost_usd":1e15}'}, {"metadata_json": '{"reported_cost_usd":1e999}'},
    {"metadata_json": '{"web_search_requests":-5}'}, {"metadata_json": "[" * 2000 + "]" * 2000},
    {"metadata_json": "{}" + " " * 5000}, {"model": "m" * 2000}, {"source_id": ""}, {"cost_usd": 1e300},
])
def test_ingest_refuses_values_out_of_bounds(client, change) -> None:
    http, home = client
    (home / "ingest_token").write_text("secret\n")
    response = http.post("/api/events", json={"host": "laptop", "events": [EVENT | change]}, headers=AUTH)
    assert response.status_code == 422
    assert http.get("/api/hosts").json() == []
    for path in ("stats", "series", "models", "highlights"):
        assert http.get(f"/api/{path}").status_code == 200


def test_ingest_refuses_nan_and_a_long_activity_name(client) -> None:
    http, home = client
    (home / "ingest_token").write_text("secret\n")
    body = b'{"host": "laptop", "events": [{"source_id": "n", "cost_usd": NaN}]}'
    assert http.post("/api/events", content=body, headers=AUTH).status_code == 422
    activity = [{"source_id": "a1", "kind": "tool_call", "name": "x" * 5000}]
    assert http.post("/api/events", json={"host": "laptop", "events": [], "activity": activity}, headers=AUTH).status_code == 422


def test_ingest_refuses_the_name_of_this_machine_from_a_remote(client) -> None:
    http, home = client
    (home / "ingest_token").write_text("secret\n")
    batch = {"host": "Main-Box", "events": [EVENT]}
    assert http.post("/api/events", json=batch, headers=AUTH).status_code == 422

    # A tool on this machine (for example model-benchmarks) posts straight to 127.0.0.1 with the machine's name.
    local = TestClient(http.app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 40000))
    proxied = local.post("/api/events", json=batch, headers=AUTH | {"X-Forwarded-For": "203.0.113.9"})
    assert proxied.status_code == 422  # Tailscale Funnel adds this header
    assert local.post("/api/events", json=batch, headers=AUTH).status_code == 200


def test_ingest_stops_reading_a_chunked_body_at_the_limit(client) -> None:
    import asyncio

    http, home = client
    (home / "ingest_token").write_text("secret\n")
    pulled = 0

    async def receive():
        nonlocal pulled
        pulled += 1
        return {"type": "http.request", "body": b" " * (1 << 20), "more_body": pulled < 300}

    sent = []

    async def send(message):
        sent.append(message)

    headers = [(b"host", b"127.0.0.1:8765"), (b"authorization", b"Bearer secret"), (b"transfer-encoding", b"chunked")]
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
             "path": "/api/events", "raw_path": b"/api/events", "root_path": "", "query_string": b"",
             "headers": headers, "client": ("127.0.0.1", 40000), "server": ("127.0.0.1", 8765)}
    asyncio.run(http.app(scope, receive, send))
    assert sent[0]["status"] == 413
    assert pulled < 20  # about 8 MB, not 300 MB


def test_ingest_token_and_settings_are_read_once(client, monkeypatch, tmp_path) -> None:
    from pathlib import Path

    import tokentracker.api.routes as routes

    http, home = client
    (home / "ingest_token").write_text("secret\n")
    monkeypatch.setattr(routes, "get_settings", lambda: pytest.fail("the ingest route read the settings again"))
    reads = []
    real_read = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: reads.append(self) or real_read(self, *a, **k))
    for _ in range(3):
        assert http.post("/api/events", json={}, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert len(reads) == 1

    (home / "ingest_token").write_text("rotated-token\n")  # `tracker ingest-token --rotate`
    assert http.post("/api/events", json={}, headers={"Authorization": "Bearer rotated-token"}).status_code == 422
    assert len(reads) == 2
    (home / "ingest_token").unlink()
    assert http.post("/api/events", json={}, headers=AUTH).status_code == 404


@pytest.mark.parametrize("host, status", [
    ("evil.example", 400), ("evil.example:8765", 400), ("127.0.0.1.evil.example", 400), ("", 400),
    ("127.0.0.1:8765", 200), ("localhost", 200), ("[::1]:8765", 200), ("spark.example.ts.net", 200),
    ("spark.example.ts.net:8443", 200), ("SPARK.example.ts.net.", 200),
])
def test_a_request_with_a_foreign_host_is_refused(client, host, status) -> None:
    http, _ = client
    for path in ("/api/threads", "/api/settings", "/"):
        assert http.get(path, headers={"Host": host}).status_code == status


def test_allowed_hosts_come_from_tailscale_and_the_environment(monkeypatch) -> None:
    import tokentracker.api.security as security

    monkeypatch.setenv("TOKEN_TRACKER_ALLOWED_HOSTS", " box.lan , 192.0.2.7 ")
    assert security.allowed_hosts("0.0.0.0", None) == {"127.0.0.1", "localhost", "::1", "box.lan", "192.0.2.7"}
    assert "spark.example.ts.net" in security.allowed_hosts("127.0.0.1", "spark.example.ts.net")


def test_a_tailscale_name_that_comes_after_the_start_is_found(monkeypatch) -> None:
    import asyncio

    import tokentracker.api.security as security

    names = iter([None, "spark.example.ts.net"])  # tailscaled is not ready yet at the start
    monkeypatch.setattr(security, "tailscale_dns_name", lambda: next(names))
    check = security.HostCheck(app=None, bind_host="127.0.0.1")
    assert not asyncio.run(check.is_allowed("spark.example.ts.net"))  # no second look inside the minute
    check._retry_at = 0.0
    assert asyncio.run(check.is_allowed("spark.example.ts.net"))
    assert not asyncio.run(check.is_allowed("evil.example"))  # the name is known now: no third look


def test_responses_have_security_headers_and_no_api_docs(client) -> None:
    http, _ = client
    for path in ("/", "/assets/app.js", "/api/stats"):
        headers = http.get(path).headers
        assert headers["x-content-type-options"] == "nosniff" and headers["x-frame-options"] == "DENY"
        assert headers["referrer-policy"] == "no-referrer"
        assert "default-src 'self'" in headers["content-security-policy"]
        assert "frame-ancestors 'none'" in headers["content-security-policy"]
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert http.get(path).status_code == 404
    # The policy allows no inline script or style, so the dashboard must have none.
    page, script = http.get("/").text, http.get("/assets/app.js").text
    assert "<script>" not in page and "style=" not in page and "style=" not in script
    assert "innerHTML = `<span>${periodLabel" not in script


def test_the_wire_models_have_every_field_of_the_dataclasses() -> None:
    from dataclasses import fields

    from tokentracker.api.routes import WireActivity, WireEvent
    from tokentracker.collector.models import ActivityEvent, UsageEvent

    assert set(WireEvent.model_fields) == {field.name for field in fields(UsageEvent)}
    assert set(WireActivity.model_fields) == {field.name for field in fields(ActivityEvent)}
