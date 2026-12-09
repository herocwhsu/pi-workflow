---
name: polish-input
description: Manage automatic English prompt polishing in Pi via the /polish extension command. Use when the user asks to enable, disable, test, change display style, toggle replace mode, or change the model used for English sentence polishing.
---

# polish-input (Pi Native Extension)

`pi-workflow` includes `extensions/polish-input.ts`, which intercepts single-line non-slash user prompts and rewrites them into natural English as a learning side-channel (without spending main-conversation context tokens).

## Commands

- `/polish status` — show enabled state, replace mode, display style, and resolved model.
- `/polish on` / `/polish off` — enable or disable polishing for the session.
- `/polish replace on|off` — when `on`, also sends the polished English sentence to the model (`POLISH_REPLACE=1`). Default is `off` (display-only).
- `/polish display line|diff` — show plain rewritten sentence (`line`) or word-level `-old +new` diff (`diff`).
- `/polish model <provider/id | auto>` — pin a specific model (e.g. `kiro-claude/claude-haiku-4.5`) or revert to `auto`.
- `/polish test <sentence>` — preview a rewrite without triggering an agent turn.

## Environment Variables

- `POLISH_DISABLE=1` — disable at startup.
- `POLISH_REPLACE=1` — enable replace mode at startup.
- `POLISH_DISPLAY=line|diff` — default display style.
- `POLISH_MODEL=provider/id` — pin a default polish model.
- `POLISH_TIMEOUT_MS=4000` — max latency before failing open (prompts are never blocked).
