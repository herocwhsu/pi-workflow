/**
 * Provider-Agnostic Goal Loop Extension for Pi
 *
 * Works across ALL Pi providers (kiro-claude, kiro-codex, antigravity, anthropic, openai, etc.).
 * Uses `/loop` (distinct from `pi-agy-provider`'s `/goal` so there is no command collision).
 *
 * Usage:
 *   /loop <task>
 *   /loop --verify "pytest" <task>
 *   /loop --max 10 --verify "./init.sh" <task>
 *   /loop status
 *   /loop off
 *
 * Completion contract:
 *   - Model emits `<!-- LOOP_COMPLETE -->` when all deliverables are genuinely done.
 *   - If `--verify "<cmd>"` is provided, completion is ACCEPTED ONLY when `<cmd>` exits 0.
 *     Otherwise the failing command output is fed back and the loop continues automatically.
 */

import { exec } from "node:child_process";
import type { Message } from "@earendil-works/pi-ai";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { type GateResultEvent, WORKFLOW_EVENTS } from "./workflow-events.ts";

const COMPLETE_MARKER = "<!-- LOOP_COMPLETE -->";
const DEFAULT_MAX_ITERATIONS = 8;
const VERIFY_TIMEOUT_MS = 180_000;
const MAX_VERIFY_OUTPUT_CHARS = 6000;

interface LoopState {
	task: string;
	verifyCmd?: string;
	maxIterations: number;
	iteration: number;
	startedAt: number;
}

interface ParsedLoopArgs {
	verifyCmd?: string;
	maxIterations: number;
	task: string;
}

function parseLoopArgs(raw: string): ParsedLoopArgs {
	let rest = raw.trim();
	let verifyCmd: string | undefined;
	let maxIterations = DEFAULT_MAX_ITERATIONS;

	while (rest.startsWith("--")) {
		const verifyQuoted = rest.match(/^--verify\s+(?:"([^"]+)"|'([^']+)')(?:\s+(.*))?$/s);
		if (verifyQuoted) {
			verifyCmd = (verifyQuoted[1] ?? verifyQuoted[2] ?? "").trim();
			rest = (verifyQuoted[3] ?? "").trim();
			continue;
		}
		const verifyPlain = rest.match(/^--verify\s+(\S+)(?:\s+(.*))?$/s);
		if (verifyPlain) {
			verifyCmd = verifyPlain[1].trim();
			rest = (verifyPlain[2] ?? "").trim();
			continue;
		}
		const maxMatch = rest.match(/^--max\s+(\d+)(?:\s+(.*))?$/s);
		if (maxMatch) {
			const parsed = Number(maxMatch[1]);
			if (Number.isFinite(parsed) && parsed >= 1 && parsed <= 50) {
				maxIterations = parsed;
			}
			rest = (maxMatch[2] ?? "").trim();
			continue;
		}
		break;
	}

	return { verifyCmd, maxIterations, task: rest };
}

function getLastAssistantText(messages: readonly Message[]): string {
	for (let i = messages.length - 1; i >= 0; i--) {
		const msg = messages[i];
		if (msg.role === "assistant") {
			return msg.content
				.filter((part): part is { type: "text"; text: string } => part.type === "text")
				.map((part) => part.text)
				.join("\n");
		}
	}
	return "";
}

function runShellCommand(
	cmd: string,
	cwd: string,
	signal?: AbortSignal,
): Promise<{ ok: boolean; exitCode: number | null; output: string }> {
	return new Promise((resolve) => {
		exec(
			cmd,
			{
				cwd,
				timeout: VERIFY_TIMEOUT_MS,
				maxBuffer: 2 * 1024 * 1024,
				signal,
			},
			(error, stdout, stderr) => {
				const combined = [stdout, stderr].filter(Boolean).join("\n").trim();
				const clipped =
					combined.length > MAX_VERIFY_OUTPUT_CHARS
						? `...[truncated]...\n${combined.slice(-MAX_VERIFY_OUTPUT_CHARS)}`
						: combined;
				if (!error) {
					resolve({ ok: true, exitCode: 0, output: clipped });
					return;
				}
				const exitCode = typeof error.code === "number" ? error.code : 1;
				resolve({
					ok: false,
					exitCode,
					output: clipped || error.message,
				});
			},
		);
	});
}

function buildInitialPrompt(state: LoopState): string {
	const verifyNote = state.verifyCmd
		? `\nVerification gate: before finishing, ensure \`${state.verifyCmd}\` exits 0 (it will also be checked automatically).`
		: "";
	return [
		`Autonomous goal loop (max ${state.maxIterations} continuations):`,
		"",
		state.task,
		verifyNote,
		"",
		`Work step by step until every deliverable is genuinely complete and verified. Only when completely done, include ${COMPLETE_MARKER} in your final response.`,
	]
		.filter((line) => line !== undefined)
		.join("\n");
}

function updateStatus(ctx: ExtensionContext, active: LoopState | null): void {
	if (!ctx.hasUI) return;
	if (!active) {
		ctx.ui.setStatus("goal-loop", undefined);
		return;
	}
	const verifyBadge = active.verifyCmd ? ` · verify` : "";
	ctx.ui.setStatus(
		"goal-loop",
		ctx.ui.theme.fg("accent", `loop ${active.iteration}/${active.maxIterations}${verifyBadge}`),
	);
}

export default function (pi: ExtensionAPI) {
	let active: LoopState | null = null;

	const persistState = (state: LoopState | null) => {
		pi.appendEntry("goal-loop-state", state ? { ...state } : { cleared: true });
	};

	const restoreFromSession = (ctx: ExtensionContext) => {
		active = null;
		const branch = ctx.sessionManager.getBranch();
		for (let i = branch.length - 1; i >= 0; i--) {
			const entry = branch[i];
			if (entry.type === "custom" && entry.customType === "goal-loop-state") {
				const data = entry.data as (LoopState & { cleared?: boolean }) | undefined;
				if (data && !data.cleared && typeof data.task === "string") {
					active = {
						task: data.task,
						verifyCmd: data.verifyCmd,
						maxIterations: data.maxIterations || DEFAULT_MAX_ITERATIONS,
						iteration: data.iteration || 0,
						startedAt: data.startedAt || Date.now(),
					};
				}
				break;
			}
		}
		updateStatus(ctx, active);
	};

	pi.on("session_start", (_event, ctx) => {
		restoreFromSession(ctx);
	});

	pi.on("session_tree", (_event, ctx) => {
		restoreFromSession(ctx);
	});

	pi.on("agent_before_settle", async (event, ctx) => {
		if (!active) return;

		if (event.outcome === "aborted") {
			active = null;
			persistState(null);
			updateStatus(ctx, null);
			if (ctx.hasUI) ctx.ui.notify("Goal loop aborted.", "warning");
			return;
		}

		if (event.outcome === "error" || !event.context.canContinue) {
			active = null;
			persistState(null);
			updateStatus(ctx, null);
			if (ctx.hasUI) ctx.ui.notify("Goal loop stopped due to turn error.", "warning");
			return;
		}

		const lastText = getLastAssistantText(event.context.llmMessages);
		const claimsComplete = lastText.includes(COMPLETE_MARKER);

		if (claimsComplete) {
			if (!active.verifyCmd) {
				active = null;
				persistState(null);
				updateStatus(ctx, null);
				if (ctx.hasUI) ctx.ui.notify("Goal loop completed.", "info");
				return;
			}

			// Run deterministic verification gate before accepting completion
			if (ctx.hasUI) ctx.ui.notify(`Running loop verify: ${active.verifyCmd}`, "info");
			const verify = await runShellCommand(active.verifyCmd, ctx.cwd, ctx.signal);
			pi.events.emit(WORKFLOW_EVENTS.GATE_RESULT, {
				gate: "loop_verify",
				passed: verify.ok,
				exitCode: verify.exitCode ?? (verify.ok ? 0 : 1),
				command: active.verifyCmd,
				detail: verify.ok ? undefined : verify.output.slice(0, 300),
			} satisfies GateResultEvent);
			if (verify.ok) {
				active = null;
				persistState(null);
				updateStatus(ctx, null);
				if (ctx.hasUI) ctx.ui.notify("Goal loop completed and verify gate passed.", "info");
				return;
			}

			if (active.iteration >= active.maxIterations) {
				const max = active.maxIterations;
				active = null;
				persistState(null);
				updateStatus(ctx, null);
				if (ctx.hasUI) {
					ctx.ui.notify(`Goal loop hit max iterations (${max}); verify still failing.`, "warning");
				}
				return;
			}

			active.iteration += 1;
			persistState(active);
			updateStatus(ctx, active);

			return {
				entries: [
					...event.entries,
					{
						type: "custom_message",
						customType: "goal-loop-verify-failed",
						content: [
							`[Goal Loop ${active.iteration}/${active.maxIterations}] Completion rejected because verification command failed (exit ${verify.exitCode}):`,
							`Command: ${active.verifyCmd}`,
							"```",
							verify.output || "(no output)",
							"```",
							`Fix the issue, re-run verification, and include ${COMPLETE_MARKER} once passing.`,
						].join("\n"),
						display: true,
					},
				],
				continue: true,
			};
		}

		if (active.iteration >= active.maxIterations) {
			const max = active.maxIterations;
			active = null;
			persistState(null);
			updateStatus(ctx, null);
			if (ctx.hasUI) ctx.ui.notify(`Goal loop stopped after ${max} continuations.`, "warning");
			return;
		}

		active.iteration += 1;
		persistState(active);
		updateStatus(ctx, active);

		return {
			entries: [
				...event.entries,
				{
					type: "custom_message",
					customType: "goal-loop-continue",
					content: [
						`[Goal Loop ${active.iteration}/${active.maxIterations}] Continue working on the goal:`,
						active.task,
						active.verifyCmd ? `Verification command: ${active.verifyCmd}` : "",
						`Audit what remains, execute the next step, and include ${COMPLETE_MARKER} only when genuinely complete.`,
					]
						.filter(Boolean)
						.join("\n"),
					display: false,
				},
			],
			continue: true,
		};
	});

	pi.registerCommand("loop", {
		description: 'Provider-agnostic goal loop: /loop [--max N] [--verify "cmd"] <task> | status | off',
		handler: async (args, ctx) => {
			const trimmed = args.trim();
			if (!trimmed || /^status$/i.test(trimmed)) {
				if (!active) {
					ctx.ui.notify('Goal loop is OFF. Usage: /loop [--max N] [--verify "cmd"] <task>', "info");
				} else {
					const verifyNote = active.verifyCmd ? ` | verify="${active.verifyCmd}"` : "";
					ctx.ui.notify(
						`Goal loop ON (${active.iteration}/${active.maxIterations}${verifyNote}): ${active.task}`,
						"info",
					);
				}
				return;
			}

			if (/^(off|stop|cancel)$/i.test(trimmed)) {
				active = null;
				persistState(null);
				updateStatus(ctx, null);
				ctx.ui.notify("Goal loop cancelled.", "info");
				return;
			}

			const parsed = parseLoopArgs(trimmed);
			if (!parsed.task) {
				ctx.ui.notify('Usage: /loop [--max N] [--verify "cmd"] <task>', "warning");
				return;
			}

			active = {
				task: parsed.task,
				verifyCmd: parsed.verifyCmd,
				maxIterations: parsed.maxIterations,
				iteration: 0,
				startedAt: Date.now(),
			};
			persistState(active);
			updateStatus(ctx, active);

			const prompt = buildInitialPrompt(active);
			if (ctx.isIdle()) {
				pi.sendUserMessage(prompt);
			} else {
				pi.sendUserMessage(prompt, { deliverAs: "followUp" });
				ctx.ui.notify("Goal loop queued as follow-up.", "info");
			}
		},
	});
}
