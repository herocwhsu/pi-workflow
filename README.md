# pi-workflow

A portable **Pi package** (no Pi fork required) that brings a lean, model-agnostic multi-agent workflow to any macOS or Linux host.

## What's Inside

- **Extensions (`extensions/`)**
  - `global-rules.ts` — Auto-loads `templates/AGENTS.md` via `systemPromptOptions.sections` when no `~/.pi/agent/AGENTS.md` (or `CLAUDE.md`) exists, so a bare `pi install git:...` works on any new host with zero symlinks and zero double-injection. Set `PI_WORKFLOW_DISABLE_RULES=1` to opt out.
  - `polish-input.ts` — Rewrites single-line prompts into natural English and renders `[polish] ...` durably in the transcript without entering LLM context. Supports `/polish [status|on|off|replace|display|model|test]`.
  - `work-context.ts` — Source-agnostic work item & phase tracker (`/work [status|<ref>|phase <p>|clear]`) supporting Slack, Jira, GitHub, Linear, git branches, or `PI_WORK_ID` / `PI_WORK_SOURCE` env vars. Auto-updates phase on `/intake`, `/plan`, `/tdd`, `/review`.
  - `subagent/` — Multi-model subagents (`single`, `parallel`, `chain`) with bundled roles, user/project overrides, comma-separated model fallback lists, and `/agents` inspection.
  - `goal-loop.ts` — Provider-agnostic autonomous loop (`/loop [--max N] [--verify "cmd"] <task>`) that works across `kiro-claude`, `kiro-codex`, `antigravity`, and any other Pi provider, auto-scoring `--verify` pass/fail into Langfuse.
  - `harness-gates.ts` — Mechanically runs `agent-harness.json` `verify` commands and shell syntax checks on `agent_before_settle` (`/gates [status|on|off|run]`), auto-scoring gate pass/fail into Langfuse.
  - `outside-agent.ts` — `outside_agent` tool + `/outside [status|delegate|review|investigate <prompt>]`. Runs outside agents (official `agy` CLI, claude, codex, kiro) via agent-skills-setup's `~/.agent-skills-setup/outside-agent.sh` (override with `OUTSIDE_AGENT_SH`). No OAuth reuse, so no Antigravity ToS risk. `--from` is set from the current Pi model so a different family is chosen; pass `model` to force agy. Disable with `PI_WORKFLOW_DISABLE_OUTSIDE=1`.
  - `langfuse-trace.ts` — Zero-dependency Langfuse exporter (traces tagged with `work_id`, `work_source`, `phase`, per-turn token/cache usage, tool spans, nested subagents, automatic gate scores, `/langfuse [status|ping|reload|score]`). Works identically with local Langfuse v2 (`http://localhost:3000`) and remote Langfuse v3 (`https://langfuse.firstdigital.top`).
- **Lean 4-Step Workflow Prompts (`prompts/`)**
  1. `/intake <ref, URL, or topic>` — `scout` subagent gathers context from any source (Slack, Jira, GitHub, Confluence, Apidog, or pasted spec) + repo scan into a compact brief.
  2. `/plan [focus]` — `planner` subagent (stronger model, read-only) produces Design + TDD Test Plan.
  3. `/tdd [task]` — Single focused `tdd-worker` subagent implements RED → GREEN → REFACTOR in an isolated context.
  4. `/review [base-ref]` — Runs `reviewer-claude` and `reviewer-codex` **in parallel** for two independent cross-model reviews.
- **Bundled Subagent Roles (`agents/`)**
  - `scout.md`, `planner.md`, `tdd-worker.md`, `reviewer-claude.md`, `reviewer-codex.md`
  - Override any role globally in `~/.pi/agent/agents/<name>.md` or per-repo in `.pi/agents/<name>.md`.

## Quick Start on Any Host (macOS / Linux)

```bash
# 1. Install Pi (if not installed)
curl -fsSL https://pi.dev/install.sh | sh

# 2. Local development install (or use git:github.com/<user>/pi-workflow after pushing)
bash scripts/setup-host.sh

# Optional: also symlink templates/AGENTS.md (lean Pi-native engineering rules) -> ~/.pi/agent/AGENTS.md
bash scripts/setup-host.sh --with-rules
```

Or without `kiro-gateway` models:
```bash
pi install git:github.com/<user>/pi-workflow
```

Update on any host anytime:
```bash
pi update --extensions
```

## Local Langfuse Container & Switching to Remote

Start a lightweight local Langfuse v2 stack (`langfuse-web` + `postgres:16-alpine` on `127.0.0.1:3000`) with auto-seeded project & API keys written to `~/.pi/agent/langfuse.env`:

```bash
bash scripts/langfuse-up.sh
# Stop later:
bash scripts/langfuse-up.sh --down
```

To switch to your remote Langfuse server (e.g. `https://langfuse.firstdigital.top`) once it is ready, edit `~/.pi/agent/langfuse.env` with the remote `LANGFUSE_HOST` and keys, then run `/langfuse reload` and `/langfuse ping` inside Pi — no restart or code changes needed.

To also export outside CLI sessions (Claude Code, Codex CLI, and `agy`) into Langfuse idempotently, run `python3 scripts/sync-cli-sessions.py` (or `--hook-bg claude|codex|agy` from a CLI Stop hook).

## Notes

- **Zero hardcoded secrets:** `scripts/setup-host.sh` writes `~/.pi/agent/models.json` using macOS Keychain (`!security ...`), Linux `secret-tool`, or `$KIRO_PROXY_KEY`.
- **Safe alongside `agent-skills-setup`:** Nothing in `~/Project/agent-skills-setup`, `~/.claude`, `~/.codex`, or `~/.gemini` is modified.
- **Subagents skip `polish-input`:** Child `pi` processes spawned by `subagent` automatically set `POLISH_DISABLE=1`.
