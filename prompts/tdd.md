---
description: Step 3 — Execute RED -> GREEN -> REFACTOR in an isolated tdd-worker subagent
argument-hint: "[task or subtask]"
---
Run Step 3 (Single-Agent TDD Implementation) for: ${@:-the approved plan above}.

Use the `subagent` tool with agent `tdd-worker` so implementation runs in a clean, isolated context window without intake/planning noise.
Pass `tdd-worker` the exact approved plan, target files, and required verification commands.

Instruct `tdd-worker` to:
1. Write/update a failing test first (RED) and verify it fails for the right reason.
2. Implement the minimal surgical fix (GREEN).
3. Run tests, typechecks, and linters, reporting exact commands and outputs.

When `tdd-worker` finishes, summarize the changed files and verification evidence, and suggest `/review` when ready.
