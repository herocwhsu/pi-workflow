---
description: Step 1 — Gather context from any source (Slack, Jira, GitHub, Confluence, Apidog, or pasted spec) and scan the repo via scout
argument-hint: "<ref, URL, or topic>"
---
Run Step 1 (Intake) for: ${@:-the current task}.

Use the `subagent` tool with agent `scout` to:
1. Pull relevant external context from whatever source applies (Slack thread/message, Jira ticket, GitHub issue/PR, Confluence, Apidog, or pasted requirements) via available MCP tools or scripts — without dumping raw JSON/HTML blobs into the main context.
2. Scan the target repository for relevant entrypoints, types, tests, and existing patterns.
3. Return a concise brief covering: Objective & Acceptance Criteria, External Context, Relevant Codebase Files (with line ranges), and Gaps/Open Questions.

After `scout` finishes, present a concise summary and ask me to confirm any open questions before moving to `/plan`.
