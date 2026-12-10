#!/usr/bin/env python3
"""Unit tests for sync-cli-sessions.py (Claude Code + Codex CLI -> Langfuse)."""

import importlib.util
import json
import pathlib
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
