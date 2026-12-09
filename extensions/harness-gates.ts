/**
 * Harness Gates Extension for Pi
 *
 * Bridges existing `agent-harness.json` verify commands (from `agent-skills-setup`)
 * into Pi's mechanical `agent_before_settle` lifecycle, plus quick shell-syntax checks
 * on `.sh` edits.
 *
 * Behavior:
 *   - Auto-activates in repos containing `agent-harness.json` (zero friction in other repos).
 *   - Tracks whether `edit` or `write` modified files during the current run.
 *   - Before settling after file edits, runs `verify` commands from `agent-harness.json`
 *     (and optionally `secret-scan.sh` if installed at `~/.agent-skills-setup/hooks/`).
 *   - On failure, feeds error output back to the model and continues automatically
 *     (up to MAX_GATE_RETRIES per run to avoid infinite loops).
 *
 * Commands:
 *   /gates [status | on | off | run]
 */

import { exec } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { type GateResultEvent, WORKFLOW_EVENTS } from "./workflow-events.ts";

const MAX_GATE_RETRIES = 2;
const VERIFY_TIMEOUT_MS = 300_000;
const MAX_OUTPUT_CHARS = 5000;

interface AgentHarnessConfig {
	project?: { name?: string };
	verify?: string[];
}

interface RepoHarness {
	rootDir: string;
	configPath: string;
	config: AgentHarnessConfig;
}

function findRepoHarness(cwd: string): RepoHarness | null {
	let current = path.resolve(cwd);
	while (true) {
		const candidate = path.join(current, "agent-harness.json");
		if (fs.existsSync(candidate)) {
			try {
				const parsed = JSON.parse(fs.readFileSync(candidate, "utf-8")) as AgentHarnessConfig;
				return { rootDir: current, configPath: candidate, config: parsed };
			} catch {
				return null;
			}
		}
		const parent = path.dirname(current);
		if (parent === current) return null;
		current = parent;
	}
}

function runCommand(
	cmd: string,
	cwd: string,
	signal?: AbortSignal,
	timeoutMs = VERIFY_TIMEOUT_MS,
): Promise<{ ok: boolean; exitCode: number; output: string }> {
	return new Promise((resolve) => {
		exec(
			cmd,
			{
				cwd,
				timeout: timeoutMs,
				maxBuffer: 2 * 1024 * 1024,
				signal,
			},
			(error, stdout, stderr) => {
				const combined = [stdout, stderr].filter(Boolean).join("\n").trim();
				const output =
					combined.length > MAX_OUTPUT_CHARS
						? `...[truncated]...\n${combined.slice(-MAX_OUTPUT_CHARS)}`
						: combined;
				if (!error) {
					resolve({ ok: true, exitCode: 0, output });
					return;
				}
				const exitCode = typeof error.code === "number" ? error.code : 1;
				resolve({ ok: false, exitCode, output: output || error.message });
			},
		);
	});
}

async function runVerifySuite(
	harness: RepoHarness,
	signal?: AbortSignal,
): Promise<{ ok: boolean; failedCmd?: string; exitCode?: number; output?: string }> {
	const commands = Array.isArray(harness.config.verify) ? harness.config.verify.filter(Boolean) : [];
	for (const cmd of commands) {
		const res = await runCommand(cmd, harness.rootDir, signal);
		if (!res.ok) {
			return { ok: false, failedCmd: cmd, exitCode: res.exitCode, output: res.output };
		}
	}

	const secretScan = path.join(os.homedir(), ".agent-skills-setup", "hooks", "secret-scan.sh");
	if (fs.existsSync(secretScan)) {
		const res = await runCommand(`bash "${secretScan}"`, harness.rootDir, signal, 60_000);
		if (!res.ok) {
			return { ok: false, failedCmd: secretScan, exitCode: res.exitCode, output: res.output };
		}
	}

	return { ok: true };
}

export default function (pi: ExtensionAPI) {
	let enabledOverride: boolean | null =
		process.env.PI_WORKFLOW_DISABLE_GATES === "1" ? false : null;
	let editedThisRun = false;
	let editedShellFiles = new Set<string>();
	let retriesThisRun = 0;

	const isEnabledFor = (harness: RepoHarness | null): boolean => {
		if (enabledOverride !== null) return enabledOverride;
		return harness !== null;
	};

	const updateStatus = (ctx: ExtensionContext) => {
		if (!ctx.hasUI) return;
		const harness = findRepoHarness(ctx.cwd);
		if (!isEnabledFor(harness) || !harness) {
			ctx.ui.setStatus("harness-gates", undefined);
			return;
		}
		const count = harness.config.verify?.length ?? 0;
		ctx.ui.setStatus(
			"harness-gates",
			ctx.ui.theme.fg("dim", `gates:${count}`),
		);
	};

	pi.on("session_start", (_event, ctx) => {
		updateStatus(ctx);
	});

	pi.on("agent_start", () => {
		editedThisRun = false;
		editedShellFiles = new Set<string>();
		retriesThisRun = 0;
	});

	pi.on("tool_execution_end", async (event, ctx) => {
		if (event.isError) return;
		if (event.toolName !== "edit" && event.toolName !== "write") return;

		editedThisRun = true;
		const filePath =
			typeof event.args?.path === "string"
				? event.args.path
				: typeof event.args?.file_path === "string"
					? event.args.file_path
					: undefined;

		if (filePath && filePath.endsWith(".sh")) {
			const resolved = path.resolve(ctx.cwd, filePath);
			editedShellFiles.add(resolved);
		}
	});

	pi.on("agent_before_settle", async (event, ctx) => {
		if (event.outcome !== "completed" || !event.context.canContinue) return;
		if (!editedThisRun) return;

		const harness = findRepoHarness(ctx.cwd);
		if (!isEnabledFor(harness)) return;

		// Fast syntax check for any modified shell scripts
		for (const shFile of editedShellFiles) {
			if (!fs.existsSync(shFile)) continue;
			const syntax = await runCommand(`bash -n "${shFile}"`, ctx.cwd, ctx.signal, 15_000);
			if (!syntax.ok) {
				pi.events.emit(WORKFLOW_EVENTS.GATE_RESULT, {
					gate: "shell_syntax",
					passed: false,
					exitCode: syntax.exitCode,
					command: `bash -n ${path.basename(shFile)}`,
					detail: syntax.output.slice(0, 300),
				} satisfies GateResultEvent);
			}
			if (!syntax.ok && retriesThisRun < MAX_GATE_RETRIES) {
				retriesThisRun += 1;
				return {
					entries: [
						...event.entries,
						{
							type: "custom_message",
							customType: "harness-gate-failed",
							content: [
								`[Harness Gate] Shell syntax check failed for ${shFile}:`,
								"```",
								syntax.output,
								"```",
								"Fix the shell syntax error before finishing.",
							].join("\n"),
							display: true,
						},
					],
					continue: true,
				};
			}
		}

		if (!harness) return;
		if (retriesThisRun >= MAX_GATE_RETRIES) return;

		if (ctx.hasUI) {
			ctx.ui.notify(
				`Running harness verify (${harness.config.project?.name ?? path.basename(harness.rootDir)})...`,
				"info",
			);
		}

		const result = await runVerifySuite(harness, ctx.signal);
		pi.events.emit(WORKFLOW_EVENTS.GATE_RESULT, {
			gate: "harness_verify",
			passed: result.ok,
			exitCode: result.ok ? 0 : result.exitCode,
			command: result.ok ? harness.config.verify?.join(" && ") : result.failedCmd,
			detail: result.ok ? undefined : (result.output ?? "").slice(0, 300),
		} satisfies GateResultEvent);
		if (result.ok) {
			editedThisRun = false;
			editedShellFiles.clear();
			return;
		}

		retriesThisRun += 1;
		return {
			entries: [
				...event.entries,
				{
					type: "custom_message",
					customType: "harness-gate-failed",
					content: [
						`[Harness Gate ${retriesThisRun}/${MAX_GATE_RETRIES}] Verification failed (exit ${result.exitCode}):`,
						`Command: ${result.failedCmd}`,
						"```",
						result.output || "(no output)",
						"```",
						"Fix the failure and re-verify before completing.",
					].join("\n"),
					display: true,
				},
			],
			continue: true,
		};
	});

	pi.registerCommand("gates", {
		description: "Inspect, toggle, or run agent-harness.json verification gates (status|on|off|run)",
		handler: async (args, ctx) => {
			const sub = (args.trim().split(/\s+/)[0] || "status").toLowerCase();
			const harness = findRepoHarness(ctx.cwd);

			if (sub === "on") {
				enabledOverride = true;
				updateStatus(ctx);
				ctx.ui.notify("Harness gates: ON", "info");
				return;
			}
			if (sub === "off") {
				enabledOverride = false;
				updateStatus(ctx);
				ctx.ui.notify("Harness gates: OFF", "info");
				return;
			}
			if (sub === "run") {
				if (!harness) {
					ctx.ui.notify("No agent-harness.json found in this directory tree.", "warning");
					return;
				}
				ctx.ui.notify(`Running verify suite in ${harness.rootDir}...`, "info");
				const res = await runVerifySuite(harness);
				pi.events.emit(WORKFLOW_EVENTS.GATE_RESULT, {
					gate: "harness_verify",
					passed: res.ok,
					exitCode: res.ok ? 0 : res.exitCode,
					command: res.ok ? harness.config.verify?.join(" && ") : res.failedCmd,
					detail: res.ok ? undefined : (res.output ?? "").slice(0, 300),
				} satisfies GateResultEvent);
				if (res.ok) {
					ctx.ui.notify("All harness gates passed.", "info");
				} else {
					ctx.ui.notify(`Gate failed (${res.failedCmd}, exit ${res.exitCode}): ${(res.output ?? "").slice(0, 200)}`, "error");
				}
				return;
			}

			const enabled = isEnabledFor(harness);
			const verifyList = harness?.config.verify?.join(", ") || "none";
			ctx.ui.notify(
				`Harness gates: ${enabled ? "ON" : "OFF"} | config: ${harness ? harness.configPath : "none"} | verify: ${verifyList}`,
				"info",
			);
		},
	});
}
