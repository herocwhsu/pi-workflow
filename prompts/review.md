---
description: Step 4 — Run two parallel fresh-context reviewers across different model families
argument-hint: "[base-ref or focus]"
---
Run Step 4 (Independent Parallel Review) focusing on: ${@:-the current git diff against HEAD/main}.

Use the `subagent` tool in **parallel mode** (`tasks` array) to launch both fresh-context reviewers simultaneously:
1. `reviewer-claude`: Review `git diff` and changed files for spec conformance, business logic correctness, architecture fit, and test intent.
2. `reviewer-codex`: Independently review `git diff` and changed files for edge cases, security/secrets, error handling, concurrency, and subtle regressions.

After both reviewers finish:
- Deduplicate and merge their findings into **Blocking (Must Fix)**, **Warnings (Should Fix)**, and **Verdict**.
- Clearly note where both reviewers agreed vs. where only one flagged an issue.
- Do not edit files yet unless I ask you to apply fixes.
