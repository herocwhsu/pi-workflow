#!/usr/bin/env python3
"""Unit tests for sync-cli-sessions.py (Claude Code, Codex CLI & agy -> Langfuse)."""

import importlib.util
import json
import os
import pathlib
import sqlite3
import tempfile
import unittest

SCRIPT_PATH = pathlib.Path(__file__).with_name("sync-cli-sessions.py")


def load_module():
    spec = importlib.util.spec_from_file_location("sync_cli_sessions", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def write_jsonl(path: pathlib.Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def pb(*fields) -> bytes:
    """Encode (field_no, value) pairs: int -> varint, str/bytes -> length-delimited."""
    out = bytearray()
    for num, val in fields:
        if isinstance(val, int):
            out += _varint(num << 3) + _varint(val)
        else:
            raw = val.encode() if isinstance(val, str) else val
            out += _varint((num << 3) | 2) + _varint(len(raw)) + raw
    return bytes(out)


def ts(sec: int, nanos: int = 0) -> bytes:
    return pb((1, sec), (2, nanos)) if nanos else pb((1, sec))


def write_agy_db(path: pathlib.Path, conv_id: str, steps: list[tuple[int, int, int, bytes]],
                 gens: list[bytes], workspace: str, parent: str = "", root: str = "") -> None:
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE steps (idx integer PRIMARY KEY, step_type integer, status integer, "
               "error_details blob, step_payload blob)")
    db.execute("CREATE TABLE gen_metadata (idx integer PRIMARY KEY, data blob)")
    db.execute("CREATE TABLE trajectory_metadata_blob (id text PRIMARY KEY, data blob)")
    for idx, stype, status, payload in steps:
        db.execute("INSERT INTO steps VALUES (?,?,?,?,?)", (idx, stype, status, None, payload))
    for i, g in enumerate(gens):
        db.execute("INSERT INTO gen_metadata VALUES (?,?)", (i, g))
    meta = [(6, root or conv_id), (7, workspace)]
    if parent:
        meta.append((5, parent))
    db.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)", (pb(*meta),))
    db.commit()
    db.close()


class TestSyncCliSessions(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()

    def test_claude_session_merges_message_blocks_links_tools_subagents_and_redacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            sess_id = "sess-claude-001"
            main_jsonl = root / f"{sess_id}.jsonl"
            sub_jsonl = root / sess_id / "subagents" / "agent-sub123.jsonl"

            write_jsonl(main_jsonl, [
                {
                    "type": "api-request-route",
                    "provider": "customEndpoint",
                    "sessionId": sess_id,
                },
                {
                    "type": "user",
                    "uuid": "u-1",
                    "isSidechain": False,
                    "sessionId": sess_id,
                    "cwd": "/Users/dev/Project/reseller-simulator",
                    "gitBranch": "feat/VOR-33869",
                    "timestamp": "2026-12-10T06:00:00.000Z",
                    "message": {
                        "role": "user",
                        "content": "Fix bug with API_KEY=supersecret123456",
                    },
                },
                # Claude emits multiple assistant rows for the same message.id (text + tool_use)
                {
                    "type": "assistant",
                    "uuid": "a-1a",
                    "isSidechain": False,
                    "sessionId": sess_id,
                    "timestamp": "2026-12-10T06:00:02.000Z",
                    "message": {
                        "id": "msg_1",
                        "role": "assistant",
                        "model": "claude-sonnet-5.5",
                        "content": [{"type": "text", "text": "Checking files"}],
                        "usage": {"input_tokens": 1000, "output_tokens": 10, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                    },
                },
                {
                    "type": "assistant",
                    "uuid": "a-1b",
                    "isSidechain": False,
                    "sessionId": sess_id,
                    "timestamp": "2026-12-10T06:00:03.000Z",
                    "message": {
                        "id": "msg_1",
                        "role": "assistant",
                        "model": "claude-sonnet-5.5",
                        "content": [
                            {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "pytest"}},
                            {"type": "tool_use", "id": "toolu_2", "name": "Read", "input": {"file_path": "a.py"}},
                        ],
                        "usage": {"input_tokens": 1000, "output_tokens": 50, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                    },
                },
                {
                    "type": "user",
                    "uuid": "u-toolres",
                    "isSidechain": False,
                    "sessionId": sess_id,
                    "timestamp": "2026-12-10T06:00:05.000Z",
                    "message": {
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": "toolu_1", "content": "exit 1 failed", "is_error": True},
                            {"type": "tool_result", "tool_use_id": "toolu_2", "content": "file ok", "is_error": False},
                        ],
                    },
                },
                {
                    "type": "assistant",
                    "uuid": "a-2",
                    "isSidechain": False,
                    "sessionId": sess_id,
                    "timestamp": "2026-12-10T06:00:10.000Z",
                    "message": {
                        "id": "msg_2",
                        "role": "assistant",
                        "model": "claude-sonnet-5.5",
                        "content": [{"type": "text", "text": "Fixed it."}],
                        "usage": {"input_tokens": 2000, "output_tokens": 20, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                    },
                },
            ])

            write_jsonl(sub_jsonl, [
                {
                    "type": "user",
                    "uuid": "sub-u1",
                    "isSidechain": True,
                    "agentId": "sub123",
                    "sessionId": sess_id,
                    "timestamp": "2026-12-10T06:00:04.000Z",
                    "message": {"role": "user", "content": "Review this diff"},
                },
                {
                    "type": "assistant",
                    "uuid": "sub-a1",
                    "isSidechain": True,
                    "agentId": "sub123",
                    "sessionId": sess_id,
                    "timestamp": "2026-12-10T06:00:06.000Z",
                    "message": {
                        "id": "msg_sub_1",
                        "role": "assistant",
                        "model": "claude-opus-5.5",
                        "content": [{"type": "text", "text": "LGTM"}],
                        "usage": {"input_tokens": 500, "output_tokens": 10},
                    },
                },
            ])

            events1 = self.mod.parse_claude_session(main_jsonl, capture="sanitized")
            events2 = self.mod.parse_claude_session(main_jsonl, capture="sanitized")

            # Idempotent deterministic IDs
            self.assertEqual([e["id"] for e in events1], [e["id"] for e in events2])

            traces = [e for e in events1 if e["type"] == "trace-create"]
            gens = [e for e in events1 if e["type"] == "generation-create"]
            spans = [e for e in events1 if e["type"] == "span-create"]
            scores = [e for e in events1 if e["type"] == "score-create"]

            self.assertEqual(len(traces), 1)
            trace = traces[0]["body"]
            self.assertEqual(trace["sessionId"], sess_id)
            self.assertIn("agent:claude-kiro", trace["tags"])
            self.assertIn("project:reseller-simulator", trace["tags"])
            self.assertIn("work:feat/VOR-33869", trace["tags"])
            self.assertIn("API_KEY=<REDACTED>", trace["input"])
            self.assertNotIn("supersecret123456", trace["input"])
            # 2 main generations (msg_1 deduplicated + msg_2) + 1 subagent generation
            self.assertEqual(len(gens), 3)
            self.assertEqual(trace["metadata"]["turns"], 2)
            self.assertEqual(trace["metadata"]["input_tokens"], 3000)
            self.assertEqual(trace["metadata"]["output_tokens"], 70)
            self.assertGreater(trace["metadata"]["cost_usd"], 0)

            tool_spans = [s["body"] for s in spans if s["body"]["name"].startswith("tool:")]
            self.assertEqual(len(tool_spans), 2)
            bash_span = next(s for s in tool_spans if s["name"] == "tool:Bash")
            self.assertEqual(bash_span["level"], "ERROR")
            read_span = next(s for s in tool_spans if s["name"] == "tool:Read")
            self.assertEqual(read_span["level"], "DEFAULT")

            sub_spans = [s["body"] for s in spans if s["body"]["name"].startswith("subagent:")]
            self.assertEqual(len(sub_spans), 1)
            self.assertEqual(sub_spans[0]["traceId"], trace["id"])

            # 1 of 2 tool calls succeeded -> tool_success_rate = 0.5
            self.assertEqual(len(scores), 1)
            self.assertEqual(scores[0]["body"]["name"], "tool_success_rate")
            self.assertAlmostEqual(scores[0]["body"]["value"], 0.5)

    def test_codex_session_parses_turns_usage_tools_and_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            jsonl = pathlib.Path(tmp) / "rollout-2026-12-10T07-09-00-sess-codex-001.jsonl"
            write_jsonl(jsonl, [
                {
                    "timestamp": "2026-12-10T07:09:10.000Z",
                    "type": "session_meta",
                    "payload": {
                        "id": "sess-codex-001",
                        "cwd": "/Users/dev/Project/reseller-simulator",
                        "model_provider": "kiro",
                        "cli_version": "0.174.0",
                    },
                },
                {
                    "timestamp": "2026-12-10T07:09:10.100Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "task_started",
                        "turn_attribution": {"turn_id": "turn-1"},
                    },
                },
                {
                    "timestamp": "2026-12-10T07:09:10.200Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "thread_settings_applied",
                        "thread_settings": {"model": "claude-sonnet-5.5"},
                    },
                },
                {
                    "timestamp": "2026-12-10T07:09:10.300Z",
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Run tests and check status"}],
                    },
                },
                {
                    "timestamp": "2026-12-10T07:09:11.000Z",
                    "type": "response_item",
                    "payload": {
                        "type": "custom_tool_call",
                        "call_id": "call_1",
                        "name": "exec_command",
                        "input": "pytest",
                    },
                },
                {
                    "timestamp": "2026-12-10T07:09:12.000Z",
                    "type": "response_item",
                    "payload": {
                        "type": "custom_tool_call_output",
                        "call_id": "call_1",
                        "output": "Command exited with code 0\n5 passed",
                    },
                },
                {
                    "timestamp": "2026-12-10T07:09:14.000Z",
                    "type": "token_usage_record",
                    "payload": {
                        "turn_id": "turn-1",
                        "response_id": "resp_1",
                        "model": "claude-sonnet-5.5",
                        "usage": {
                            "input_tokens": 5915,
                            "cached_input_tokens": 0,
                            "cache_write_input_tokens": 0,
                            "output_tokens": 40,
                            "total_tokens": 5955,
                        },
                    },
                },
                {
                    "timestamp": "2026-12-10T07:09:14.500Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "task_complete",
                        "turn_id": "turn-1",
                        "last_agent_message": "All 5 tests passed.",
                        "duration_ms": 4400,
                        "time_to_first_token_ms": 1200,
                    },
                },
            ])

            events = self.mod.parse_codex_session(jsonl, capture="sanitized")
            traces = [e for e in events if e["type"] == "trace-create"]
            gens = [e for e in events if e["type"] == "generation-create"]
            spans = [e for e in events if e["type"] == "span-create"]
            scores = [e for e in events if e["type"] == "score-create"]

            self.assertEqual(len(traces), 1)
            trace = traces[0]["body"]
            self.assertEqual(trace["sessionId"], "sess-codex-001")
            self.assertIn("agent:codex-kiro", trace["tags"])
            self.assertIn("project:reseller-simulator", trace["tags"])
            self.assertEqual(trace["input"], "Run tests and check status")
            self.assertEqual(trace["output"], "All 5 tests passed.")
            self.assertEqual(trace["metadata"]["input_tokens"], 5915)
            self.assertEqual(trace["metadata"]["output_tokens"], 40)
            self.assertGreater(trace["metadata"]["cost_usd"], 0)
            self.assertEqual(trace["metadata"]["duration_ms"], 4400)

            self.assertEqual(len(gens), 1)
            self.assertEqual(gens[0]["body"]["model"], "kiro/claude-sonnet-5.5")
            self.assertEqual(gens[0]["body"]["usage"]["input"], 5915)

            self.assertEqual(len(spans), 1)
            self.assertEqual(spans[0]["body"]["name"], "tool:exec_command")
            self.assertEqual(spans[0]["body"]["level"], "DEFAULT")

            self.assertEqual(len(scores), 1)
            self.assertAlmostEqual(scores[0]["body"]["value"], 1.0)

    def test_agy_session_parses_turns_usage_model_tools_and_errors(self):
        base = 1796870560
        user1 = pb((1, 14), (5, pb((1, ts(base)))), (19, pb(
            (2, "<session_instructions>\nrules\n</session_instructions>\n\nRun the tests"),
        )))
        model1 = pb((1, 15), (5, pb(
            (1, ts(base + 1)), (8, ts(base + 5)),
            (9, pb((1, 1537), (2, 5000), (3, 30), (5, 12000), (7, "resp-1"), (9, 20), (10, 10))),
        )), (20, pb((1, "Running tests."))))
        tool_ok = pb((1, 132), (5, pb(
            (1, ts(base + 5)), (8, ts(base + 6)),
            (4, pb((1, "call_1"), (2, "run_command"), (3, '{"CommandLine":"pytest"}'))),
        )), (140, pb((2, pb((1, "5 passed"))))))
        tool_err = pb((1, 132), (5, pb(
            (1, ts(base + 6)), (8, ts(base + 7)),
            (4, pb((1, "call_2"), (2, "read_file"), (3, '{"path":"/nope"}'))),
        )), (31, pb((2, "file not found"))))
        model2 = pb((1, 15), (5, pb(
            (1, ts(base + 7)), (8, ts(base + 9)),
            (9, pb((1, 1537), (2, 300), (3, 15), (5, 17000), (7, "resp-2"))),
        )), (20, pb((1, "5 tests passed; /nope is missing."))))
        user2 = pb((1, 14), (5, pb((1, ts(base + 60)))), (19, pb((2, "thanks"))))
        model3 = pb((1, 15), (5, pb(
            (1, ts(base + 61)), (8, ts(base + 62)),
            (9, pb((1, 1537), (2, 100), (3, 5), (7, "resp-3"))),
        )), (20, pb((1, "You're welcome."))))
        broken = b"\xff\xff\xff"
        gen = pb((1, pb((4, pb((7, "resp-1"))), (19, "gemini-pro-orchestrator-neon"))))

        with tempfile.TemporaryDirectory() as tmp:
            db_path = pathlib.Path(tmp) / "conv-agy-001.db"
            write_agy_db(db_path, "conv-agy-001", [
                (0, 14, 3, user1), (1, 15, 3, model1), (2, 132, 3, tool_ok),
                (3, 132, 7, tool_err), (4, 15, 3, model2), (5, 101, 3, broken),
                (6, 14, 3, user2), (7, 15, 3, model3),
            ], [gen], "file:///Users/dev/Project/reseller-simulator")

            events = self.mod.parse_agy_session(db_path, capture="sanitized")

        traces = [e["body"] for e in events if e["type"] == "trace-create"]
        gens = [e["body"] for e in events if e["type"] == "generation-create"]
        spans = [e["body"] for e in events if e["type"] == "span-create"]
        scores = [e["body"] for e in events if e["type"] == "score-create"]

        self.assertEqual(len(traces), 2)
        t1 = traces[0]
        self.assertEqual(t1["sessionId"], "conv-agy-001")
        self.assertIn("agent:agy", t1["tags"])
        self.assertIn("project:reseller-simulator", t1["tags"])
        self.assertEqual(t1["input"], "Run the tests")
        self.assertEqual(t1["output"], "5 tests passed; /nope is missing.")
        self.assertEqual(t1["timestamp"], "2026-12-10T02:42:40.000000Z")
        self.assertEqual(t1["metadata"]["input_tokens"], 5300)
        self.assertEqual(t1["metadata"]["output_tokens"], 45)
        self.assertEqual(t1["metadata"]["cache_read"], 29000)
        self.assertEqual(t1["metadata"]["tool_calls"], 2)
        self.assertEqual(t1["metadata"]["tool_errors"], 1)
        self.assertEqual(t1["metadata"]["model"], "google/gemini-pro-orchestrator-neon")
        self.assertEqual(traces[1]["input"], "thanks")

        self.assertEqual(len(gens), 3)
        self.assertEqual(gens[0]["model"], "google/gemini-pro-orchestrator-neon")
        self.assertEqual(gens[0]["usage"]["input"], 5000)
        self.assertEqual(gens[0]["usage"]["output"], 30)
        self.assertEqual(gens[0]["usageDetails"]["cache_read_input_tokens"], 12000)
        self.assertEqual(gens[0]["traceId"], t1["id"])
        self.assertEqual(gens[2]["traceId"], traces[1]["id"])

        by_name = {s["name"]: s for s in spans}
        self.assertEqual(by_name["tool:run_command"]["level"], "DEFAULT")
        self.assertEqual(by_name["tool:run_command"]["output"], "5 passed")
        self.assertEqual(by_name["tool:read_file"]["level"], "ERROR")
        self.assertEqual(by_name["tool:read_file"]["output"], "file not found")

        self.assertEqual(len(scores), 1)
        self.assertAlmostEqual(scores[0]["value"], 0.5)

    def test_agy_subagent_uses_task_message_and_pi_provider_sessions_are_skipped(self):
        base = 1796870560
        task = pb((1, 101), (5, pb((1, ts(base)))), (114, pb(
            (1, "[Message] timestamp=x sender=parent-1 content=Review the diff for bugs"),
            (2, pb((10, pb((1, "Review the diff for bugs"))))),
        )))
        reply = pb((1, 15), (5, pb(
            (1, ts(base + 1)), (8, ts(base + 2)),
            (9, pb((2, 10), (3, 2), (7, "r"))),
        )), (20, pb((1, "No bugs."))))
        bridged = pb((1, 14), (5, pb((1, ts(base)))), (19, pb(
            (2, "hi"),
            (12, pb((12, "file:///Users/dev/.pi/agent/antigravity/bridges/abc"))),
        )))
        with tempfile.TemporaryDirectory() as tmp:
            child = pathlib.Path(tmp) / "child-1.db"
            write_agy_db(child, "child-1", [(0, 101, 3, task), (1, 15, 3, reply)], [],
                         "file:///Users/dev/Project/agent-native", parent="parent-1", root="parent-1")
            parent_db = pathlib.Path(tmp) / "parent-1.db"
            parent_user = pb((1, 14), (5, pb((1, ts(base)))), (19, pb((2, "delegate a review"))))
            write_agy_db(parent_db, "parent-1", [(0, 14, 3, parent_user), (1, 15, 3, reply)], [],
                         "file:///Users/dev/Project/agent-native")
            pi_db = pathlib.Path(tmp) / "pi.db"
            write_agy_db(pi_db, "pi-1", [(0, 14, 3, bridged), (1, 15, 3, reply)], [],
                         "file:///Users/dev/Project")

            child_events = self.mod.parse_agy_session(child)
            parent_events = self.mod.parse_agy_session(parent_db)
            pi_events = self.mod.parse_agy_session(pi_db)

        traces = [e["body"] for e in child_events if e["type"] == "trace-create"]
        self.assertEqual(len(traces), 1)
        self.assertEqual(traces[0]["input"], "Review the diff for bugs")
        self.assertEqual(traces[0]["sessionId"], "parent-1")
        self.assertEqual(traces[0]["metadata"]["conversation_id"], "child-1")
        self.assertEqual(traces[0]["metadata"]["parent_session_id"], "parent-1")
        self.assertIn("agy:subagent", traces[0]["tags"])
        child_ids = {e["body"]["id"] for e in child_events}
        parent_ids = {e["body"]["id"] for e in parent_events}
        self.assertTrue(parent_ids)
        self.assertFalse(child_ids & parent_ids)
        self.assertEqual(pi_events, [])

    def test_agy_db_signature_tracks_wal_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = pathlib.Path(tmp) / "c.db"
            p.write_bytes(b"db")
            wal = pathlib.Path(tmp) / "c.db-wal"
            wal.write_bytes(b"")
            state = {}
            self.mod.mark_synced(p, state)
            os.utime(wal, (1, 1))
            self.assertFalse(self.mod.needs_sync(p, state), "empty WAL touch is not a change")
            wal.write_bytes(b"x" * 64)
            self.assertTrue(self.mod.needs_sync(p, state))
            self.mod.mark_synced(p, state)
            os.utime(wal, (2_000_000_000, 2_000_000_000))
            self.assertTrue(self.mod.needs_sync(p, state), "same-size WAL rewrite after checkpoint")
            wal.unlink()
            self.assertTrue(self.mod.needs_sync(p, state))

    def test_agy_malformed_steps_are_skipped(self):
        good_user = pb((1, 14), (5, pb((1, ts(1796870560)))), (19, pb((2, "hello"))))
        good_model = pb((1, 15), (5, pb((1, ts(1796870561)), (9, pb((2, 7), (3, 1))))), (20, pb((1, "hi"))))
        huge_len = b"\x0a" + b"\xff" * 10 + b"\x01"
        bad_ts = pb((1, 15), (5, pb((1, pb((1, 2**64 - 1))), (9, pb((2, 1))))))
        bytes_usage = pb((1, 15), (5, pb((1, ts(1796870562)), (9, pb((2, b"\x01\x02"), (3, 4))))))
        with tempfile.TemporaryDirectory() as tmp:
            db_path = pathlib.Path(tmp) / "weird#1.db"
            write_agy_db(db_path, "weird", [
                (0, 14, 3, good_user), (1, 15, 3, huge_len), (2, 15, 3, bad_ts),
                (3, 15, 3, bytes_usage), (4, 15, 3, good_model),
            ], [], "file:///Users/dev/Project/x")
            events = self.mod.parse_agy_session(db_path)
        gens = [e["body"] for e in events if e["type"] == "generation-create"]
        self.assertEqual(len([e for e in events if e["type"] == "trace-create"]), 1)
        self.assertEqual([g["usage"]["input"] for g in gens], [1, 0, 7])
        self.assertEqual(gens[1]["usage"]["output"], 4)

    def test_agy_unreadable_db_raises_instead_of_looking_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = pathlib.Path(tmp) / "locked.db"
            p.write_bytes(b"not a sqlite database at all, just junk bytes" * 4)
            with self.assertRaises(self.mod.AgySessionUnreadable):
                self.mod.parse_agy_session(p)

    def test_agy_reads_closed_wal_db_in_read_only_dir(self):
        user = pb((1, 14), (5, pb((1, ts(1796870560)))), (19, pb((2, "hello"))))
        model = pb((1, 15), (5, pb((1, ts(1796870561)), (9, pb((2, 3))))), (20, pb((1, "hi"))))
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp) / "ro"
            d.mkdir()
            p = d / "closed.db"
            write_agy_db(p, "closed", [(0, 14, 3, user), (1, 15, 3, model)], [], "file:///x/proj")
            db = sqlite3.connect(p)
            db.execute("PRAGMA journal_mode=WAL")
            db.close()
            self.assertFalse((d / "closed.db-wal").exists())
            os.chmod(d, 0o555)
            try:
                events = self.mod.parse_agy_session(p)
            finally:
                os.chmod(d, 0o755)
        self.assertEqual(len([e for e in events if e["type"] == "trace-create"]), 1)

    def test_redacts_google_api_keys(self):
        out = self.mod.format_payload("key AIzaSyA1234567890abcdefghijklmnopqrstuv end", "sanitized")
        self.assertNotIn("AIzaSy", out)

    def test_redacts_json_secret_fields_plain_and_escaped(self):
        plain = self.mod.format_payload({"password": "hunter2hunter2", "api_key": "abc123def456", "user": "bob"}, "sanitized")
        self.assertNotIn("hunter2", plain)
        self.assertNotIn("abc123def456", plain)
        self.assertIn("bob", plain)
        escaped = self.mod.format_payload(json.dumps({"cmd": json.dumps({"access_token": "tok_secretvalue99"})}), "sanitized")
        self.assertNotIn("tok_secretvalue99", escaped)

    def test_redacts_secret_that_crosses_the_clip_boundary(self):
        secret = "ghp_" + "A" * 36
        text = "x" * (self.mod.MAX_CHARS - 11) + " " + secret + " tail"
        out = self.mod.format_payload(text, "sanitized")
        self.assertNotIn("ghp_", out)
        self.assertNotIn("A" * 6, out)

    def test_save_state_merges_concurrent_updates(self):
        with tempfile.TemporaryDirectory() as tmp:
            sp = pathlib.Path(tmp) / "state.json"
            self.mod.save_state(sp, {"a": [1]})
            self.mod.save_state(sp, {"b": [2]})
            self.assertEqual(json.loads(sp.read_text()), {"a": [1], "b": [2]})
            self.assertEqual([p.name for p in pathlib.Path(tmp).iterdir() if p.suffix == ".tmp"], [])

    def test_state_skips_unchanged_files_and_chunks_batches(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = pathlib.Path(tmp) / "a.jsonl"
            p.write_text("{}\n", encoding="utf-8")
            state = {}
            self.assertTrue(self.mod.needs_sync(p, state))
            self.mod.mark_synced(p, state)
            self.assertFalse(self.mod.needs_sync(p, state))
            p.write_text("{}\n{}\n", encoding="utf-8")
            self.assertTrue(self.mod.needs_sync(p, state))

            chunks = list(self.mod.chunked(list(range(125)), 50))
            self.assertEqual([len(c) for c in chunks], [50, 50, 25])


if __name__ == "__main__":
    unittest.main()
