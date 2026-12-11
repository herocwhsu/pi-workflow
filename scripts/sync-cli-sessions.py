#!/usr/bin/env python3
"""Incremental, idempotent exporter: Claude Code, Codex CLI & agy sessions -> Langfuse.

Reads local session transcripts from:
  - Claude Code: ~/.claude/projects/*/*.jsonl (+ <session>/subagents/agent-*.jsonl)
  - Codex CLI:   ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl
  - agy:         ~/.gemini/antigravity-cli/conversations/<id>.db (SQLite + protobuf steps)

Exports deterministic (uuid5) traces, LLM generations, tool spans (with error
status), subagent spans, estimated costs, and `tool_success_rate` scores to
Langfuse's `/api/public/ingestion` REST API using Python stdlib only.

Usage:
  python3 scripts/sync-cli-sessions.py --since-hours 72
  python3 scripts/sync-cli-sessions.py --agent claude --file /path/to/session.jsonl
  python3 scripts/sync-cli-sessions.py --hook-bg claude   # non-blocking Stop hook
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import json
import os
import pathlib
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

NAMESPACE = uuid.UUID("c1a0de00-7a9f-4e4e-9b2a-111122223333")
MAX_CHARS = 8000
BATCH_SIZE = 50
HTTP_TIMEOUT_S = 10

SECRET_PATTERNS = (
    re.compile(r"\b(?:sk|pk)-lf-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\bsk-(?:ant|proj|live|test)?-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    re.compile(r"(Authorization\s*:\s*(?:Bearer|Basic)\s+)[^\s\"']+", re.IGNORECASE),
    re.compile(
        r"\b([A-Z0-9_]*(?:API_KEY|SECRET_KEY|ACCESS_TOKEN|PASSWORD|SECRET)\s*=\s*)[^\s\"'`]+",
        re.IGNORECASE,
    ),
    re.compile(
        r'(\\*"[\w-]*(?:api[_-]?key|secret|token|passw(?:or)?d|private[_-]?key|credential|authorization)[\w-]*\\*"\s*:\s*\\*")[^"\\]+',
        re.IGNORECASE,
    ),
)


def det_uuid(key: str) -> str:
    return str(uuid.uuid5(NAMESPACE, key))


def redact_text(text: str) -> str:
    out = text
    for pat in SECRET_PATTERNS:
        if pat.groups:
            out = pat.sub(r"\1<REDACTED>", out)
        else:
            out = pat.sub("<REDACTED>", out)
    return out


def clip_text(text: str, max_chars: int = MAX_CHARS) -> str:
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars]}\n...[truncated {len(text) - max_chars} chars]"


def format_payload(value: Any, capture: str) -> Any:
    if value is None:
        return None
    if capture == "metadata":
        if isinstance(value, str):
            return {"length": len(value)}
        try:
            return {"bytes": len(json.dumps(value, ensure_ascii=False))}
        except Exception:
            return {"type": type(value).__name__}

    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    if capture == "sanitized":
        text = redact_text(text)
    return clip_text(text)


def estimate_cost_usd(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read: int = 0,
    cache_write: int = 0,
) -> float:
    m = (model or "").lower()
    if "opus-5.5" in m or "opus-5-5" in m:
        rates = (4.0, 20.0, 0.2, 5.0)
    elif "opus" in m:
        rates = (5.0, 25.0, 0.5, 6.25)
    elif "sonnet-5.5" in m or "sonnet-5-5" in m:
        rates = (2.0, 10.0, 0.1, 2.5)
    elif "sonnet-5" in m:
        rates = (2.0, 10.0, 0.2, 2.5)
    elif "sonnet" in m:
        rates = (3.0, 15.0, 0.3, 3.75)
    elif "haiku" in m:
        rates = (0.8, 4.0, 0.08, 1.0)
    elif "gpt-5" in m or "gpt-6" in m:
        rates = (2.0, 10.0, 0.2, 0.0)
    else:
        return 0.0
    cost = (
        input_tokens * rates[0]
        + output_tokens * rates[1]
        + cache_read * rates[2]
        + cache_write * rates[3]
    ) / 1_000_000.0
    return round(cost, 8)


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _iso_from_dt(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _extract_text_from_blocks(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content) if content is not None else ""
    parts = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict):
            btype = block.get("type")
            if btype in ("text", "input_text", "output_text") and block.get("text"):
                parts.append(str(block["text"]))
    return "\n".join(parts).strip()


def _is_claude_human_prompt(row: dict) -> bool:
    if row.get("type") != "user" or row.get("isSidechain"):
        return False
    msg = row.get("message")
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return False
    content = msg.get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        has_non_tool_result = any(
            not (isinstance(b, dict) and b.get("type") == "tool_result")
            for b in content
        )
        return has_non_tool_result and bool(_extract_text_from_blocks(content))
    return False


def _extract_claude_tool_results(row: dict) -> list[dict]:
    if row.get("type") != "user":
        return []
    msg = row.get("message")
    if not isinstance(msg, dict):
        return []
    content = msg.get("content")
    if not isinstance(content, list):
        return []
    results = []
    for b in content:
        if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id"):
            results.append({
                "tool_use_id": b["tool_use_id"],
                "output": _extract_text_from_blocks(b.get("content")),
                "is_error": bool(b.get("is_error", False)),
                "timestamp": row.get("timestamp"),
            })
    return results


def _merge_claude_assistant_rows(rows: list[dict]) -> list[dict]:
    """Merge multi-block assistant JSONL rows sharing the same message.id."""
    order: list[str] = []
    merged: dict[str, dict] = {}
    for idx, row in enumerate(rows):
        if row.get("type") != "assistant":
            continue
        msg = row.get("message")
        if not isinstance(msg, dict):
            continue
        msg_id = str(msg.get("id") or row.get("uuid") or f"row-{idx}")
        ts = row.get("timestamp") or _iso_now()
        entry = merged.get(msg_id)
        if entry is None:
            entry = {
                "msg_id": msg_id,
                "model": msg.get("model") or row.get("requestedModel") or "",
                "start_ts": ts,
                "end_ts": ts,
                "texts": [],
                "tool_uses": {},
                "usage": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0},
                "stop_reason": msg.get("stop_reason"),
            }
            merged[msg_id] = entry
            order.append(msg_id)
        else:
            if ts < entry["start_ts"]:
                entry["start_ts"] = ts
            if ts > entry["end_ts"]:
                entry["end_ts"] = ts
            if msg.get("model"):
                entry["model"] = msg["model"]
            if msg.get("stop_reason"):
                entry["stop_reason"] = msg["stop_reason"]

        usage = msg.get("usage")
        if isinstance(usage, dict):
            entry["usage"]["input"] = max(entry["usage"]["input"], int(usage.get("input_tokens") or 0))
            entry["usage"]["output"] = max(entry["usage"]["output"], int(usage.get("output_tokens") or 0))
            entry["usage"]["cache_read"] = max(
                entry["usage"]["cache_read"], int(usage.get("cache_read_input_tokens") or 0)
            )
            entry["usage"]["cache_write"] = max(
                entry["usage"]["cache_write"], int(usage.get("cache_creation_input_tokens") or 0)
            )

        content = msg.get("content")
        if isinstance(content, str) and content.strip():
            entry["texts"].append(content)
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text" and block.get("text"):
                    entry["texts"].append(str(block["text"]))
                elif btype == "tool_use" and block.get("id"):
                    entry["tool_uses"][block["id"]] = {
                        "id": block["id"],
                        "name": block.get("name") or "unknown",
                        "input": block.get("input"),
                        "start_ts": ts,
                    }
    return [merged[k] for k in order]


def _read_jsonl_rows(path: pathlib.Path) -> list[dict]:
    rows = []
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line or not line.startswith("{"):
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def parse_claude_session(main_jsonl: pathlib.Path, capture: str = "sanitized") -> list[dict]:
    rows = _read_jsonl_rows(main_jsonl)
    if not rows:
        return []

    session_id = main_jsonl.stem
    cwd = ""
    git_branch = ""
    is_kiro = False

    for r in rows:
        if r.get("sessionId") and session_id == main_jsonl.stem:
            session_id = str(r["sessionId"])
        if r.get("cwd") and not cwd:
            cwd = str(r["cwd"])
        if r.get("gitBranch") and not git_branch:
            git_branch = str(r["gitBranch"])
        if r.get("type") == "api-request-route" and r.get("provider") == "customEndpoint":
            is_kiro = True

    agent_tag = "claude-kiro" if is_kiro else "claude"
    provider_prefix = "kiro-claude" if is_kiro else "anthropic"
    project = pathlib.Path(cwd).name if cwd else main_jsonl.parent.name

    # Partition rows into human prompt turns
    turns: list[dict] = []
    current_turn: Optional[dict] = None
    for r in rows:
        if r.get("isSidechain"):
            continue
        if _is_claude_human_prompt(r):
            current_turn = {
                "prompt_uuid": str(r.get("uuid") or len(turns)),
                "prompt_text": _extract_text_from_blocks((r.get("message") or {}).get("content")),
                "start_ts": r.get("timestamp") or _iso_now(),
                "end_ts": r.get("timestamp") or _iso_now(),
                "git_branch": str(r.get("gitBranch") or git_branch),
                "rows": [r],
            }
            turns.append(current_turn)
        elif current_turn is not None:
            current_turn["rows"].append(r)
            if r.get("timestamp") and r["timestamp"] > current_turn["end_ts"]:
                current_turn["end_ts"] = r["timestamp"]

    events: list[dict] = []
    trace_windows: list[tuple[str, str, str]] = []  # (trace_id, start_ts, end_ts)

    for turn in turns:
        trace_id = det_uuid(f"claude:trace:{session_id}:{turn['prompt_uuid']}")
        gens = _merge_claude_assistant_rows(turn["rows"])
        if not gens:
            continue

        tool_results: dict[str, dict] = {}
        for r in turn["rows"]:
            for tr in _extract_claude_tool_results(r):
                tool_results[tr["tool_use_id"]] = tr

        total_in = 0
        total_out = 0
        total_cache_r = 0
        total_cache_w = 0
        total_cost = 0.0
        tool_total = 0
        tool_ok = 0
        last_model = ""
        last_output = ""
        end_ts = turn["start_ts"]

        turn_events: list[dict] = []
        for idx, g in enumerate(gens, 1):
            u = g["usage"]
            model_raw = g["model"] or "unknown"
            model_name = f"{provider_prefix}/{model_raw}"
            last_model = model_name
            cost = estimate_cost_usd(model_raw, u["input"], u["output"], u["cache_read"], u["cache_write"])
            total_in += u["input"]
            total_out += u["output"]
            total_cache_r += u["cache_read"]
            total_cache_w += u["cache_write"]
            total_cost += cost

            out_text = "\n".join(g["texts"]).strip()
            tool_names = [tu["name"] for tu in g["tool_uses"].values()]
            if tool_names:
                suffix = f"[tool_calls: {', '.join(tool_names)}]"
                out_text = f"{out_text}\n{suffix}" if out_text else suffix
            if out_text:
                last_output = out_text
            if g["end_ts"] > end_ts:
                end_ts = g["end_ts"]

            gen_id = det_uuid(f"claude:gen:{session_id}:{g['msg_id']}")
            turn_events.append({
                "id": det_uuid(f"ev:claude:gen:{session_id}:{g['msg_id']}"),
                "type": "generation-create",
                "timestamp": g["end_ts"],
                "body": {
                    "id": gen_id,
                    "traceId": trace_id,
                    "name": f"{agent_tag}:turn-{idx}",
                    "model": model_name,
                    "startTime": g["start_ts"],
                    "endTime": g["end_ts"],
                    "output": format_payload(out_text, capture),
                    "usage": {
                        "input": u["input"],
                        "output": u["output"],
                        "total": u["input"] + u["output"] + u["cache_read"] + u["cache_write"],
                        "unit": "TOKENS",
                        **({"totalCost": cost} if cost > 0 else {}),
                    },
                    "usageDetails": {
                        "input": u["input"],
                        "output": u["output"],
                        "cache_read_input_tokens": u["cache_read"],
                        "cache_creation_input_tokens": u["cache_write"],
                    },
                    "metadata": {
                        "agent": agent_tag,
                        "stopReason": g["stop_reason"],
                        "cache_read": u["cache_read"],
                        "cache_creation": u["cache_write"],
                    },
                },
            })

            for tool_id, tu in g["tool_uses"].items():
                tr = tool_results.get(tool_id)
                is_err = bool(tr and tr["is_error"])
                tool_total += 1
                if not is_err:
                    tool_ok += 1
                t_end = (tr and tr.get("timestamp")) or g["end_ts"]
                if t_end > end_ts:
                    end_ts = t_end
                span_id = det_uuid(f"claude:tool:{session_id}:{tool_id}")
                turn_events.append({
                    "id": det_uuid(f"ev:claude:tool:{session_id}:{tool_id}"),
                    "type": "span-create",
                    "timestamp": t_end,
                    "body": {
                        "id": span_id,
                        "traceId": trace_id,
                        "name": f"tool:{tu['name']}",
                        "startTime": tu["start_ts"],
                        "endTime": t_end,
                        "level": "ERROR" if is_err else "DEFAULT",
                        "input": format_payload(tu.get("input"), capture),
                        "output": format_payload(tr.get("output") if tr else None, capture),
                        "metadata": {
                            "toolName": tu["name"],
                            "toolCallId": tool_id,
                            "isError": is_err,
                        },
                    },
                })

        tags = ["cli-sync", f"agent:{agent_tag}", f"project:{project}", f"provider:{provider_prefix}"]
        branch = turn["git_branch"]
        if branch:
            tags.append(f"work:{branch}")

        trace_windows.append((trace_id, turn["start_ts"], end_ts))
        events.append({
            "id": det_uuid(f"ev:claude:trace:{session_id}:{turn['prompt_uuid']}"),
            "type": "trace-create",
            "timestamp": turn["start_ts"],
            "body": {
                "id": trace_id,
                "timestamp": turn["start_ts"],
                "name": f"{agent_tag}:{project}",
                "sessionId": session_id,
                "tags": tags,
                "input": format_payload(turn["prompt_text"], capture),
                "output": format_payload(last_output, capture),
                "metadata": {
                    "source": "cli-sync",
                    "agent": agent_tag,
                    "skill_name": f"{agent_tag}:{project}",
                    "model": last_model,
                    "provider": provider_prefix,
                    "project": project,
                    "cwd": cwd,
                    "git_branch": branch,
                    "turns": len(gens),
                    "tool_calls": tool_total,
                    "tool_errors": tool_total - tool_ok,
                    "input_tokens": total_in,
                    "output_tokens": total_out,
                    "cache_read": total_cache_r,
                    "cache_creation": total_cache_w,
                    "cost_usd": round(total_cost, 8),
                },
            },
        })
        events.extend(turn_events)

        if tool_total > 0:
            rate = round(tool_ok / tool_total, 4)
            events.append({
                "id": det_uuid(f"ev:claude:score:tool:{session_id}:{turn['prompt_uuid']}"),
                "type": "score-create",
                "timestamp": end_ts,
                "body": {
                    "id": det_uuid(f"claude:score:tool:{session_id}:{turn['prompt_uuid']}"),
                    "traceId": trace_id,
                    "name": "tool_success_rate",
                    "value": rate,
                    "comment": f"{tool_ok}/{tool_total} tool calls succeeded",
                },
            })

    # Attach subagents from <session_id>/subagents/agent-*.jsonl
    sub_dir = main_jsonl.parent / session_id / "subagents"
    if sub_dir.is_dir():
        for sub_file in sorted(sub_dir.glob("agent-*.jsonl")):
            sub_rows = _read_jsonl_rows(sub_file)
            if not sub_rows:
                continue
            sub_gens = _merge_claude_assistant_rows(sub_rows)
            if not sub_gens:
                continue
            agent_id = str(sub_rows[0].get("agentId") or sub_file.stem)
            sub_start = sub_rows[0].get("timestamp") or sub_gens[0]["start_ts"]
            sub_end = sub_gens[-1]["end_ts"]
            sub_prompt = _extract_text_from_blocks((sub_rows[0].get("message") or {}).get("content"))

            # Link subagent span to the main trace active when the subagent started
            parent_trace_id = trace_windows[-1][0] if trace_windows else det_uuid(f"claude:subtrace:{session_id}:{agent_id}")
            for tid, t_start, t_end in trace_windows:
                if t_start <= sub_start <= t_end:
                    parent_trace_id = tid
                    break

            sub_span_id = det_uuid(f"claude:subagent:{session_id}:{agent_id}")
            sub_tool_results = {}
            for sr in sub_rows:
                for tr in _extract_claude_tool_results(sr):
                    sub_tool_results[tr["tool_use_id"]] = tr

            sub_last_out = ""
            sub_events: list[dict] = []
            for idx, g in enumerate(sub_gens, 1):
                u = g["usage"]
                model_raw = g["model"] or "unknown"
                cost = estimate_cost_usd(model_raw, u["input"], u["output"], u["cache_read"], u["cache_write"])
                out_text = "\n".join(g["texts"]).strip()
                if out_text:
                    sub_last_out = out_text
                gen_id = det_uuid(f"claude:subgen:{session_id}:{agent_id}:{g['msg_id']}")
                sub_events.append({
                    "id": det_uuid(f"ev:claude:subgen:{session_id}:{agent_id}:{g['msg_id']}"),
                    "type": "generation-create",
                    "timestamp": g["end_ts"],
                    "body": {
                        "id": gen_id,
                        "traceId": parent_trace_id,
                        "parentObservationId": sub_span_id,
                        "name": f"subagent:{agent_id}:turn-{idx}",
                        "model": f"{provider_prefix}/{model_raw}",
                        "startTime": g["start_ts"],
                        "endTime": g["end_ts"],
                        "output": format_payload(out_text, capture),
                        "usage": {
                            "input": u["input"],
                            "output": u["output"],
                            "total": u["input"] + u["output"] + u["cache_read"] + u["cache_write"],
                            "unit": "TOKENS",
                            **({"totalCost": cost} if cost > 0 else {}),
                        },
                    },
                })
                for tool_id, tu in g["tool_uses"].items():
                    tr = sub_tool_results.get(tool_id)
                    is_err = bool(tr and tr["is_error"])
                    t_end = (tr and tr.get("timestamp")) or g["end_ts"]
                    sub_events.append({
                        "id": det_uuid(f"ev:claude:subtool:{session_id}:{agent_id}:{tool_id}"),
                        "type": "span-create",
                        "timestamp": t_end,
                        "body": {
                            "id": det_uuid(f"claude:subtool:{session_id}:{agent_id}:{tool_id}"),
                            "traceId": parent_trace_id,
                            "parentObservationId": sub_span_id,
                            "name": f"tool:{tu['name']}",
                            "startTime": tu["start_ts"],
                            "endTime": t_end,
                            "level": "ERROR" if is_err else "DEFAULT",
                            "input": format_payload(tu.get("input"), capture),
                            "output": format_payload(tr.get("output") if tr else None, capture),
                        },
                    })

            events.append({
                "id": det_uuid(f"ev:claude:subagent:{session_id}:{agent_id}"),
                "type": "span-create",
                "timestamp": sub_end,
                "body": {
                    "id": sub_span_id,
                    "traceId": parent_trace_id,
                    "name": f"subagent:{agent_id}",
                    "startTime": sub_start,
                    "endTime": sub_end,
                    "input": format_payload(sub_prompt, capture),
                    "output": format_payload(sub_last_out, capture),
                    "metadata": {
                        "agent_id": agent_id,
                        "turns": len(sub_gens),
                    },
                },
            })
            events.extend(sub_events)

    return events


def _codex_output_is_error(output: Any) -> bool:
    if isinstance(output, dict):
        meta = output.get("metadata") or {}
        if isinstance(meta, dict) and meta.get("exit_code") not in (None, 0):
            return True
        if output.get("error"):
            return True
    text = str(output or "")
    if re.search(r"(?:Command|Process) exited with code [1-9]\d*", text):
        return True
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            meta = parsed.get("metadata") or {}
            if isinstance(meta, dict) and meta.get("exit_code") not in (None, 0):
                return True
    except Exception:
        pass
    return False


def parse_codex_session(jsonl_path: pathlib.Path, capture: str = "sanitized") -> list[dict]:
    rows = _read_jsonl_rows(jsonl_path)
    if not rows:
        return []

    session_id = jsonl_path.stem
    cwd = ""
    model_provider = "openai"
    current_model = ""

    turns: dict[str, dict] = {}
    turn_order: list[str] = []
    active_turn_id = "turn-0"

    def ensure_turn(tid: str, ts: str) -> dict:
        if tid not in turns:
            turns[tid] = {
                "turn_id": tid,
                "start_ts": ts,
                "end_ts": ts,
                "user_text": "",
                "assistant_text": "",
                "duration_ms": None,
                "ttft_ms": None,
                "tools": {},
                "tool_order": [],
                "tool_outputs": {},
                "usage_records": [],
                "model": current_model,
            }
            turn_order.append(tid)
        return turns[tid]

    for r in rows:
        ts = r.get("timestamp") or _iso_now()
        rtype = r.get("type")
        payload = r.get("payload") if isinstance(r.get("payload"), dict) else {}

        if rtype == "session_meta":
            session_id = str(payload.get("id") or payload.get("session_id") or session_id)
            cwd = str(payload.get("cwd") or cwd)
            model_provider = str(payload.get("model_provider") or model_provider)
        elif rtype == "turn_context":
            if payload.get("model"):
                current_model = str(payload["model"])
            if payload.get("turn_id"):
                active_turn_id = str(payload["turn_id"])
                t = ensure_turn(active_turn_id, ts)
                if current_model:
                    t["model"] = current_model
        elif rtype == "event_msg":
            et = payload.get("type")
            if et == "thread_settings_applied":
                ts_cfg = payload.get("thread_settings") or {}
                if ts_cfg.get("model"):
                    current_model = str(ts_cfg["model"])
                    if active_turn_id in turns and not turns[active_turn_id]["model"]:
                        turns[active_turn_id]["model"] = current_model
            elif et == "task_started":
                attr = payload.get("turn_attribution") or {}
                active_turn_id = str(attr.get("turn_id") or payload.get("turn_id") or f"turn-{len(turn_order) + 1}")
                ensure_turn(active_turn_id, ts)
            elif et == "task_complete":
                tid = str(payload.get("turn_id") or active_turn_id)
                t = ensure_turn(tid, ts)
                t["end_ts"] = ts
                if payload.get("last_agent_message"):
                    t["assistant_text"] = str(payload["last_agent_message"])
                if payload.get("duration_ms") is not None:
                    t["duration_ms"] = payload["duration_ms"]
                if payload.get("time_to_first_token_ms") is not None:
                    t["ttft_ms"] = payload["time_to_first_token_ms"]
            elif et == "item_completed":
                tid = str(payload.get("turn_id") or active_turn_id)
                t = ensure_turn(tid, ts)
                item = payload.get("item") or {}
                if item.get("type") == "UserMessage" and not t["user_text"]:
                    t["user_text"] = _extract_text_from_blocks(item.get("content"))
                elif item.get("type") == "AgentMessage" and not t["assistant_text"]:
                    t["assistant_text"] = _extract_text_from_blocks(item.get("content"))
        elif rtype == "response_item":
            pt = payload.get("type")
            t = ensure_turn(active_turn_id, ts)
            t["end_ts"] = max(t["end_ts"], ts)
            if pt == "message":
                role = payload.get("role")
                txt = _extract_text_from_blocks(payload.get("content"))
                if role == "user" and txt and not t["user_text"]:
                    t["user_text"] = txt
                elif role == "assistant" and txt:
                    t["assistant_text"] = txt
            elif pt in ("custom_tool_call", "function_call"):
                call_id = str(payload.get("call_id") or payload.get("id") or f"call-{len(t['tool_order'])}")
                t["tools"][call_id] = {
                    "call_id": call_id,
                    "name": str(payload.get("name") or pt),
                    "input": payload.get("input") if pt == "custom_tool_call" else payload.get("arguments"),
                    "start_ts": ts,
                }
                if call_id not in t["tool_order"]:
                    t["tool_order"].append(call_id)
            elif pt in ("custom_tool_call_output", "function_call_output"):
                call_id = str(payload.get("call_id") or "")
                if call_id:
                    t["tool_outputs"][call_id] = {
                        "output": payload.get("output"),
                        "end_ts": ts,
                    }
        elif rtype == "token_usage_record":
            tid = str(payload.get("turn_id") or active_turn_id)
            t = ensure_turn(tid, ts)
            if payload.get("model"):
                current_model = str(payload["model"])
                t["model"] = current_model
            u = payload.get("usage")
            if isinstance(u, dict):
                t["usage_records"].append({
                    "response_id": str(payload.get("response_id") or f"resp-{len(t['usage_records'])}"),
                    "model": str(payload.get("model") or t["model"] or current_model or "unknown"),
                    "timestamp": ts,
                    "input": int(u.get("input_tokens") or 0),
                    "output": int(u.get("output_tokens") or 0),
                    "cache_read": int(u.get("cached_input_tokens") or 0),
                    "cache_write": int(u.get("cache_write_input_tokens") or 0),
                    "total": int(u.get("total_tokens") or 0),
                })

    agent_tag = "codex-kiro" if model_provider == "kiro" else "codex"
    project = pathlib.Path(cwd).name if cwd else "workspace"
    events: list[dict] = []

    for tid in turn_order:
        t = turns[tid]
        if not (t["user_text"] or t["assistant_text"] or t["tools"] or t["usage_records"]):
            continue

        trace_id = det_uuid(f"codex:trace:{session_id}:{tid}")
        model_raw = t["model"] or current_model or "unknown"
        model_name = f"{model_provider}/{model_raw}"

        total_in = sum(u["input"] for u in t["usage_records"])
        total_out = sum(u["output"] for u in t["usage_records"])
        total_cr = sum(u["cache_read"] for u in t["usage_records"])
        total_cw = sum(u["cache_write"] for u in t["usage_records"])
        total_cost = sum(
            estimate_cost_usd(u["model"], u["input"], u["output"], u["cache_read"], u["cache_write"])
            for u in t["usage_records"]
        )

        tool_total = len(t["tool_order"])
        tool_ok = 0
        sub_events: list[dict] = []

        for idx, u in enumerate(t["usage_records"], 1):
            cost = estimate_cost_usd(u["model"], u["input"], u["output"], u["cache_read"], u["cache_write"])
            end_dt = _parse_iso(u["timestamp"])
            gen_start = t["start_ts"]
            comp_start = None
            if end_dt and t["duration_ms"] and len(t["usage_records"]) == 1:
                st_dt = end_dt - timedelta(milliseconds=float(t["duration_ms"]))
                gen_start = _iso_from_dt(st_dt)
                if t["ttft_ms"] is not None:
                    comp_start = _iso_from_dt(st_dt + timedelta(milliseconds=float(t["ttft_ms"])))
            gen_body: dict[str, Any] = {
                "id": det_uuid(f"codex:gen:{session_id}:{u['response_id']}"),
                "traceId": trace_id,
                "name": f"{agent_tag}:turn-{idx}",
                "model": f"{model_provider}/{u['model']}",
                "startTime": gen_start,
                "endTime": u["timestamp"],
                "output": format_payload(t["assistant_text"], capture) if idx == len(t["usage_records"]) else None,
                "usage": {
                    "input": u["input"],
                    "output": u["output"],
                    "total": u["total"] or (u["input"] + u["output"]),
                    "unit": "TOKENS",
                    **({"totalCost": cost} if cost > 0 else {}),
                },
                "usageDetails": {
                    "input": u["input"],
                    "output": u["output"],
                    "cache_read_input_tokens": u["cache_read"],
                    "cache_creation_input_tokens": u["cache_write"],
                },
            }
            if comp_start:
                gen_body["completionStartTime"] = comp_start
            sub_events.append({
                "id": det_uuid(f"ev:codex:gen:{session_id}:{u['response_id']}"),
                "type": "generation-create",
                "timestamp": u["timestamp"],
                "body": gen_body,
            })

        for call_id in t["tool_order"]:
            tc = t["tools"][call_id]
            out_info = t["tool_outputs"].get(call_id)
            out_val = out_info["output"] if out_info else None
            is_err = _codex_output_is_error(out_val)
            if not is_err:
                tool_ok += 1
            t_end = (out_info and out_info["end_ts"]) or t["end_ts"]
            sub_events.append({
                "id": det_uuid(f"ev:codex:tool:{session_id}:{call_id}"),
                "type": "span-create",
                "timestamp": t_end,
                "body": {
                    "id": det_uuid(f"codex:tool:{session_id}:{call_id}"),
                    "traceId": trace_id,
                    "name": f"tool:{tc['name']}",
                    "startTime": tc["start_ts"],
                    "endTime": t_end,
                    "level": "ERROR" if is_err else "DEFAULT",
                    "input": format_payload(tc.get("input"), capture),
                    "output": format_payload(out_val, capture),
                    "metadata": {"toolName": tc["name"], "callId": call_id, "isError": is_err},
                },
            })

        tags = ["cli-sync", f"agent:{agent_tag}", f"project:{project}", f"provider:{model_provider}"]
        events.append({
            "id": det_uuid(f"ev:codex:trace:{session_id}:{tid}"),
            "type": "trace-create",
            "timestamp": t["start_ts"],
            "body": {
                "id": trace_id,
                "timestamp": t["start_ts"],
                "name": f"{agent_tag}:{project}",
                "sessionId": session_id,
                "tags": tags,
                "input": format_payload(t["user_text"], capture),
                "output": format_payload(t["assistant_text"], capture),
                "metadata": {
                    "source": "cli-sync",
                    "agent": agent_tag,
                    "skill_name": f"{agent_tag}:{project}",
                    "model": model_name,
                    "provider": model_provider,
                    "project": project,
                    "cwd": cwd,
                    "turns": max(1, len(t["usage_records"])),
                    "tool_calls": tool_total,
                    "tool_errors": tool_total - tool_ok,
                    "input_tokens": total_in,
                    "output_tokens": total_out,
                    "cache_read": total_cr,
                    "cache_creation": total_cw,
                    "cost_usd": round(total_cost, 8),
                    **({"duration_ms": t["duration_ms"]} if t["duration_ms"] is not None else {}),
                    **({"ttft_ms": t["ttft_ms"]} if t["ttft_ms"] is not None else {}),
                },
            },
        })
        events.extend(sub_events)

        if tool_total > 0:
            rate = round(tool_ok / tool_total, 4)
            events.append({
                "id": det_uuid(f"ev:codex:score:tool:{session_id}:{tid}"),
                "type": "score-create",
                "timestamp": t["end_ts"],
                "body": {
                    "id": det_uuid(f"codex:score:tool:{session_id}:{tid}"),
                    "traceId": trace_id,
                    "name": "tool_success_rate",
                    "value": rate,
                    "comment": f"{tool_ok}/{tool_total} tool calls succeeded",
                },
            })

    return events


# agy stores steps as protobuf blobs with no published schema. Field numbers below
# were mapped from agy 1.5.x conversation files; anything that fails to decode is skipped.
AGY_STEP_USER = 14
AGY_STEP_MODEL = 15
AGY_STEP_MESSAGE = 101
AGY_STEP_TOOL = 132
AGY_STATUS_ERROR = 7
AGY_PI_BRIDGE_MARKER = b"/.pi/agent/antigravity/bridges/"
AGY_SESSION_INSTRUCTIONS = re.compile(r"^\s*<session_instructions>.*?</session_instructions>\s*", re.DOTALL)


class AgySessionUnreadable(Exception):
    """The agy conversation DB could not be read now (locked, mid-checkpoint); retry later."""


def _pb_varint(buf: bytes, i: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        if i >= len(buf) or shift >= 64:
            raise ValueError("bad varint")
        b = buf[i]
        i += 1
        result |= (b & 0x7F) << shift
        shift += 7
        if b < 0x80:
            return result, i


def _pb_fields(buf: bytes) -> list[tuple[int, Any]]:
    out: list[tuple[int, Any]] = []
    i = 0
    while i < len(buf):
        key, i = _pb_varint(buf, i)
        num, wire = key >> 3, key & 7
        if wire == 0:
            val, i = _pb_varint(buf, i)
        elif wire == 1:
            val, i = buf[i : i + 8], i + 8
        elif wire == 2:
            n, i = _pb_varint(buf, i)
            if i + n > len(buf):
                raise ValueError("length past end")
            val, i = buf[i : i + n], i + n
        elif wire == 5:
            val, i = buf[i : i + 4], i + 4
        else:
            raise ValueError(f"unsupported wire type {wire}")
        if num == 0 or i > len(buf):
            raise ValueError("malformed message")
        out.append((num, val))
    return out


def _pb_get(buf: Any, *path: int) -> Any:
    cur = buf
    for num in path:
        if not isinstance(cur, (bytes, bytearray)):
            return None
        try:
            cur = next((v for f, v in _pb_fields(cur) if f == num), None)
        except ValueError:
            return None
        if cur is None:
            return None
    return cur


def _pb_str(buf: Any, *path: int) -> str:
    val = _pb_get(buf, *path)
    return val.decode("utf-8", errors="replace") if isinstance(val, (bytes, bytearray)) else ""


def _pb_int(buf: Any, *path: int) -> int:
    val = _pb_get(buf, *path)
    return val if isinstance(val, int) else 0


def _pb_ts(buf: Any, *path: int) -> Optional[str]:
    msg = _pb_get(buf, *path)
    sec = _pb_get(msg, 1)
    if not isinstance(sec, int):
        return None
    nanos = _pb_get(msg, 2)
    try:
        dt = datetime.fromtimestamp(sec, tz=timezone.utc)
        if isinstance(nanos, int) and 0 < nanos < 1_000_000_000:
            dt += timedelta(microseconds=nanos // 1000)
    except (OverflowError, OSError, ValueError):
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _agy_read(db_path: pathlib.Path, immutable: bool) -> tuple[Any, list, list]:
    uri = f"{db_path.resolve().as_uri()}?mode=ro" + ("&immutable=1" if immutable else "")
    db = sqlite3.connect(uri, uri=True)
    try:
        meta_row = db.execute("SELECT data FROM trajectory_metadata_blob LIMIT 1").fetchone()
        steps = db.execute("SELECT idx, step_type, status, step_payload FROM steps ORDER BY idx").fetchall()
        gen_rows = db.execute("SELECT data FROM gen_metadata").fetchall()
    finally:
        db.close()
    return meta_row, steps, gen_rows


def parse_agy_session(db_path: pathlib.Path, capture: str = "sanitized") -> list[dict]:
    try:
        meta_row, steps, gen_rows = _agy_read(db_path, immutable=False)
    except sqlite3.Error as exc:
        # A closed WAL-mode DB has no -shm, and read-only mode cannot create one.
        # With no -wal there is nothing uncheckpointed, so an immutable read is exact.
        if db_path.with_name(db_path.name + "-wal").exists():
            raise AgySessionUnreadable(str(exc)) from exc
        try:
            meta_row, steps, gen_rows = _agy_read(db_path, immutable=True)
        except sqlite3.Error as exc2:
            raise AgySessionUnreadable(str(exc2)) from exc2

    meta = meta_row[0] if meta_row else b""
    conv_id = db_path.stem
    session_id = _pb_str(meta, 6) or conv_id
    parent_id = _pb_str(meta, 5)
    workspace = _pb_str(meta, 7)
    cwd = workspace[len("file://"):] if workspace.startswith("file://") else workspace
    project = pathlib.Path(cwd).name if cwd else "workspace"

    models: dict[str, str] = {}
    for (data,) in gen_rows:
        resp_id = _pb_str(data, 1, 4, 7)
        model = _pb_str(data, 1, 19)
        if resp_id and model:
            models[resp_id] = model

    turns: list[dict] = []

    def new_turn(key: str, text: str, ts: str) -> dict:
        turn = {"key": key, "input": text, "start_ts": ts, "end_ts": ts, "gens": [], "tools": []}
        turns.append(turn)
        return turn

    current: Optional[dict] = None
    for idx, step_type, status, payload in steps:
        if not isinstance(payload, (bytes, bytearray)):
            continue
        try:
            _pb_fields(payload)
        except ValueError:
            continue
        start_ts = _pb_ts(payload, 5, 1) or (current["end_ts"] if current else None) or _iso_now()
        end_ts = _pb_ts(payload, 5, 8) or start_ts

        if step_type == AGY_STEP_USER:
            if AGY_PI_BRIDGE_MARKER in payload:
                return []
            text = AGY_SESSION_INSTRUCTIONS.sub("", _pb_str(payload, 19, 2))
            current = new_turn(str(idx), text, start_ts)
            continue
        if step_type == AGY_STEP_MESSAGE:
            if current is None and parent_id:
                text = _pb_str(payload, 114, 2, 10, 1) or _pb_str(payload, 114, 1)
                current = new_turn(str(idx), text, start_ts)
            continue
        if step_type not in (AGY_STEP_MODEL, AGY_STEP_TOOL):
            continue
        if current is None:
            current = new_turn(str(idx), "", start_ts)
        current["end_ts"] = max(current["end_ts"], end_ts)

        if step_type == AGY_STEP_MODEL:
            usage = _pb_get(payload, 5, 9)
            resp_id = _pb_str(usage, 7) or f"step-{idx}"
            current["gens"].append({
                "idx": idx,
                "model": models.get(resp_id, "unknown"),
                "start_ts": start_ts,
                "end_ts": end_ts,
                "text": _pb_str(payload, 20, 1),
                "input": _pb_int(usage, 2),
                "output": _pb_int(usage, 3),
                "cache_read": _pb_int(usage, 5),
            })
        else:
            is_err = status == AGY_STATUS_ERROR
            output = (_pb_str(payload, 31, 2) or _pb_str(payload, 31, 3)) if is_err else _pb_str(payload, 140, 2, 1)
            args_raw = _pb_str(payload, 5, 4, 3)
            try:
                args: Any = json.loads(args_raw) if args_raw else None
            except json.JSONDecodeError:
                args = args_raw
            current["tools"].append({
                "idx": idx,
                "call_id": _pb_str(payload, 5, 4, 1) or f"step-{idx}",
                "name": _pb_str(payload, 5, 4, 2) or "unknown",
                "input": args,
                "output": output,
                "is_error": is_err,
                "start_ts": start_ts,
                "end_ts": end_ts,
            })

    agent_tag = "agy"
    provider = "google"
    events: list[dict] = []
    for turn in turns:
        if not (turn["gens"] or turn["tools"]):
            continue
        key = f"{conv_id}:{turn['key']}"
        trace_id = det_uuid(f"agy:trace:{key}")
        last_model = next((g["model"] for g in reversed(turn["gens"]) if g["model"] != "unknown"), "unknown")
        last_output = next((g["text"] for g in reversed(turn["gens"]) if g["text"]), "")
        tool_total = len(turn["tools"])
        tool_errors = sum(1 for t in turn["tools"] if t["is_error"])

        tags = ["cli-sync", f"agent:{agent_tag}", f"project:{project}", f"provider:{provider}"]
        if parent_id:
            tags.append("agy:subagent")
        events.append({
            "id": det_uuid(f"ev:agy:trace:{key}"),
            "type": "trace-create",
            "timestamp": turn["start_ts"],
            "body": {
                "id": trace_id,
                "timestamp": turn["start_ts"],
                "name": f"{agent_tag}:{project}",
                "sessionId": session_id,
                "tags": tags,
                "input": format_payload(turn["input"], capture),
                "output": format_payload(last_output, capture),
                "metadata": {
                    "source": "cli-sync",
                    "agent": agent_tag,
                    "skill_name": f"{agent_tag}:{project}",
                    "model": f"{provider}/{last_model}",
                    "provider": provider,
                    "project": project,
                    "cwd": cwd,
                    "turns": len(turn["gens"]),
                    "tool_calls": tool_total,
                    "tool_errors": tool_errors,
                    "input_tokens": sum(g["input"] for g in turn["gens"]),
                    "output_tokens": sum(g["output"] for g in turn["gens"]),
                    "cache_read": sum(g["cache_read"] for g in turn["gens"]),
                    "cache_creation": 0,
                    "conversation_id": conv_id,
                    **({"parent_session_id": parent_id} if parent_id else {}),
                },
            },
        })

        for n, g in enumerate(turn["gens"], 1):
            events.append({
                "id": det_uuid(f"ev:agy:gen:{conv_id}:{g['idx']}"),
                "type": "generation-create",
                "timestamp": g["end_ts"],
                "body": {
                    "id": det_uuid(f"agy:gen:{conv_id}:{g['idx']}"),
                    "traceId": trace_id,
                    "name": f"{agent_tag}:turn-{n}",
                    "model": f"{provider}/{g['model']}",
                    "startTime": g["start_ts"],
                    "endTime": g["end_ts"],
                    "output": format_payload(g["text"], capture) if g["text"] else None,
                    "usage": {
                        "input": g["input"],
                        "output": g["output"],
                        "total": g["input"] + g["output"],
                        "unit": "TOKENS",
                    },
                    "usageDetails": {
                        "input": g["input"],
                        "output": g["output"],
                        "cache_read_input_tokens": g["cache_read"],
                    },
                },
            })

        for t in turn["tools"]:
            events.append({
                "id": det_uuid(f"ev:agy:tool:{conv_id}:{t['idx']}"),
                "type": "span-create",
                "timestamp": t["end_ts"],
                "body": {
                    "id": det_uuid(f"agy:tool:{conv_id}:{t['idx']}"),
                    "traceId": trace_id,
                    "name": f"tool:{t['name']}",
                    "startTime": t["start_ts"],
                    "endTime": t["end_ts"],
                    "level": "ERROR" if t["is_error"] else "DEFAULT",
                    "input": format_payload(t["input"], capture),
                    "output": format_payload(t["output"], capture),
                    "metadata": {"toolName": t["name"], "callId": t["call_id"], "isError": t["is_error"]},
                },
            })

        if tool_total > 0:
            ok = tool_total - tool_errors
            events.append({
                "id": det_uuid(f"ev:agy:score:tool:{key}"),
                "type": "score-create",
                "timestamp": turn["end_ts"],
                "body": {
                    "id": det_uuid(f"agy:score:tool:{key}"),
                    "traceId": trace_id,
                    "name": "tool_success_rate",
                    "value": round(ok / tool_total, 4),
                    "comment": f"{ok}/{tool_total} tool calls succeeded",
                },
            })

    return events


def load_langfuse_config() -> dict[str, str]:
    env_file = pathlib.Path(os.getenv("PI_CODING_AGENT_DIR", str(pathlib.Path.home() / ".pi" / "agent"))) / "langfuse.env"
    file_vars: dict[str, str] = {}
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            file_vars[k.strip()] = v.strip().strip("\"'")

    host = (
        os.getenv("LANGFUSE_HOST")
        or os.getenv("LANGFUSE_BASE_URL")
        or file_vars.get("LANGFUSE_HOST")
        or file_vars.get("LANGFUSE_BASE_URL")
        or "http://localhost:3000"
    ).strip().rstrip("/")
    pk = (os.getenv("LANGFUSE_PUBLIC_KEY") or file_vars.get("LANGFUSE_PUBLIC_KEY") or "").strip()
    sk = (os.getenv("LANGFUSE_SECRET_KEY") or file_vars.get("LANGFUSE_SECRET_KEY") or "").strip()
    capture = (os.getenv("LANGFUSE_CAPTURE") or file_vars.get("LANGFUSE_CAPTURE") or "sanitized").strip().lower()
    if capture not in ("metadata", "sanitized", "full"):
        capture = "sanitized"
    return {"host": host, "public_key": pk, "secret_key": sk, "capture": capture}


def chunked(items: list[Any], size: int) -> Iterable[list[Any]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _file_signature(path: pathlib.Path) -> list[int]:
    st = path.stat()
    sig = [st.st_mtime_ns, st.st_size]
    wal = path.with_name(path.name + "-wal")
    try:
        wst = wal.stat()
    except FileNotFoundError:
        wst = None
    if wst is not None and wst.st_size > 0:
        # SQLite rewrites a WAL in place after a checkpoint, so size alone can stay flat.
        # An empty WAL's mtime is ignored: agy touches it on every open.
        sig.extend([wst.st_mtime_ns, wst.st_size])
    sub_dir = path.parent / path.stem / "subagents"
    if sub_dir.is_dir():
        sub_files = sorted(sub_dir.glob("agent-*.jsonl"))
        sig.append(len(sub_files))
        sig.append(max((f.stat().st_mtime_ns for f in sub_files), default=0))
    return sig


def needs_sync(path: pathlib.Path, state: dict[str, Any]) -> bool:
    if not path.is_file():
        return False
    return state.get(str(path)) != _file_signature(path)


def mark_synced(path: pathlib.Path, state: dict[str, Any]) -> None:
    if path.is_file():
        state[str(path)] = _file_signature(path)


def save_state(state_path: pathlib.Path, updates: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with open(state_path.with_name(state_path.name + ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current: dict[str, Any] = {}
        if state_path.is_file():
            try:
                current = json.loads(state_path.read_text(encoding="utf-8"))
            except Exception:
                current = {}
        current.update(updates)
        tmp = state_path.with_name(state_path.name + ".tmp")
        tmp.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, state_path)


def post_events(events: list[dict], cfg: dict[str, str]) -> tuple[int, int]:
    if not events:
        return 0, 0
    auth = base64.b64encode(f"{cfg['public_key']}:{cfg['secret_key']}".encode("utf-8")).decode("ascii")
    sent = 0
    failed = 0
    for batch in chunked(events, BATCH_SIZE):
        body = json.dumps({"batch": batch}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{cfg['host']}/api/public/ingestion",
            data=body,
            headers={"Content-Type": "application/json", "Authorization": f"Basic {auth}"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
                if resp.status < 300:
                    sent += len(batch)
                else:
                    failed += len(batch)
        except Exception:
            failed += len(batch)
    return sent, failed


def discover_files(agent: str, since_hours: float) -> list[tuple[str, pathlib.Path]]:
    cutoff = time.time() - (since_hours * 3600.0) if since_hours > 0 else 0.0
    found: list[tuple[str, pathlib.Path]] = []
    if agent in ("all", "claude"):
        claude_root = pathlib.Path.home() / ".claude" / "projects"
        if claude_root.is_dir():
            for p in claude_root.glob("*/*.jsonl"):
                if p.stat().st_mtime >= cutoff:
                    found.append(("claude", p))
    if agent in ("all", "codex"):
        codex_root = pathlib.Path.home() / ".codex" / "sessions"
        if codex_root.is_dir():
            for p in codex_root.rglob("rollout-*.jsonl"):
                if p.stat().st_mtime >= cutoff:
                    found.append(("codex", p))
    if agent in ("all", "agy"):
        agy_root = pathlib.Path.home() / ".gemini" / "antigravity-cli" / "conversations"
        if agy_root.is_dir():
            for p in agy_root.glob("*.db"):
                try:
                    wst = p.with_name(p.name + "-wal").stat()
                    wal_mtime = wst.st_mtime if wst.st_size > 0 else 0.0
                except FileNotFoundError:
                    wal_mtime = 0.0
                mtime = max(p.stat().st_mtime, wal_mtime)
                if mtime >= cutoff:
                    found.append(("agy", p))
    found.sort(key=lambda item: item[1].stat().st_mtime)
    return found


def run_hook_background(agent: str) -> int:
    raw = ""
    try:
        if not sys.stdin.isatty():
            raw = sys.stdin.read()
    except Exception:
        raw = ""
    transcript = ""
    if raw.strip():
        try:
            data = json.loads(raw)
            transcript = str(data.get("transcript_path") or "")
        except Exception:
            pass

    cmd = [sys.executable, str(pathlib.Path(__file__).resolve()), "--agent", agent, "--quiet"]
    if transcript and pathlib.Path(transcript).is_file() and (agent != "agy" or transcript.endswith(".db")):
        cmd.extend(["--file", transcript])
    else:
        cmd.extend(["--since-hours", "0.5"])

    try:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception:
        pass
    if agent == "agy":
        print("{}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync Claude Code, Codex CLI & agy sessions into Langfuse")
    parser.add_argument("--agent", choices=("all", "claude", "codex", "agy"), default="all")
    parser.add_argument("--file", help="Sync a single session file (.jsonl, or agy .db)")
    parser.add_argument("--since-hours", type=float, default=24.0, help="Look back N hours (0 = all)")
    parser.add_argument("--force", action="store_true", help="Ignore incremental sync state")
    parser.add_argument("--dry-run", action="store_true", help="Parse and count events without sending")
    parser.add_argument("--capture", choices=("metadata", "sanitized", "full"))
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument("--hook-bg", choices=("claude", "codex", "agy"), help="Spawn detached background sync from CLI Stop/SessionEnd hook")
    args = parser.parse_args()

    if args.hook_bg:
        return run_hook_background(args.hook_bg)

    if os.getenv("LANGFUSE_DISABLE") == "1":
        return 0

    cfg = load_langfuse_config()
    if args.capture:
        cfg["capture"] = args.capture

    if not args.dry_run and not (cfg["public_key"].startswith("pk-lf-") and cfg["secret_key"].startswith("sk-lf-")):
        if not args.quiet:
            print("Langfuse credentials not configured (~/.pi/agent/langfuse.env).", file=sys.stderr)
        return 0

    state_path = pathlib.Path(os.getenv("PI_CODING_AGENT_DIR", str(pathlib.Path.home() / ".pi" / "agent"))) / "cli-sync-state.json"
    state: dict[str, Any] = {}
    if state_path.is_file():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            state = {}

    if args.file:
        target = pathlib.Path(args.file).expanduser()
        if args.agent != "all":
            agent = args.agent
        elif target.suffix == ".db":
            agent = "agy"
        else:
            agent = "codex" if ".codex" in str(target) else "claude"
        items = [(agent, target)] if target.is_file() else []
    else:
        items = discover_files(args.agent, args.since_hours)

    total_files = 0
    total_events = 0
    total_sent = 0
    total_failed = 0
    synced: dict[str, Any] = {}

    for agent, path in items:
        if not args.force and not needs_sync(path, state):
            continue
        parsers = {"claude": parse_claude_session, "codex": parse_codex_session, "agy": parse_agy_session}
        try:
            events = parsers[agent](path, capture=cfg["capture"])
        except AgySessionUnreadable as exc:
            total_failed += 1
            if not args.quiet:
                print(f"skip {path.name}: {exc} (will retry)", file=sys.stderr)
            continue
        total_files += 1
        total_events += len(events)
        if args.dry_run:
            if not args.quiet:
                traces_n = sum(1 for e in events if e["type"] == "trace-create")
                print(f"[dry-run] {agent}: {path.name} -> {traces_n} traces, {len(events)} events")
            continue
        sent, failed = post_events(events, cfg)
        total_sent += sent
        total_failed += failed
        if failed == 0:
            mark_synced(path, state)
            if str(path) in state:
                synced[str(path)] = state[str(path)]

    if synced:
        try:
            save_state(state_path, synced)
        except Exception:
            pass

    if not args.quiet:
        print(
            f"Synced {total_files} file(s): {total_events} events "
            f"(sent={total_sent}, failed={total_failed}, host={cfg['host']})"
        )
    return 0 if total_failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
