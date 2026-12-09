/**
 * Langfuse Tracing & Evaluation Extension for Pi
 *
 * Zero-dependency HTTP exporter speaking Langfuse's `/api/public/ingestion` API
 * (compatible with BOTH local Langfuse v2 containers and remote Langfuse v3 servers
 * such as https://langfuse.firstdigital.top).
 *
 * Config resolution (live-reloadable via `/langfuse reload`):
 *   1. Environment variables: LANGFUSE_HOST (or LANGFUSE_BASE_URL),
 *      LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY, LANGFUSE_CAPTURE
 *   2. Fallback file: `~/.pi/agent/langfuse.env` (created by `scripts/langfuse-up.sh`)
 *
 * Captures:
 *   - Root traces (`agent_start` -> `agent_settled`) with `skill_name`, `model`, `task_type`,
 *     and cumulative token/cache totals matching `langsmith-metrics/sync.py`.
 *   - Per-turn LLM generations (`turn_start` -> `message_end`) with `input`, `output`,
 *     `cache_read_input_tokens`, `cache_creation_input_tokens`, and cost.
 *   - Tool execution spans (`tool_execution_start` -> `tool_execution_end`).
 *   - Nested subagent correlation via `PI_LANGFUSE_TRACE_ID` env inheritance.
 *   - Fail-open: telemetry errors never block or break Pi turns.
 *
 * Commands:
 *   /langfuse [status | on | off | ping | reload | capture metadata|sanitized|full | score <name> <0..1> [comment]]
 */

import { randomUUID } from "node:crypto";
import * as fs from "node:fs";
import * as path from "node:path";
import type { AssistantMessage } from "@earendil-works/pi-ai";
import { type ExtensionAPI, type ExtensionContext, getAgentDir } from "@earendil-works/pi-coding-agent";
import { type GateResultEvent, WORKFLOW_EVENTS, type WorkContextEvent } from "./workflow-events.ts";

type CaptureMode = "metadata" | "sanitized" | "full";

interface LangfuseConfig {
	host: string;
	publicKey: string;
	secretKey: string;
	capture: CaptureMode;
	source: "env" | "file" | "none";
}

interface IngestionEvent {
	id: string;
	type: string;
	timestamp: string;
	body: Record<string, unknown>;
}

interface ActiveRun {
	traceId: string;
	parentObservationId?: string;
	isChildSubagent: boolean;
	subagentSpanId?: string;
	prevEnvTraceId?: string;
	prevEnvParentSpanId?: string;
	startedAt: string;
	turnStartedAt?: string;
	skillName: string;
	taskType: string;
	promptText: string;
	lastAssistantText: string;
	lastModel: string;
	lastProvider: string;
	hasError: boolean;
	totalInput: number;
	totalOutput: number;
	totalCacheRead: number;
	totalCacheWrite: number;
	totalCost: number;
	turns: number;
	toolStarts: Map<string, { startedAt: string; toolName: string; args: unknown }>;
}

const MAX_CHARS = 8000;
const FLUSH_TIMEOUT_MS = 5000;

const SECRET_PATTERNS: readonly RegExp[] = [
	/\b(?:sk|pk)-lf-[A-Za-z0-9_-]{8,}\b/g,
	/\bsk-(?:ant|proj|live|test)?-[A-Za-z0-9_-]{16,}\b/g,
	/\bgh[pousr]_[A-Za-z0-9]{20,}\b/g,
	/\bxox[baprs]-[A-Za-z0-9-]{10,}\b/g,
	/(Authorization\s*:\s*(?:Bearer|Basic)\s+)[^\s"']+/gi,
	/\b([A-Z0-9_]*(?:API_KEY|SECRET_KEY|ACCESS_TOKEN|PASSWORD|SECRET)\s*=\s*)[^\s"'`]+/gi,
];

function redactText(text: string): string {
	let out = text;
	for (const re of SECRET_PATTERNS) {
		out = out.replace(re, (_match, ...args) => {
			// When a regex has a capture group, args[0] is the captured prefix string;
			// otherwise args[0] is the numeric match offset.
			const prefix = typeof args[0] === "string" ? args[0] : "";
			return `${prefix}<REDACTED>`;
		});
	}
	return out;
}

function clipText(text: string, maxChars = MAX_CHARS): string {
	if (text.length <= maxChars) return text;
	return `${text.slice(0, maxChars)}\n...[truncated ${text.length - maxChars} chars]`;
}

function formatPayload(value: unknown, capture: CaptureMode): unknown {
	if (value === undefined || value === null) return undefined;
	if (capture === "metadata") {
		if (typeof value === "string") return { length: value.length };
		try {
			const serialized = JSON.stringify(value);
			return { bytes: serialized.length };
		} catch {
			return { type: typeof value };
		}
	}

	let text: string;
	if (typeof value === "string") {
		text = value;
	} else {
		try {
			text = JSON.stringify(value);
		} catch {
			text = String(value);
		}
	}
	const clipped = clipText(text);
	return capture === "sanitized" ? redactText(clipped) : clipped;
}

function parseEnvFile(filePath: string): Record<string, string> {
	const result: Record<string, string> = {};
	if (!fs.existsSync(filePath)) return result;
	try {
		const raw = fs.readFileSync(filePath, "utf-8");
		for (const line of raw.split("\n")) {
			const trimmed = line.trim();
			if (!trimmed || trimmed.startsWith("#")) continue;
			const eq = trimmed.indexOf("=");
			if (eq <= 0) continue;
			const key = trimmed.slice(0, eq).trim();
			let val = trimmed.slice(eq + 1).trim();
			if ((val.startsWith('"') && val.endsWith('"')) || (val.startsWith("'") && val.endsWith("'"))) {
				val = val.slice(1, -1);
			}
			result[key] = val;
		}
	} catch {
		// Fail open
	}
	return result;
}

function parseCaptureMode(raw: string | undefined): CaptureMode {
	const v = raw?.trim().toLowerCase();
	if (v === "metadata" || v === "sanitized" || v === "full") return v;
	return "sanitized";
}

function loadConfig(): LangfuseConfig {
	const envFile = path.join(getAgentDir(), "langfuse.env");
	const fileVars = parseEnvFile(envFile);

	const envHost = process.env.LANGFUSE_HOST?.trim() || process.env.LANGFUSE_BASE_URL?.trim();
	const envPk = process.env.LANGFUSE_PUBLIC_KEY?.trim();
	const envSk = process.env.LANGFUSE_SECRET_KEY?.trim();

	const hasEnvCreds = Boolean(envPk && envSk);
	const host = (envHost || fileVars.LANGFUSE_HOST || fileVars.LANGFUSE_BASE_URL || "http://localhost:3000").replace(
		/\/+$/,
		"",
	);
	const publicKey = hasEnvCreds ? envPk! : (fileVars.LANGFUSE_PUBLIC_KEY || "");
	const secretKey = hasEnvCreds ? envSk! : (fileVars.LANGFUSE_SECRET_KEY || "");
	const capture = parseCaptureMode(process.env.LANGFUSE_CAPTURE || fileVars.LANGFUSE_CAPTURE);

	const validKeys = publicKey.startsWith("pk-lf-") && secretKey.startsWith("sk-lf-");
	return {
		host,
		publicKey: validKeys ? publicKey : "",
		secretKey: validKeys ? secretKey : "",
		capture,
		source: validKeys ? (hasEnvCreds ? "env" : "file") : "none",
	};
}

function inferSkillAndTask(promptText: string, cwd: string): { skillName: string; taskType: string } {
	const trimmed = promptText.trim();
	const skillCmd = trimmed.match(/^\/skill:([a-z0-9._-]+)/i);
	if (skillCmd) return { skillName: skillCmd[1].toLowerCase(), taskType: "skill" };

	const slashCmd = trimmed.match(/^\/([a-z0-9._-]+)/i);
	if (slashCmd) return { skillName: slashCmd[1].toLowerCase(), taskType: "workflow" };

	if (process.env.PI_LANGFUSE_AGENT_NAME) {
		return { skillName: `subagent:${process.env.PI_LANGFUSE_AGENT_NAME}`, taskType: "subagent" };
	}

	return { skillName: `pi:${path.basename(cwd) || "session"}`, taskType: "interactive" };
}

function extractAssistantText(msg: AssistantMessage): string {
	const textParts: string[] = [];
	const toolCalls: string[] = [];
	for (const part of msg.content) {
		if (part.type === "text" && part.text.trim()) {
			textParts.push(part.text);
		} else if (part.type === "toolCall") {
			toolCalls.push(part.name);
		}
	}
	let out = textParts.join("\n").trim();
	if (toolCalls.length > 0) {
		const suffix = `[tool_calls: ${toolCalls.join(", ")}]`;
		out = out ? `${out}\n${suffix}` : suffix;
	}
	return out;
}

export default function (pi: ExtensionAPI) {
	let config = loadConfig();
	let enabled = process.env.LANGFUSE_DISABLE !== "1";
	let captureOverride: CaptureMode | null = null;
	let queue: IngestionEvent[] = [];
	let activeRun: ActiveRun | null = null;
	let workCtx: WorkContextEvent | null = null;
	let pendingPrompt = "";
	let lastTraceId: string | null = null;
	let sentCount = 0;
	let scoredCount = 0;
	let failedCount = 0;
	let lastError: string | null = null;

	const resolveWork = (): { workId?: string; workSource?: string; phase: string } => {
		const workId = workCtx?.workId ?? process.env.PI_WORK_ID?.trim();
		const workSource = workCtx?.workSource ?? process.env.PI_WORK_SOURCE?.trim();
		const phase = workCtx?.phase ?? process.env.PI_WORK_PHASE?.trim() ?? "adhoc";
		return { ...(workId ? { workId } : {}), ...(workSource ? { workSource } : {}), phase };
	};

	const buildTags = (project: string, skillName: string): string[] => {
		const work = resolveWork();
		const tags = ["pi", `project:${project}`, `skill:${skillName}`, `phase:${work.phase}`];
		if (work.workId) tags.push(`work:${work.workId}`);
		if (work.workSource) tags.push(`source:${work.workSource}`);
		return tags;
	};

	const currentCapture = (): CaptureMode => captureOverride ?? config.capture;
	const isReady = (): boolean => enabled && Boolean(config.publicKey && config.secretKey);

	const authHeader = (): string =>
		`Basic ${Buffer.from(`${config.publicKey}:${config.secretKey}`).toString("base64")}`;

	const enqueue = (type: string, body: Record<string, unknown>, timestamp = new Date().toISOString()) => {
		if (!isReady()) return;
		queue.push({
			id: randomUUID(),
			type,
			timestamp,
			body,
		});
	};

	const flush = async (): Promise<boolean> => {
		if (!isReady() || queue.length === 0) return true;
		const batch = queue;
		queue = [];

		try {
			const res = await fetch(`${config.host}/api/public/ingestion`, {
				method: "POST",
				headers: {
					"Content-Type": "application/json",
					Authorization: authHeader(),
				},
				body: JSON.stringify({ batch }),
				signal: AbortSignal.timeout(FLUSH_TIMEOUT_MS),
			});
			if (res.ok) {
				sentCount += batch.length;
				lastError = null;
				return true;
			}
			failedCount += batch.length;
			lastError = `HTTP ${res.status} ${res.statusText}`;
			return false;
		} catch (err) {
			failedCount += batch.length;
			lastError = err instanceof Error ? err.message : String(err);
			return false;
		}
	};

	pi.events.on(WORKFLOW_EVENTS.WORK_CHANGED, (data) => {
		const payload = data as WorkContextEvent | undefined;
		if (payload && typeof payload.workId === "string") {
			workCtx = { ...payload };
		}
	});

	pi.events.on(WORKFLOW_EVENTS.GATE_RESULT, (data) => {
		const ev = data as GateResultEvent | undefined;
		if (!ev || !ev.gate) return;
		const traceId = activeRun?.traceId ?? lastTraceId;
		if (!traceId || !isReady()) return;

		const commentParts: string[] = [];
		if (ev.command) commentParts.push(`cmd=${ev.command}`);
		if (ev.exitCode !== undefined) commentParts.push(`exit=${ev.exitCode}`);
		if (ev.detail) commentParts.push(redactText(clipText(ev.detail, 400)));

		enqueue("score-create", {
			id: randomUUID(),
			traceId,
			name: ev.gate,
			value: ev.passed ? 1 : 0,
			...(commentParts.length > 0 ? { comment: commentParts.join(" | ") } : {}),
		});
		scoredCount += 1;

		// Flush immediately when triggered outside an active run (e.g. manual `/gates run`)
		if (!activeRun) {
			void flush();
		}
	});

	pi.on("input", (event) => {
		if (event.source !== "extension") {
			pendingPrompt = event.text;
		}
		return { action: "continue" };
	});

	pi.on("agent_start", (_event, ctx) => {
		if (!isReady()) return;

		const now = new Date().toISOString();
		const parentTraceId = process.env.PI_LANGFUSE_TRACE_ID?.trim();
		const parentSpanId = process.env.PI_LANGFUSE_PARENT_SPAN_ID?.trim();
		const isChildSubagent = Boolean(parentTraceId);
		const traceId = parentTraceId || randomUUID();
		const subagentSpanId = isChildSubagent ? randomUUID() : undefined;

		const promptText = pendingPrompt;
		pendingPrompt = "";
		const { skillName, taskType } = inferSkillAndTask(promptText, ctx.cwd);
		const modelStr = ctx.model ? `${ctx.model.provider}/${ctx.model.id}` : "";
		const project = path.basename(ctx.cwd) || "workspace";

		activeRun = {
			traceId,
			parentObservationId: subagentSpanId ?? parentSpanId,
			isChildSubagent,
			subagentSpanId,
			prevEnvTraceId: process.env.PI_LANGFUSE_TRACE_ID,
			prevEnvParentSpanId: process.env.PI_LANGFUSE_PARENT_SPAN_ID,
			startedAt: now,
			skillName,
			taskType,
			promptText,
			lastAssistantText: "",
			lastModel: modelStr,
			lastProvider: ctx.model?.provider ?? "",
			hasError: false,
			totalInput: 0,
			totalOutput: 0,
			totalCacheRead: 0,
			totalCacheWrite: 0,
			totalCost: 0,
			turns: 0,
			toolStarts: new Map(),
		};

		lastTraceId = traceId;

		// Propagate trace context to any child `subagent` Pi processes spawned during this run
		process.env.PI_LANGFUSE_TRACE_ID = traceId;
		if (subagentSpanId) {
			process.env.PI_LANGFUSE_PARENT_SPAN_ID = subagentSpanId;
		}

		const work = resolveWork();
		if (isChildSubagent && subagentSpanId) {
			enqueue(
				"span-create",
				{
					id: subagentSpanId,
					traceId,
					...(parentSpanId ? { parentObservationId: parentSpanId } : {}),
					name: skillName,
					startTime: now,
					input: formatPayload(promptText, currentCapture()),
					metadata: {
						skill_name: skillName,
						task_type: taskType,
						model: modelStr,
						project,
						cwd: ctx.cwd,
						...(work.workId ? { work_id: work.workId } : {}),
						...(work.workSource ? { work_source: work.workSource } : {}),
						phase: work.phase,
					},
				},
				now,
			);
		} else {
			enqueue(
				"trace-create",
				{
					id: traceId,
					timestamp: now,
					name: skillName,
					sessionId: ctx.sessionManager.getSessionId(),
					tags: buildTags(project, skillName),
					input: formatPayload(promptText, currentCapture()),
					metadata: {
						skill_name: skillName,
						task_type: taskType,
						model: modelStr,
						provider: ctx.model?.provider ?? "",
						project,
						cwd: ctx.cwd,
						...(work.workId ? { work_id: work.workId } : {}),
						...(work.workSource ? { work_source: work.workSource } : {}),
						phase: work.phase,
					},
				},
				now,
			);
		}
	});

	pi.on("turn_start", () => {
		if (!activeRun) return;
		activeRun.turnStartedAt = new Date().toISOString();
	});

	pi.on("message_end", (event) => {
		if (!activeRun || event.message.role !== "assistant") return;
		const msg = event.message as AssistantMessage;
		const now = new Date().toISOString();
		const modelStr = msg.provider ? `${msg.provider}/${msg.model}` : msg.model;
		const assistantText = extractAssistantText(msg);

		const inputTok = msg.usage?.input ?? 0;
		const outputTok = msg.usage?.output ?? 0;
		const cacheRead = msg.usage?.cacheRead ?? 0;
		const cacheWrite = msg.usage?.cacheWrite ?? 0;
		const totalTok = msg.usage?.totalTokens ?? inputTok + outputTok + cacheRead + cacheWrite;
		const costTotal = msg.usage?.cost?.total ?? 0;

		activeRun.turns += 1;
		activeRun.lastModel = modelStr;
		activeRun.lastProvider = msg.provider ?? activeRun.lastProvider;
		if (assistantText) activeRun.lastAssistantText = assistantText;
		if (msg.stopReason === "error") activeRun.hasError = true;
		activeRun.totalInput += inputTok;
		activeRun.totalOutput += outputTok;
		activeRun.totalCacheRead += cacheRead;
		activeRun.totalCacheWrite += cacheWrite;
		activeRun.totalCost += costTotal;

		enqueue(
			"generation-create",
			{
				id: randomUUID(),
				traceId: activeRun.traceId,
				...(activeRun.parentObservationId ? { parentObservationId: activeRun.parentObservationId } : {}),
				name: `${activeRun.skillName}:turn-${activeRun.turns}`,
				model: modelStr,
				startTime: activeRun.turnStartedAt ?? now,
				endTime: now,
				output: formatPayload(assistantText, currentCapture()),
				level: msg.stopReason === "error" ? "ERROR" : "DEFAULT",
				...(msg.errorMessage ? { statusMessage: clipText(msg.errorMessage, 500) } : {}),
				usage: {
					input: inputTok,
					output: outputTok,
					total: totalTok,
					unit: "TOKENS",
					...(costTotal > 0 ? { totalCost: costTotal } : {}),
				},
				usageDetails: {
					input: inputTok,
					output: outputTok,
					cache_read_input_tokens: cacheRead,
					cache_creation_input_tokens: cacheWrite,
					total: totalTok,
				},
				metadata: {
					skill_name: activeRun.skillName,
					task_type: activeRun.taskType,
					provider: msg.provider,
					stopReason: msg.stopReason,
					cache_read: cacheRead,
					cache_creation: cacheWrite,
				},
			},
			now,
		);
	});

	pi.on("tool_execution_start", (event) => {
		if (!activeRun) return;
		activeRun.toolStarts.set(event.toolCallId, {
			startedAt: new Date().toISOString(),
			toolName: event.toolName,
			args: event.args,
		});
	});

	pi.on("tool_execution_end", (event) => {
		if (!activeRun) return;
		const now = new Date().toISOString();
		const started = activeRun.toolStarts.get(event.toolCallId);
		activeRun.toolStarts.delete(event.toolCallId);

		enqueue(
			"span-create",
			{
				id: randomUUID(),
				traceId: activeRun.traceId,
				...(activeRun.parentObservationId ? { parentObservationId: activeRun.parentObservationId } : {}),
				name: `tool:${event.toolName}`,
				startTime: started?.startedAt ?? now,
				endTime: now,
				level: event.isError ? "ERROR" : "DEFAULT",
				input: formatPayload(started?.args, currentCapture()),
				output: formatPayload(event.result, currentCapture()),
				metadata: {
					toolName: event.toolName,
					toolCallId: event.toolCallId,
					isError: event.isError,
					...(event.durationMs !== undefined ? { durationMs: event.durationMs } : {}),
				},
			},
			now,
		);
	});

	pi.on("agent_settled", async (event, ctx) => {
		const run = activeRun;
		if (!run) return;
		activeRun = null;

		// Restore env so sibling/subsequent runs don't inherit a finished trace ID
		if (run.prevEnvTraceId === undefined) delete process.env.PI_LANGFUSE_TRACE_ID;
		else process.env.PI_LANGFUSE_TRACE_ID = run.prevEnvTraceId;
		if (run.prevEnvParentSpanId === undefined) delete process.env.PI_LANGFUSE_PARENT_SPAN_ID;
		else process.env.PI_LANGFUSE_PARENT_SPAN_ID = run.prevEnvParentSpanId;

		const now = new Date().toISOString();
		const project = path.basename(ctx.cwd) || "workspace";

		const work = resolveWork();
		if (run.isChildSubagent && run.subagentSpanId) {
			enqueue(
				"span-update",
				{
					id: run.subagentSpanId,
					traceId: run.traceId,
					endTime: now,
					output: formatPayload(run.lastAssistantText, currentCapture()),
					level: run.hasError || event.aborted ? "ERROR" : "DEFAULT",
					metadata: {
						skill_name: run.skillName,
						model: run.lastModel,
						turns: run.turns,
						aborted: event.aborted,
						error: run.hasError,
						cache_read: run.totalCacheRead,
						cache_creation: run.totalCacheWrite,
						...(work.workId ? { work_id: work.workId } : {}),
						...(work.workSource ? { work_source: work.workSource } : {}),
						phase: work.phase,
					},
				},
				now,
			);
		} else {
			enqueue(
				"trace-create",
				{
					id: run.traceId,
					timestamp: run.startedAt,
					name: run.skillName,
					sessionId: ctx.sessionManager.getSessionId(),
					tags: buildTags(project, run.skillName),
					output: formatPayload(run.lastAssistantText, currentCapture()),
					metadata: {
						skill_name: run.skillName,
						task_type: run.taskType,
						model: run.lastModel,
						provider: run.lastProvider,
						project,
						cwd: ctx.cwd,
						turns: run.turns,
						aborted: event.aborted,
						error: run.hasError,
						input_tokens: run.totalInput,
						output_tokens: run.totalOutput,
						cache_read: run.totalCacheRead,
						cache_creation: run.totalCacheWrite,
						cost_usd: run.totalCost,
						...(work.workId ? { work_id: work.workId } : {}),
						...(work.workSource ? { work_source: work.workSource } : {}),
						phase: work.phase,
					},
				},
				now,
			);
		}

		await flush();
	});

	pi.on("session_shutdown", async () => {
		await flush();
	});

	pi.registerCommand("langfuse", {
		description: "Manage Langfuse tracing (status|on|off|ping|reload|capture|score)",
		handler: async (args, ctx: ExtensionContext) => {
			const trimmed = args.trim();
			const [sub = "status", ...rest] = trimmed.split(/\s+/);

			switch (sub.toLowerCase()) {
				case "on":
					enabled = true;
					ctx.ui.notify("Langfuse tracing: ON", "info");
					return;
				case "off":
					enabled = false;
					ctx.ui.notify("Langfuse tracing: OFF", "info");
					return;
				case "reload":
					config = loadConfig();
					ctx.ui.notify(
						`Langfuse reloaded: host=${config.host} | auth=${config.source} | capture=${currentCapture()}`,
						config.source === "none" ? "warning" : "info",
					);
					return;
				case "capture": {
					const mode = rest[0]?.toLowerCase();
					if (mode === "metadata" || mode === "sanitized" || mode === "full") {
						captureOverride = mode;
						ctx.ui.notify(`Langfuse capture mode: ${mode}`, "info");
					} else {
						ctx.ui.notify("Usage: /langfuse capture metadata|sanitized|full", "warning");
					}
					return;
				}
				case "ping": {
					config = loadConfig();
					try {
						const healthRes = await fetch(`${config.host}/api/public/health`, {
							signal: AbortSignal.timeout(FLUSH_TIMEOUT_MS),
						});
						const healthText = await healthRes.text();
						if (!config.publicKey || !config.secretKey) {
							ctx.ui.notify(
								`Langfuse health (${config.host}): HTTP ${healthRes.status} ${healthText.slice(0, 120)} | auth: not configured`,
								"warning",
							);
							return;
						}
						const projRes = await fetch(`${config.host}/api/public/projects`, {
							headers: { Authorization: authHeader() },
							signal: AbortSignal.timeout(FLUSH_TIMEOUT_MS),
						});
						ctx.ui.notify(
							`Langfuse ping (${config.host}): health=${healthRes.status} | auth=${projRes.status} (${projRes.ok ? "OK" : projRes.statusText})`,
							projRes.ok ? "info" : "warning",
						);
					} catch (err) {
						ctx.ui.notify(
							`Langfuse unreachable (${config.host}): ${err instanceof Error ? err.message : String(err)}`,
							"error",
						);
					}
					return;
				}
				case "score": {
					const [name, rawValue, ...commentParts] = rest;
					const value = Number(rawValue);
					if (!name || !Number.isFinite(value)) {
						ctx.ui.notify("Usage: /langfuse score <name> <number> [comment]", "warning");
						return;
					}
					if (!lastTraceId) {
						ctx.ui.notify("No trace recorded yet in this session.", "warning");
						return;
					}
					if (!isReady()) {
						ctx.ui.notify("Langfuse is not configured or disabled.", "warning");
						return;
					}
					enqueue("score-create", {
						id: randomUUID(),
						traceId: lastTraceId,
						name,
						value,
						...(commentParts.length > 0 ? { comment: commentParts.join(" ") } : {}),
					});
					const ok = await flush();
					ctx.ui.notify(
						ok
							? `Logged score ${name}=${value} on trace ${lastTraceId.slice(0, 8)}...`
							: `Failed to log score: ${lastError}`,
						ok ? "info" : "error",
					);
					return;
				}
				default: {
					const work = resolveWork();
					const parts = [
						`langfuse: ${isReady() ? "ACTIVE" : enabled ? "UNCONFIGURED" : "OFF"}`,
						`host: ${config.host}`,
						`source: ${config.source}`,
						`capture: ${currentCapture()}`,
						`sent: ${sentCount}`,
					];
					if (scoredCount > 0) parts.push(`autoScores: ${scoredCount}`);
					if (work.workId) parts.push(`work: ${work.workId} (${work.phase})`);
					if (failedCount > 0) parts.push(`failed: ${failedCount}`);
					if (lastTraceId) parts.push(`lastTrace: ${lastTraceId.slice(0, 8)}...`);
					if (lastError) parts.push(`lastErr: ${lastError}`);
					ctx.ui.notify(parts.join(" | "), isReady() ? "info" : "warning");
				}
			}
		},
	});
}
