---
description: Step 2 — Produce a Design & TDD Test Plan using the stronger planner subagent (read-only)
argument-hint: "[focus or requirement]"
---
Run Step 2 (Plan) for: ${@:-the current story/context}.

Use the `subagent` tool with agent `planner` (read-only stronger reasoning model) and pass it the concise requirements + scout findings from this session.
Require:
- Explicit assumptions and any blocking clarifying questions first.
- Smallest clean design matching existing codebase conventions.
- Concrete RED -> GREEN -> REFACTOR TDD steps with exact files and verification commands.

After `planner` returns:
- Present the plan clearly and STOP for my approval before modifying code.
- Remind me that I can `/fork` here if implementing multiple subtasks independently.
