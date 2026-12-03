from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from tokentracker.collector.parser import (
    ClaudeTranscript,
    GatewayLog,
    parse_claude_jsonl,
    parse_claude_record,
    parse_cline_record,
    parse_cline_sqlite,
    parse_cline_task_history,
    parse_gateway_record,
    parse_hermes_activity,
    parse_hermes_state_db,
    session_project,
)


def test_parse_claude_record_extracts_usage() -> None:
    payload = {
        "timestamp": "2026-07-23T10:00:00Z",
        "sessionId": "session-1",
        "uuid": "message-1",
        "message": {
            "model": "claude-3-5-sonnet",
            "usage": {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 5, "cache_creation_input_tokens": 7},
        },
    }

    event = parse_claude_record(payload, Path("chat.jsonl"), 3, Path("."))

    assert event is not None
    assert event.provider == "claude"
    assert event.conversation_id == "session-1"
    assert event.thread_id == "session-1"  # a thread is the session, not one line
    assert event.total_tokens == 132


def test_parse_claude_jsonl_counts_each_response_once(tmp_path) -> None:
    """Claude Code writes one line per content block; all lines repeat the same usage."""
    usage = {"input_tokens": 4, "output_tokens": 562, "cache_read_input_tokens": 24174, "cache_creation_input_tokens": 0}
    lines = [
        {"type": "user", "uuid": "u0", "sessionId": "s", "message": {"role": "user", "content": "hi"}},
        {"type": "assistant", "uuid": "u1", "requestId": "req_1", "sessionId": "s", "timestamp": "2026-10-31T10:00:00.100Z",
         "message": {"id": "msg_1", "model": "claude-opus-5-5", "usage": usage, "content": [{"type": "thinking"}]}},
        {"type": "assistant", "uuid": "u2", "requestId": "req_1", "sessionId": "s", "timestamp": "2026-10-31T10:00:00.200Z",
         "message": {"id": "msg_1", "model": "claude-opus-5-5", "usage": usage, "content": [{"type": "text"}]}},
        {"type": "assistant", "uuid": "u3", "requestId": "req_1", "sessionId": "s", "timestamp": "2026-10-31T10:00:00.300Z",
         "message": {"id": "msg_1", "model": "claude-opus-5-5", "usage": usage, "content": [{"type": "tool_use"}]}},
        {"type": "assistant", "uuid": "u4", "requestId": "req_2", "sessionId": "s", "timestamp": "2026-10-31T10:00:05Z",
         "message": {"id": "msg_2", "model": "claude-opus-5-5", "usage": usage, "content": [{"type": "text"}]}},
        # No ids at all: counted per line, as before.
        {"type": "assistant", "uuid": "u5", "sessionId": "s", "timestamp": "2026-10-31T10:00:06Z",
         "message": {"model": "claude-opus-5-5", "usage": usage}},
    ]
    path = tmp_path / "chat.jsonl"
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))

    events = list(parse_claude_jsonl(path, tmp_path))

    assert [event.source_id.rsplit(":", 1)[1] for event in events] == ["2", "5", "6"]
    assert events[0].total_tokens == 4 + 562 + 24174
    assert json.loads(events[0].metadata_json)["message_id"] == "msg_1"
    assert {event.thread_id for event in events} == {"s"}


def test_parse_claude_record_keeps_pricing_fields() -> None:
    payload = {
        "timestamp": "2026-10-31T10:00:00Z",
        "sessionId": "s",
        "uuid": "m",
        "message": {
            "id": "msg_x",
            "model": "claude-opus-5-5",
            "usage": {
                "input_tokens": 4,
                "output_tokens": 10,
                "cache_creation_input_tokens": 1718,
                "cache_read_input_tokens": 195596,
                "cache_creation": {"ephemeral_1h_input_tokens": 1718, "ephemeral_5m_input_tokens": 0},
                "speed": "fast",
                "inference_geo": "us",
                "service_tier": "standard",
                "server_tool_use": {"web_search_requests": 2, "web_fetch_requests": 1},
            },
        },
    }

    event = parse_claude_record(payload, Path("chat.jsonl"), 1, Path("."))

    assert event is not None
    assert json.loads(event.metadata_json) == {
        "message_id": "msg_x",
        "cache_write_1h_tokens": 1718,
        "speed": "fast",
        "inference_geo": "us",
        "web_search_requests": 2,
    }


def test_parse_claude_record_omits_default_pricing_fields() -> None:
    payload = {"message": {"model": "claude-opus-5-5", "usage": {"input_tokens": 1, "output_tokens": 1, "speed": "standard", "inference_geo": "global"}}}
    event = parse_claude_record(payload, Path("chat.jsonl"), 1, Path("."))
    assert event is not None
    assert event.metadata_json == "{}"


def test_parse_claude_record_ignores_records_without_usage() -> None:
    event = parse_claude_record({"message": {"model": "claude-3-5-sonnet"}}, Path("chat.jsonl"), 1, Path("."))
    assert event is None


def test_parse_cline_record_extracts_nested_usage() -> None:
    payload = {
        "timestamp": "2026-08-01T12:00:00Z",
        "taskId": "task-1",
        "message": {
            "message": {
                "model": "deepseek/deepseek-v4-flash",
                "usage": {"input_tokens": 200, "output_tokens": 40, "cacheReadInputTokens": 10, "cacheCreationInputTokens": 15},
            }
        },
    }

    event = parse_cline_record(payload, "cline:1")

    assert event is not None
    assert event.provider == "cline"
    assert event.thread_id == "task-1"
    assert event.model == "deepseek/deepseek-v4-flash"
    assert event.prompt_tokens == 200
    assert event.completion_tokens == 40
    assert event.cache_read_tokens == 10
    assert event.cache_write_tokens == 15
    assert event.total_tokens == 265
    assert event.timestamp == datetime(2026, 8, 1, 12, 0, tzinfo=timezone.utc)


def test_parse_cline_record_handles_snake_case_keys() -> None:
    payload = {
        "message": {
            "usage": {
                "input_tokens": 50,
                "output_tokens": 10,
                "cache_read_input_tokens": 2,
                "cache_creation_input_tokens": 3,
                "reasoning_tokens": 4,
            }
        }
    }

    event = parse_cline_record(payload, "cline:2")

    assert event is not None
    assert event.total_tokens == 69


def test_parse_cline_record_ignores_messages_without_usage() -> None:
    event = parse_cline_record({"message": {"message": {"model": "model"}}}, "cline:3")
    assert event is None


def test_parse_cline_sqlite_reads_cline_messages_table(tmp_path) -> None:
    db_path = tmp_path / "cline.db"
    connection = sqlite3.connect(db_path)
    connection.execute("CREATE TABLE cline_messages (id TEXT PRIMARY KEY, timestamp TEXT, message TEXT)")
    message = {
        "timestamp": "2026-08-01T10:00:00Z",
        "message": {
            "model": "claude-3-7-sonnet",
            "usage": {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 5, "cache_creation_input_tokens": 7},
        },
    }
    connection.execute("INSERT INTO cline_messages (id, timestamp, message) VALUES (?, ?, ?)", ("m1", "2026-08-01T10:00:00Z", json.dumps(message)))
    connection.commit()
    connection.close()

    events = list(parse_cline_sqlite(db_path))

    assert len(events) == 1
    event = events[0]
    assert event.provider == "cline"
    assert event.model == "claude-3-7-sonnet"
    assert event.total_tokens == 132


def test_parse_cline_sqlite_ignores_non_cline_databases(tmp_path) -> None:
    db_path = tmp_path / "other.db"
    connection = sqlite3.connect(db_path)
    connection.execute("CREATE TABLE something_else (id TEXT)")
    connection.commit()
    connection.close()

    assert list(parse_cline_sqlite(db_path)) == []


def test_parse_cline_task_history_extracts_usage(tmp_path) -> None:
    history = [
        {
            "id": "1785782429653",
            "ulid": "01KZ4ETSZ1KC1Y6V7B02RR11DT",
            "ts": 1785782943608,
            "task": "write a poem",
            "tokensIn": 73347,
            "tokensOut": 1881,
            "cacheWrites": 0,
            "cacheReads": 43930,
            "totalCost": 0,
            "size": 55944,
            "cwdOnTaskInitialization": "/home/colin-spark/Projects/blog",
            "isFavorited": False,
            "modelId": "deepseek-v4-flash",
        },
        {
            "id": "1785782429655",
            "ulid": "01KZ4ETSZ1KC1Y6V7B02RR11DU",
            "ts": 1785782945000,
            "task": "paid task",
            "tokensIn": 1000,
            "tokensOut": 100,
            "cacheWrites": 0,
            "cacheReads": 0,
            "totalCost": 0.0123,
            "modelId": "anthropic/claude-sonnet-5-5",
        },
        {
            "id": "1785782429654",
            "ulid": "01KZ4ETSZ1KC1Y6V7B02RR11DT",
            "ts": 1785782944000,
            "task": "empty task",
            "tokensIn": 0,
            "tokensOut": 0,
            "cacheWrites": 0,
            "cacheReads": 0,
            "modelId": "deepseek-v4-flash",
        },
    ]
    path = tmp_path / "taskHistory.json"
    path.write_text(json.dumps(history))

    events = list(parse_cline_task_history(path))

    assert len(events) == 2
    assert json.loads(events[1].metadata_json) == {"reported_cost_usd": 0.0123}
    event = events[0]
    assert event.metadata_json == "{}"
    assert event.provider == "cline"
    assert event.model == "deepseek-v4-flash"
    assert event.thread_id == "01KZ4ETSZ1KC1Y6V7B02RR11DT"
    assert event.project == "blog"
    assert event.prompt_tokens == 73347
    assert event.completion_tokens == 1881
    assert event.cache_read_tokens == 43930
    assert event.cache_write_tokens == 0
    assert event.total_tokens == 73347 + 1881 + 43930
    assert event.timestamp == datetime(2026, 8, 3, 18, 49, 3, 608000, tzinfo=timezone.utc)


def test_parse_cline_task_history_skips_missing_file(tmp_path) -> None:
    assert list(parse_cline_task_history(tmp_path / "nope.json")) == []


def test_parse_hermes_state_db_reads_finished_and_open_sessions(tmp_path) -> None:
    db_path = tmp_path / "state.db"
    connection = sqlite3.connect(db_path)
    connection.execute(
        """CREATE TABLE sessions (
            id TEXT PRIMARY KEY, source TEXT, model TEXT, title TEXT,
            started_at REAL, ended_at REAL, cwd TEXT, git_repo_root TEXT,
            input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,
            cache_write_tokens INTEGER, reasoning_tokens INTEGER
        )"""
    )
    connection.execute(
        """INSERT INTO sessions (id, source, model, title, started_at, ended_at, cwd, git_repo_root,
            input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            "20260807_182535_554eb9", "cli", "deepseek-v4-flash", "my session",
            1785782943.608, 1785783000.0, "/home/colin-spark/Projects/blog",
            "/home/colin-spark/Projects/blog", 100, 20, 5, 7, 3,
        ),
    )
    # In-progress session (ended_at NULL) is included so usage shows live.
    connection.execute(
        """INSERT INTO sessions (id, source, model, started_at, ended_at, cwd, git_repo_root,
            input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        ("live_session", "cli", "deepseek-v4-flash", 1785782943.608, None,
         "/tmp/x", "/tmp/x", 999, 999, 0, 0, 0),
    )
    connection.commit()
    connection.close()

    events = {event.thread_id: event for event in parse_hermes_state_db(db_path)}

    assert set(events) == {"20260807_182535_554eb9", "live_session"}
    live = events["live_session"]
    assert live.total_tokens == 1998
    assert json.loads(live.metadata_json)["ended_at"] is None
    event = events["20260807_182535_554eb9"]
    assert event.provider == "hermes"
    assert event.model == "deepseek-v4-flash"
    assert event.thread_id == "20260807_182535_554eb9"
    assert event.conversation_id == "20260807_182535_554eb9"
    assert event.project == "blog"
    assert event.prompt_tokens == 100
    assert event.completion_tokens == 20
    assert event.cache_read_tokens == 5
    assert event.cache_write_tokens == 7
    assert event.reasoning_tokens == 3
    assert event.total_tokens == 135
    assert event.timestamp == datetime(2026, 8, 3, 18, 49, 3, 608000, tzinfo=timezone.utc)


def test_parse_hermes_state_db_keeps_reported_cost(tmp_path) -> None:
    db_path = tmp_path / "state.db"
    connection = sqlite3.connect(db_path)
    connection.execute(
        """CREATE TABLE sessions (
            id TEXT PRIMARY KEY, source TEXT, model TEXT, started_at REAL, ended_at REAL,
            input_tokens INTEGER, output_tokens INTEGER,
            estimated_cost_usd REAL, actual_cost_usd REAL, cost_source TEXT
        )"""
    )
    connection.executemany(
        "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("hosted", "cli", "anthropic/claude-sonnet-5-5", 1785782943.6, None, 100, 20, 0.25, 0.31, "provider"),
            ("local", "cli", "deepseek-v4-flash-0731", 1785782943.6, None, 100, 20, 0.0, None, "none"),
        ],
    )
    connection.commit()
    connection.close()

    events = {event.thread_id: json.loads(event.metadata_json) for event in parse_hermes_state_db(db_path)}

    assert events["hosted"]["reported_cost_usd"] == 0.31
    assert events["hosted"]["hermes_cost_source"] == "provider"
    assert "reported_cost_usd" not in events["local"]
    assert events["local"]["cwd"] is None  # column absent in this schema


def test_parse_hermes_state_db_skips_missing_file(tmp_path) -> None:
    assert list(parse_hermes_state_db(tmp_path / "nope.db")) == []


def _assistant(message_id: str, block: str, tokens: int = 7) -> str:
    return json.dumps({
        "type": "assistant", "sessionId": "s", "timestamp": "2026-10-31T10:00:00Z",
        "message": {"id": message_id, "model": "claude-opus-5-5", "usage": {"input_tokens": tokens, "output_tokens": 1},
                    "content": [{"type": block}]},
    }) + "\n"


def test_transcript_reads_match_a_full_parse(tmp_path) -> None:
    path = tmp_path / "chat.jsonl"
    reader = ClaudeTranscript(path, tmp_path)
    path.write_text(_assistant("msg_1", "thinking") + "\n")
    first = reader.read()
    # The rest of msg_1 arrives in the next read: it must not count again.
    with path.open("a") as handle:
        handle.write(_assistant("msg_1", "text") + _assistant("msg_2", "text"))
    second = reader.read()
    assert reader.read() == []

    ids = [event.source_id.rsplit(":", 1)[1] for event in first + second]
    assert ids == ["1", "4"]
    assert [event.source_id for event in first + second] == [event.source_id for event in parse_claude_jsonl(path, tmp_path)]


def test_transcript_waits_for_a_line_being_written(tmp_path) -> None:
    path = tmp_path / "chat.jsonl"
    line = _assistant("msg_1", "text")
    path.write_text(line[:20])
    reader = ClaudeTranscript(path, tmp_path)
    assert reader.read() == []

    with path.open("a") as handle:
        handle.write(line[20:] + _assistant("msg_2", "text"))
    events = reader.read()
    assert [event.source_id.rsplit(":", 1)[1] for event in events] == ["1", "2"]


def test_transcript_counts_a_final_line_without_newline_once(tmp_path) -> None:
    path = tmp_path / "chat.jsonl"
    path.write_text(_assistant("msg_1", "text").rstrip("\n"))
    reader = ClaudeTranscript(path, tmp_path)
    assert len(reader.read()) == 1
    with path.open("a") as handle:
        handle.write("\n" + _assistant("msg_2", "text"))
    events = reader.read()
    assert [event.source_id.rsplit(":", 1)[1] for event in events] == ["2"]


def test_transcript_starts_over_when_shrunk_or_rewritten(tmp_path) -> None:
    path = tmp_path / "chat.jsonl"
    path.write_text(_assistant("msg_1", "text") + _assistant("msg_2", "text"))
    reader = ClaudeTranscript(path, tmp_path)
    assert len(reader.read()) == 2

    path.write_text(_assistant("msg_3", "text"))  # shorter: truncated and rewritten
    events = reader.read()
    assert [json.loads(event.metadata_json)["message_id"] for event in events] == ["msg_3"]

    # Same length or longer but different content: the byte before the offset is no longer a newline.
    path.write_text(_assistant("msg_4", "text", tokens=12345) + _assistant("msg_5", "text"))
    events = reader.read()
    assert [json.loads(event.metadata_json)["message_id"] for event in events] == ["msg_4", "msg_5"]


def test_transcript_ignores_lines_that_are_not_objects(tmp_path) -> None:
    path = tmp_path / "chat.jsonl"
    path.write_text("[1, 2]\n" + _assistant("msg_1", "text"))
    assert len(parse_claude_jsonl(path, tmp_path)) == 1


def _gateway(message_id: str, tokens: int = 7) -> str:
    return json.dumps({
        "ts": "2026-10-31T10:00:05.250Z", "id": message_id, "model": "deepseek-v4-flash-0731", "dest": "deepseek",
        "session": "s1", "usage": {"input_tokens": tokens, "output_tokens": 2, "cache_read_input_tokens": 3},
    }) + "\n"


def test_parse_gateway_record_extracts_usage() -> None:
    event = parse_gateway_record(json.loads(_gateway("chatcmpl-1")))
    assert event is not None
    assert (event.source_id, event.provider, event.model) == ("gateway:chatcmpl-1", "claude", "deepseek-v4-flash-0731")
    assert (event.prompt_tokens, event.completion_tokens, event.cache_read_tokens, event.total_tokens) == (7, 2, 3, 12)
    assert event.conversation_id == event.thread_id == "s1" and event.project is None
    assert event.timestamp == datetime(2026, 10, 31, 10, 0, 5, 250000, tzinfo=timezone.utc)
    assert json.loads(event.metadata_json) == {"message_id": "chatcmpl-1", "via": "gateway"}
    assert parse_gateway_record({"usage": {"input_tokens": 5}}) is None  # no id: it cannot be matched with a transcript
    assert parse_gateway_record({"id": "x", "usage": {"input_tokens": 0}}) is None


def test_gateway_log_reads_complete_lines_incrementally(tmp_path) -> None:
    path = tmp_path / "gateway-usage.jsonl"
    log = GatewayLog(path)
    assert log.read() == []  # no file yet
    first, second = _gateway("a"), _gateway("b")
    path.write_text(first + "not json\n" + second[:10])
    assert [(offset, event.source_id) for offset, event in log.read()] == [(0, "gateway:a")]
    assert log.offset == len(first) + len("not json\n")  # the line being written waits
    with path.open("a") as handle:
        handle.write(second[10:])
    assert [(offset, event.source_id) for offset, event in log.read()] == [(len(first) + 9, "gateway:b")]
    assert log.read() == []

    path.write_text(_gateway("c"))  # shrunk: start over
    assert [event.source_id for _, event in log.read()] == ["gateway:c"]
    replacement = tmp_path / "new.jsonl"
    replacement.write_text(_gateway("d") * 3)
    replacement.replace(path)  # another inode: start over
    assert [event.source_id for _, event in log.read(limit=len(_gateway("d")) + 5)] == ["gateway:d"]
    assert len(log.read()) == 2


def test_session_project_finds_the_transcript_of_a_session(tmp_path) -> None:
    (tmp_path / "proj").mkdir()
    (tmp_path / "proj" / "s1.jsonl").write_text("")
    assert session_project(tmp_path, "s1") == "proj"
    assert session_project(tmp_path, "s2") is None and session_project(tmp_path, None) is None


def _line(kind: str, **fields) -> str:
    return json.dumps({"type": kind, "sessionId": "s", "timestamp": "2026-10-31T10:00:00Z"} | fields) + "\n"


def _reply(message_id: str, content: list, stop_reason: str | None = None, **fields) -> str:
    message = {"id": message_id, "model": "claude-opus-5-5", "stop_reason": stop_reason,
               "usage": {"input_tokens": 7, "output_tokens": 1}, "content": content}
    return _line("assistant", message=message, **fields)


def _tool(call_id: str, name: str) -> dict:
    return {"type": "tool_use", "id": call_id, "name": name, "input": {}}


def test_transcript_collects_tool_calls_replies_and_scheduled_runs(tmp_path) -> None:
    path = tmp_path / "proj" / "chat.jsonl"
    path.parent.mkdir()
    path.write_text(
        _reply("msg_1", [{"type": "thinking"}])
        + _reply("msg_1", [_tool("toolu_1", "Bash")], "tool_use")
        + _reply("msg_1", [_tool("toolu_2", "Edit"), {"type": "server_tool_use", "id": "srv_1", "name": "web_search"}], "tool_use")
        + _reply("msg_2", [{"type": "text"}], "end_turn")
        + _reply("msg_3", [_tool("toolu_3", "Read")], "end_turn", isSidechain=True)  # a subagent: no reply
        + _line("system", subtype="scheduled_task_fire", uuid="fire-1", taskId="t1")
        + _line("system", subtype="turn_duration", uuid="other")
        + _line("user", message={"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1"}]})
    )
    reader = ClaudeTranscript(path, tmp_path)

    assert len(reader.read()) == 3  # one usage event for each response, as before
    found = {event.source_id: event for event in reader.activity}
    assert {source_id: (event.kind, event.name) for source_id, event in found.items()} == {
        "tool:toolu_1": ("tool_call", "Bash"),
        "tool:toolu_2": ("tool_call", "Edit"),
        "tool:srv_1": ("tool_call", "web_search"),
        "tool:toolu_3": ("tool_call", "Read"),
        "reply:msg_2": ("reply", None),
        "run:fire-1": ("scheduled_run", None),
    }
    call = found["tool:toolu_1"]
    assert (call.thread_id, call.project, call.provider, call.model) == ("s", "proj", "claude", "claude-opus-5-5")
    assert call.timestamp == datetime(2026, 10, 31, 10, tzinfo=timezone.utc)
    assert found["run:fire-1"].model is None


def test_transcript_activity_holds_only_the_last_read(tmp_path) -> None:
    path = tmp_path / "chat.jsonl"
    path.write_text(_reply("msg_1", [{"type": "thinking"}]))
    reader = ClaudeTranscript(path, tmp_path)
    assert len(reader.read()) == 1 and reader.activity == []

    # The tool call of msg_1 arrives later: the response is already counted, the call is not.
    with path.open("a") as handle:
        handle.write(_reply("msg_1", [_tool("toolu_1", "Bash")], "tool_use"))
    assert reader.read() == []
    assert [event.source_id for event in reader.activity] == ["tool:toolu_1"]
    assert reader.read() == [] and reader.activity == []


def _hermes_chat_db(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, model TEXT, started_at REAL, cwd TEXT, git_repo_root TEXT)")
    connection.execute(
        """CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT, content TEXT,
            tool_call_id TEXT, tool_calls TEXT, tool_name TEXT, timestamp REAL, finish_reason TEXT)"""
    )
    for session, source in (("chat", "discord"), ("cron_1", "cron"), ("cron_2", "cron"), ("sub", "subagent")):
        connection.execute("INSERT INTO sessions VALUES (?, ?, 'deepseek-v4-flash', 1793000000.0, '/home/u/blog', NULL)", (session, source))
    return connection


def _hermes_message(connection, session, role, timestamp, *, content=None, call_id=None, tool=None, calls=None, finish=None) -> None:
    connection.execute(
        "INSERT INTO messages (session_id, role, content, tool_call_id, tool_calls, tool_name, timestamp, finish_reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (session, role, content, call_id, calls, tool, timestamp, finish),
    )
    connection.commit()


def test_parse_hermes_activity_counts_each_action_once(tmp_path) -> None:
    path = tmp_path / "state.db"
    connection = _hermes_chat_db(path)
    add = lambda *args, **fields: _hermes_message(connection, *args, **fields)  # noqa: E731
    add("chat", "user", 1793000001.0, content="hi")
    add("chat", "assistant", 1793000002.0, calls="[{}]", finish="tool_calls")
    add("chat", "tool", 1793000003.0, call_id="call_1", tool="terminal")
    add("chat", "assistant", 1793000004.0, content="Let me verify.", finish="verification_required")
    add("chat", "assistant", 1793000005.0, content="Done.", finish="stop")
    # A compaction writes a summary, then the kept rows again with new ids and times.
    add("chat", "assistant", 1793000090.0, content="[CONTEXT COMPACTION] summary")
    add("chat", "tool", 1793000091.0, call_id="call_1", tool="terminal")
    add("chat", "assistant", 1793000092.0, content="Done.", finish="stop")
    add("cron_1", "tool", 1793000100.0, call_id="call_2", tool="web_search")
    add("cron_1", "assistant", 1793000101.0, content="Report sent.", finish="stop")
    add("sub", "tool", 1793000200.0, call_id="call_3", tool="terminal")
    add("sub", "assistant", 1793000201.0, content="Result for the parent.", finish="stop")
    add("cron_2", "user", 1793000250.0, content="The schedule fired, the model server did not answer.")

    events, newest = parse_hermes_activity(path)

    assert newest == 13
    found = {event.source_id: event for event in reversed(events)}  # the first row of a key is the one stored
    kinds = sorted((event.kind, event.thread_id, event.name) for event in found.values())
    assert kinds == [
        ("reply", "chat", None), ("reply", "cron_1", None),
        ("scheduled_run", "cron_1", None), ("scheduled_run", "cron_2", None),
        ("tool_call", "chat", "terminal"), ("tool_call", "cron_1", "web_search"), ("tool_call", "sub", "terminal"),
    ]
    call = found["hermes:tool:chat:call_1"]
    assert (call.provider, call.project, call.model) == ("hermes", "blog", "deepseek-v4-flash")
    assert call.timestamp == datetime.fromtimestamp(1793000003.0, tz=timezone.utc)  # not the time of the copy
    assert found["hermes:run:cron_1"].timestamp == datetime.fromtimestamp(1793000000.0, tz=timezone.utc)

    assert parse_hermes_activity(path, after=newest) == ([], newest)
    add("cron_1", "tool", 1793000300.0, call_id="call_4", tool="read_file")
    later, newest = parse_hermes_activity(path, after=newest)
    assert [event.source_id for event in later] == ["hermes:run:cron_1", "hermes:tool:cron_1:call_4"] and newest == 14
    # A cursor beyond the newest row means the file was replaced: start over.
    again = {event.source_id for event in parse_hermes_activity(path, after=500)[0]}
    assert again == set(found) | {"hermes:tool:cron_1:call_4"}
    connection.close()


def test_parse_hermes_activity_needs_the_messages_table(tmp_path) -> None:
    path = tmp_path / "state.db"
    sqlite3.connect(path).execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT)").connection.close()
    assert parse_hermes_activity(path, after=7) == ([], 0)
    assert parse_hermes_activity(tmp_path / "missing.db", after=7) == ([], 0)


def test_foreign_databases_are_read_only_and_one_bad_cline_row_is_skipped(tmp_path):
    from tokentracker.collector.parser import _open_foreign_db, parse_cline_sqlite

    db = tmp_path / "cline.db"
    connection = sqlite3.connect(db)
    connection.execute("CREATE TABLE cline_messages (id INTEGER PRIMARY KEY, message TEXT, timestamp TEXT)")
    good = {"message": {"usage": {"input_tokens": 7}}, "model": "m"}
    rows = [(1, "{not json", None), (2, '{"usage": {"input_tokens": NaN}}', None), (3, json.dumps(good), "2026-10-31T10:00:00Z")]
    connection.executemany("INSERT INTO cline_messages VALUES (?, ?, ?)", rows)
    connection.commit()
    connection.close()

    assert [event.prompt_tokens for event in parse_cline_sqlite(db)] == [7]
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        _open_foreign_db(db).execute("DELETE FROM cline_messages")


def test_a_hostile_view_in_a_hermes_database_cannot_hang_the_parser(tmp_path, monkeypatch):
    import threading

    import tokentracker.collector.parser as parser

    db = tmp_path / "state.db"
    connection = sqlite3.connect(db)
    connection.execute(
        "CREATE VIEW sessions AS WITH RECURSIVE r(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM r) "
        "SELECT i AS id, 'm' AS model, 1 AS started_at, 1 AS input_tokens, 1 AS output_tokens FROM r WHERE i < 0"
    )
    connection.commit()
    connection.close()
    monkeypatch.setattr(parser, "FOREIGN_DB_SECONDS", 0.5)
    result = []
    worker = threading.Thread(target=lambda: result.append(list(parser.parse_hermes_state_db(db))), daemon=True)
    worker.start()
    worker.join(10)
    assert not worker.is_alive() and result == [[]]
