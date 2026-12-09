/**
 * Outside Agent Extension for Pi
 *
 * Runs an outside agent (official `agy` CLI, claude, codex, kiro variants) through
 * agent-skills-setup's `~/.agent-skills-setup/outside-agent.sh run`, which owns agent
 * selection, model table, agy review allowlist, rate-limit state and attempt logging.
 *
 * No OAuth tokens are reused: each outside agent runs as its own official CLI.
 *
 * Tool:    outside_agent { purpose, prompt, model?, effort?, allowEdits?, timeout?, cwd?, rubric? }
 * Command: /outside [status | delegate|review|investigate <prompt>]
 *
 * Env:
 *   OUTSIDE_AGENT_SH          override script path
 *   PI_WORKFLOW_DISABLE_OUTSIDE=1  disable this extension
 */

import { spawn } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { StringEnum } from "@earendil-works/pi-ai";
import { type ExtensionAPI, truncateHead } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";

type Purpose = "delegate" | "review" | "investigate";
type Family = "claude" | "openai" | "gemini";

const PURPOSES = ["delegate", "review", "investigate"] as const;
const FAMILIES = ["claude", "openai", "gemini"] as const;
const DEFAULT_TIMEOUT_S: Record<Purpose, number> = { delegate: 110, review: 1200, investigate: 1200 };
const KILL_GRACE_MS = 15_000;
const MAX_OUTPUT_BYTES = 50 * 1024;

function scriptPath(): string {
	return process.env.OUTSIDE_AGENT_SH?.trim() || path.join(os.homedir(), ".agent-skills-setup", "outside-agent.sh");
}

/** Map the current pi model to agent-skills-setup's `--from` family (so it picks a different agent). */
export function familyOf(provider?: string, id?: string): Family {
	const s = `${provider ?? ""}/${id ?? ""}`.toLowerCase();
	if (/claude|anthropic|opus|sonnet|haiku/.test(s)) return "claude";
	if (/gemini|google|antigravity|agy/.test(s)) return "gemini";
	if (/gpt|openai|codex|o\d/.test(s)) return "openai";
	return "claude";
}

interface RunArgs {
	purpose: Purpose;
	prompt: string;
	from: Family;
	model?: string;
	effort?: string;
	allowEdits?: boolean;
	timeout?: number;
	cwd: string;
	rubric?: boolean;
}

export function buildArgv(a: RunArgs): string[] {
	const argv = ["run", "--purpose", a.purpose, "--from", a.from, "--cwd", a.cwd];
	if (a.timeout) argv.push("--timeout", String(a.timeout));
	if (a.allowEdits) argv.push("--allow-edits");
	if (a.model) argv.push("--model", a.model);
	if (a.effort) argv.push("--effort", a.effort);
	if (a.rubric) argv.push("--rubric");
	argv.push("--", a.prompt);
	return argv;
}

interface RunResult {
	code: number | null;
	stdout: string;
	stderr: string;
}

function runScript(argv: string[], timeoutS: number, signal?: AbortSignal): Promise<RunResult> {
	return new Promise((resolve) => {
		let stdout = "";
		let stderr = "";
		let settled = false;
		const finish = (r: RunResult) => {
			if (settled) return;
			settled = true;
			clearTimeout(killer);
			signal?.removeEventListener("abort", onAbort);
			resolve(r);
		};
		// Own process group (detached) so a hook cannot grab pi's tty (cf. agy SIGTTIN fix).
		const proc = spawn("bash", [scriptPath(), ...argv], {
			stdio: ["ignore", "pipe", "pipe"],
			detached: true,
			env: { ...process.env, POLISH_DISABLE: "1" },
		});
		const kill = () => {
			try {
				if (proc.pid) process.kill(-proc.pid, "SIGTERM");
			} catch {
				/* already gone */
			}
		};
		const onAbort = () => kill();
		signal?.addEventListener("abort", onAbort, { once: true });
		// The script enforces --timeout per agent; this is only a backstop.
		const killer = setTimeout(kill, timeoutS * 1000 * 3 + KILL_GRACE_MS);
		proc.stdout.on("data", (d) => (stdout += d));
		proc.stderr.on("data", (d) => (stderr += d));
		proc.on("error", (e) => finish({ code: null, stdout, stderr: `${stderr}\n${e.message}` }));
		proc.on("close", (code) => finish({ code, stdout, stderr }));
	});
}

function lastLine(s: string): string {
	return s.trim().split("\n").filter(Boolean).pop() ?? "";
}

export default function (pi: ExtensionAPI) {
	if (process.env.PI_WORKFLOW_DISABLE_OUTSIDE === "1") return;

	const run = async (a: RunArgs, signal?: AbortSignal) => {
		if (!fs.existsSync(scriptPath())) {
			return { ok: false, text: `outside-agent script not found at ${scriptPath()} (install agent-skills-setup or set OUTSIDE_AGENT_SH)` };
		}
		const r = await runScript(buildArgv(a), a.timeout ?? DEFAULT_TIMEOUT_S[a.purpose], signal);
		if (r.code === 0) {
			const t = truncateHead(r.stdout.trim(), { maxBytes: MAX_OUTPUT_BYTES });
			return { ok: true, text: t.content + (t.truncated ? "\n[output truncated]" : "") };
		}
		// Exit 2 = no outside agent worked: report its stderr line, do not work around it.
		const why = lastLine(r.stderr) || lastLine(r.stdout) || `exit ${r.code}`;
		return { ok: false, text: `outside agent failed (exit ${r.code}): ${why}` };
	};

	pi.on("tool_result", (event) => {
		if (event.toolName !== "outside_agent") return;
		if ((event.details as { isError?: boolean } | undefined)?.isError) return { isError: true };
	});

	pi.registerTool({
		name: "outside_agent",
		label: "Outside Agent",
		description: [
			"Run an outside agent (official agy/Gemini CLI, claude, codex) via agent-skills-setup's outside-agent.sh.",
			"Use for an independent cross-model review, investigation, or delegated task.",
			"The script picks an agent from a different model family than yours; pass `model` (from `agy models`) to force agy.",
			"On failure, report the error and do not work around it.",
		].join(" "),
		parameters: Type.Object({
			purpose: StringEnum(PURPOSES, { description: "delegate | review | investigate" }),
			prompt: Type.String({ description: "Self-contained prompt: request, acceptance checks, diff/test output as needed" }),
			model: Type.Optional(Type.String({ description: "agy model name; runs agy only" })),
			effort: Type.Optional(StringEnum(["low", "medium", "high", "xhigh", "max"] as const, { description: "agy effort; needs model" })),
			allowEdits: Type.Optional(Type.Boolean({ description: "Let a delegate edit files. Default false" })),
			timeout: Type.Optional(Type.Number({ description: "Seconds per agent (default 110 delegate, 1200 otherwise)" })),
			cwd: Type.Optional(Type.String({ description: "Working directory (default: session cwd)" })),
			rubric: Type.Optional(Type.Boolean({ description: "Append evaluator rubric (review only)" })),
		}),
		async execute(_id, params, signal, onUpdate, ctx) {
			const from = familyOf(ctx.model?.provider, ctx.model?.id);
			onUpdate?.({ content: [{ type: "text", text: `outside agent: ${params.purpose} (from ${from})…` }], details: {} });
			const res = await run(
				{
					purpose: params.purpose as Purpose,
					prompt: params.prompt,
					from,
					model: params.model,
					effort: params.effort,
					allowEdits: params.allowEdits,
					timeout: params.timeout,
					cwd: params.cwd ? path.resolve(ctx.cwd, params.cwd) : ctx.cwd,
					rubric: params.rubric,
				},
				signal,
			);
			return { content: [{ type: "text", text: res.text }], details: { isError: !res.ok } };
		},
	});

	pi.registerCommand("outside", {
		description: "Outside agent (agy/claude/codex via agent-skills-setup): /outside status | /outside <delegate|review|investigate> <prompt>",
		handler: async (args, ctx) => {
			const text = (args ?? "").trim();
			if (!text || text === "status") {
				if (!fs.existsSync(scriptPath())) {
					ctx.ui.notify(`outside-agent script not found at ${scriptPath()}`, "error");
					return;
				}
				const r = await runScript(["status"], 60);
				ctx.ui.notify(`outside-agent (${scriptPath()}):\n${(r.stdout + r.stderr).trim()}`, r.code === 0 ? "info" : "warning");
				return;
			}
			const [purpose, ...rest] = text.split(/\s+/);
			if (!PURPOSES.includes(purpose as Purpose) || rest.length === 0) {
				ctx.ui.notify("Usage: /outside status | /outside <delegate|review|investigate> <prompt>", "warning");
				return;
			}
			const from = familyOf(ctx.model?.provider, ctx.model?.id);
			ctx.ui.notify(`outside agent: ${purpose} (from ${from}) running…`, "info");
			const res = await run({ purpose: purpose as Purpose, prompt: rest.join(" "), from, cwd: ctx.cwd });
			ctx.ui.notify(res.text, res.ok ? "info" : "error");
		},
	});
}

export { FAMILIES };
