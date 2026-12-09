/**
 * Polish Input Extension for Pi
 *
 * Rewrites single-line user prompts into natural English as a learning side-channel
 * (and optionally replaces the prompt sent to the model when replace mode is enabled).
 *
 * - Displays `[polish] <corrected>` durably in the transcript via `pi.appendEntry` +
 *   `pi.registerEntryRenderer`, so it NEVER enters LLM context or breaks prompt cache.
 * - Uses Pi's own configured fast model via `ctx.modelRegistry.complete()` (e.g.
 *   `kiro-claude/claude-haiku-4.5` or `kiro-claude/claude-sonnet-5.5`), with an optional
 *   best-effort fallback to an existing local `polish.py` script if no direct HTTP model
 *   is configured.
 * - Always fails open: errors or timeouts never block the user's prompt.
 *
 * Commands:
 *   /polish [status | on | off | replace on|off | display line|diff | model <provider/id|auto> | test <text>]
 *
 * Env vars:
 *   POLISH_DISABLE=1            Disable at startup
 *   POLISH_REPLACE=1            Send polished text to the model (default: display-only)
 *   POLISH_DISPLAY=line|diff    Display format (default: line)
 *   POLISH_MODEL=provider/id    Pin a specific Pi model for polishing
 *   POLISH_TIMEOUT_MS=4000      Max wait before failing open (ms)
 */

import { execFile } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { promisify } from "node:util";
import { type Model, uuidv7 } from "@earendil-works/pi-ai";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { Box, Text } from "@earendil-works/pi-tui";

const execFileAsync = promisify(execFile);

const MAX_LEN = 4000;
const DEFAULT_TIMEOUT_MS = 6000;

const SYSTEM_PROMPT =
	"You are a copy editor, not an assistant. The user turn contains one message " +
	"inside <text> tags. Rewrite only that message as clear, natural English, keeping its " +
	"meaning, person, and technical terms, code, file paths, URLs, and command-line " +
	"flags verbatim. Never reply to it, answer it, or comment on it. Output only the " +
	"rewritten message, with no tags. If it is already fluent natural English, output it unchanged.";

const PREFERRED_MODELS: readonly [string, string][] = [
	["kiro-claude", "claude-sonnet-5.5"],
	["kiro-claude", "claude-haiku-4.5"],
	["anthropic", "claude-haiku-4-5"],
	["anthropic", "claude-3-5-haiku-latest"],
	["openai", "gpt-4o-mini"],
	["google", "gemini-2.5-flash"],
];

interface PolishEntryData {
	original: string;
	polished: string;
	replaced: boolean;
	displayMode: "line" | "diff";
	modelLabel: string;
	timestamp: number;
}

interface PolishState {
	enabled: boolean;
	replace: boolean;
	displayMode: "line" | "diff";
	pinnedModel: string | null;
}

function parseTimeoutMs(): number {
	const raw = Number(process.env.POLISH_TIMEOUT_MS);
	return Number.isFinite(raw) && raw >= 500 ? raw : DEFAULT_TIMEOUT_MS;
}

function wrapText(text: string): string {
	return `<text>${text}</text>`;
}

function unwrapText(text: string): string {
	const trimmed = text.trim();
	const match = trimmed.match(/^<text>([\s\S]*)<\/text>$/i);
	return (match ? match[1] : trimmed).trim();
}

function extractAsciiWords(s: string): Set<string> {
	const matches = s.toLowerCase().replace(/['\u2019]/g, "").match(/[a-z0-9]+/g);
	return new Set(matches ?? []);
}

/** Reject outputs that look like an assistant reply rather than a copy-edit rewrite. */
function replyReason(original: string, corrected: string): string | null {
	if (!corrected) return "empty";
	if (corrected.includes("\n")) return "multi-line";
	if (corrected.length > original.length * 2 + 40) return "too-long";
	const src = extractAsciiWords(original);
	if (src.size >= 3) {
		const dst = extractAsciiWords(corrected);
		let shared = 0;
		for (const w of src) {
			if (dst.has(w)) shared++;
		}
		if (shared / src.size < 0.45) return "low-overlap";
	}
	return null;
}

function shouldSkip(text: string, enabled: boolean): string | null {
	if (!enabled) return "disabled";
	if (!text.trim()) return "empty";
	if (text.startsWith("/")) return "slash-command";
	if (text.includes("\n")) return "multi-line";
	if (text.length > MAX_LEN) return "too-long";
	return null;
}

/** Simple word-level LCS diff for `displayMode === "diff"`. */
function formatWordDiff(
	original: string,
	polished: string,
	fg: (color: "dim" | "error" | "success" | "text", text: string) => string,
): string {
	const a = original.split(/\s+/).filter(Boolean);
	const b = polished.split(/\s+/).filter(Boolean);
	const m = a.length;
	const n = b.length;
	const dp: number[][] = Array.from({ length: m + 1 }, () => new Array<number>(n + 1).fill(0));

	for (let i = m - 1; i >= 0; i--) {
		for (let j = n - 1; j >= 0; j--) {
			dp[i][j] = a[i] === b[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
		}
	}

	const parts: string[] = [];
	let i = 0;
	let j = 0;
	while (i < m && j < n) {
		if (a[i] === b[j]) {
			parts.push(fg("text", a[i]));
			i++;
			j++;
		} else if (dp[i + 1][j] >= dp[i][j + 1]) {
			parts.push(fg("error", `-${a[i]}`));
			i++;
		} else {
			parts.push(fg("success", `+${b[j]}`));
			j++;
		}
	}
	while (i < m) parts.push(fg("error", `-${a[i++]}`));
	while (j < n) parts.push(fg("success", `+${b[j++]}`));
	return parts.join(" ");
}

function resolveModelBySpec(ctx: ExtensionContext, spec: string): Model<any> | undefined {
	const trimmed = spec.trim();
	if (!trimmed) return undefined;
	const slash = trimmed.indexOf("/");
	if (slash > 0) {
		const provider = trimmed.slice(0, slash);
		const id = trimmed.slice(slash + 1);
		const exact = ctx.modelRegistry.find(provider, id);
		if (exact && ctx.modelRegistry.hasConfiguredAuth(exact)) return exact;
	}
	return ctx.modelRegistry
		.getAvailable()
		.find(
			(m) =>
				`${m.provider}/${m.id}`.toLowerCase() === trimmed.toLowerCase() ||
				m.id.toLowerCase() === trimmed.toLowerCase(),
		);
}

function resolvePolishCandidates(ctx: ExtensionContext, pinnedModel: string | null): Model<any>[] {
	if (pinnedModel) {
		const exact = resolveModelBySpec(ctx, pinnedModel);
		return exact ? [exact] : [];
	}

	const found: Model<any>[] = [];
	const seen = new Set<string>();
	const pushIfAuthed = (m: Model<any> | undefined) => {
		if (!m || !ctx.modelRegistry.hasConfiguredAuth(m)) return;
		const key = `${m.provider}/${m.id}`;
		if (seen.has(key)) return;
		seen.add(key);
		found.push(m);
	};

	for (const [provider, id] of PREFERRED_MODELS) {
		pushIfAuthed(ctx.modelRegistry.find(provider, id));
	}

	// Any fast direct HTTP model (avoid CLI-backed antigravity unless explicitly pinned)
	for (const m of ctx.modelRegistry.getAvailable()) {
		if (m.provider !== "antigravity" && /(haiku|flash|mini|nano|small)/i.test(m.id)) {
			pushIfAuthed(m);
		}
	}
	return found;
}

function resolvePolishModel(ctx: ExtensionContext, pinnedModel: string | null): Model<any> | undefined {
	return resolvePolishCandidates(ctx, pinnedModel)[0];
}

function findLegacyPolishScript(): string | undefined {
	const candidates = [
		process.env.POLISH_PY_PATH,
		path.join(os.homedir(), ".claude", "skills", "utils", "polish-input", "lib", "polish.py"),
		path.join(os.homedir(), ".codex", "skills", "utils", "polish-input", "lib", "polish.py"),
		path.join(os.homedir(), "Project", "agent-skills-setup", "skills", "utils", "polish-input", "lib", "polish.py"),
	].filter((p): p is string => Boolean(p));

	return candidates.find((p) => fs.existsSync(p));
}

async function polishWithLegacyScript(text: string, timeoutMs: number): Promise<{ polished: string; modelLabel: string } | null> {
	const script = findLegacyPolishScript();
	if (!script) return null;

	try {
		const { stdout } = await new Promise<{ stdout: string; stderr: string }>((resolve, reject) => {
			const child = execFile(
				"python3",
				[script],
				{
					timeout: timeoutMs,
					env: { ...process.env, POLISH_DISPLAY: "line", POLISH_REPLACE: "0" },
				},
				(err, stdout, stderr) => {
					if (err) reject(err);
					else resolve({ stdout, stderr });
				},
			);
			child.stdin?.end(
				JSON.stringify({ hook_event_name: "UserPromptSubmit", prompt: text }),
			);
		});

		const parsed = JSON.parse(stdout.trim()) as { systemMessage?: string };
		const msg = parsed.systemMessage?.trim();
		if (!msg) return null;
		const cleaned = msg.replace(/^\[polish\]\s*/i, "").trim();
		if (!cleaned || cleaned === text) return null;
		return { polished: cleaned, modelLabel: "polish.py" };
	} catch {
		return null;
	}
}

async function runPolish(
	text: string,
	ctx: ExtensionContext,
	pinnedModel: string | null,
): Promise<{ polished: string; modelLabel: string } | null> {
	const timeoutMs = parseTimeoutMs();
	const candidates = resolvePolishCandidates(ctx, pinnedModel);

	for (const model of candidates) {
		try {
			const response = await ctx.modelRegistry.complete(
				model,
				{
					systemPrompt: SYSTEM_PROMPT,
					messages: [
						{
							role: "user" as const,
							content: [{ type: "text" as const, text: wrapText(text) }],
							timestamp: Date.now(),
						},
					],
				},
				{
					maxTokens: 1024,
					cacheRetention: "none",
					sessionId: uuidv7(),
					signal: AbortSignal.timeout(timeoutMs),
				},
			);

			if (response.stopReason === "error") continue;

			const raw = response.content
				.filter((part): part is { type: "text"; text: string } => part.type === "text")
				.map((part) => part.text)
				.join("\n");

			const polished = unwrapText(raw);
			if (!polished || polished === text.trim()) return null;
			if (replyReason(text, polished) !== null) return null;
			return { polished, modelLabel: `${model.provider}/${model.id}` };
		} catch {
			// Try next candidate
		}
	}

	return polishWithLegacyScript(text, timeoutMs);
}

export default function (pi: ExtensionAPI) {
	const state: PolishState = {
		enabled: process.env.POLISH_DISABLE !== "1",
		replace: process.env.POLISH_REPLACE === "1",
		displayMode: process.env.POLISH_DISPLAY === "diff" ? "diff" : "line",
		pinnedModel: process.env.POLISH_MODEL?.trim() || null,
	};

	pi.registerEntryRenderer<PolishEntryData>("polish-input", (entry, { expanded, outputPad }, theme) => {
		const data = entry.data;
		if (!data) return undefined;

		const badge = theme.fg("accent", data.replaced ? "[polish -> sent]" : "[polish]");
		const body =
			data.displayMode === "diff"
				? formatWordDiff(data.original, data.polished, (c, t) => theme.fg(c, t))
				: theme.fg("text", data.polished);

		const box = new Box(outputPad, 0, (t) => theme.bg("customMessageBg", t));
		box.addChild(new Text(`${badge} ${body}`, 0, 0));

		if (expanded) {
			box.addChild(new Text(theme.fg("dim", `  original: ${data.original}`), 0, 0));
			box.addChild(new Text(theme.fg("dim", `  model: ${data.modelLabel}`), 0, 0));
		}

		return box;
	});

	pi.on("input", async (event, ctx) => {
		if (event.source === "extension") return { action: "continue" };

		const rawText = event.text;
		if (shouldSkip(rawText, state.enabled) !== null) {
			return { action: "continue" };
		}

		const result = await runPolish(rawText, ctx, state.pinnedModel);
		if (!result) return { action: "continue" };

		pi.appendEntry<PolishEntryData>("polish-input", {
			original: rawText,
			polished: result.polished,
			replaced: state.replace,
			displayMode: state.displayMode,
			modelLabel: result.modelLabel,
			timestamp: Date.now(),
		});

		if (state.replace) {
			return { action: "transform", text: result.polished };
		}
		return { action: "continue" };
	});

	pi.registerCommand("polish", {
		description: "Configure English prompt polishing (status|on|off|replace|display|model|test)",
		handler: async (args, ctx) => {
			const trimmed = args.trim();
			const [sub = "status", ...rest] = trimmed.split(/\s+/);
			const arg = rest.join(" ").trim();

			switch (sub.toLowerCase()) {
				case "on":
					state.enabled = true;
					ctx.ui.notify("polish-input: ON", "info");
					return;
				case "off":
					state.enabled = false;
					ctx.ui.notify("polish-input: OFF", "info");
					return;
				case "replace": {
					if (/^(on|1|true)$/i.test(arg)) state.replace = true;
					else if (/^(off|0|false)$/i.test(arg)) state.replace = false;
					else state.replace = !state.replace;
					ctx.ui.notify(`polish-input replace mode: ${state.replace ? "ON (sends polished text)" : "OFF (display-only)"}`, "info");
					return;
				}
				case "display": {
					if (arg === "line" || arg === "diff") {
						state.displayMode = arg;
						ctx.ui.notify(`polish-input display: ${state.displayMode}`, "info");
					} else {
						ctx.ui.notify("Usage: /polish display line|diff", "warning");
					}
					return;
				}
				case "model": {
					if (!arg || arg === "auto") {
						state.pinnedModel = null;
						const resolved = resolvePolishModel(ctx, null);
						ctx.ui.notify(
							`polish-input model: auto (${resolved ? `${resolved.provider}/${resolved.id}` : findLegacyPolishScript() ? "polish.py fallback" : "none"})`,
							"info",
						);
						return;
					}
					const found = resolveModelBySpec(ctx, arg);
					if (!found) {
						ctx.ui.notify(`Model "${arg}" not found or not authenticated. Use /model to check IDs.`, "warning");
						return;
					}
					state.pinnedModel = `${found.provider}/${found.id}`;
					ctx.ui.notify(`polish-input model pinned to ${state.pinnedModel}`, "info");
					return;
				}
				case "test": {
					if (!arg) {
						ctx.ui.notify("Usage: /polish test <sentence>", "warning");
						return;
					}
					const result = await runPolish(arg, ctx, state.pinnedModel);
					if (!result) {
						ctx.ui.notify("polish-input: no change (or no model available).", "info");
						return;
					}
					pi.appendEntry<PolishEntryData>("polish-input", {
						original: arg,
						polished: result.polished,
						replaced: false,
						displayMode: state.displayMode,
						modelLabel: result.modelLabel,
						timestamp: Date.now(),
					});
					return;
				}
				default: {
					const active = resolvePolishModel(ctx, state.pinnedModel);
					const modelText = active
						? `${active.provider}/${active.id}`
						: findLegacyPolishScript()
							? "polish.py fallback"
							: "none configured";
					ctx.ui.notify(
						[
							`polish-input: ${state.enabled ? "ON" : "OFF"}`,
							`replace: ${state.replace ? "ON" : "OFF (display-only)"}`,
							`display: ${state.displayMode}`,
							`model: ${modelText}${state.pinnedModel ? " (pinned)" : " (auto)"}`,
						].join(" | "),
						"info",
					);
				}
			}
		},
	});
}
