/**
 * Source-Agnostic Work Context Extension for Pi (`/work`)
 *
 * Tracks the active work item (`work_id`, `work_source`) and workflow `phase`
 * regardless of where a task originates (Slack, Jira, GitHub, Linear, git branch,
 * or ad-hoc).
 *
 * - Emits `workflow:work_changed` on Pi's event bus so `langfuse-trace.ts` tags every
 *   trace uniformly (`work:<id>`, `source:<src>`, `phase:<phase>`).
 * - Syncs `PI_WORK_ID`, `PI_WORK_SOURCE`, and `PI_WORK_PHASE` so child subagents and
 *   Phase 2 external hosts (Slack bots / NanoClaw / cron) correlate automatically.
 * - Zero ceremony when unused: falls back cleanly to env vars or current git branch,
 *   and auto-tracks phase whenever `/intake`, `/plan`, `/tdd`, or `/review` is run.
 *
 * Commands:
 *   /work [status | <ref-or-url> | phase <intake|plan|tdd|review|adhoc> | clear]
 */

import { execSync } from "node:child_process";
import * as path from "node:path";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { WORKFLOW_EVENTS, type WorkContextEvent, type WorkflowPhase, type WorkSource } from "./workflow-events.ts";

const VALID_PHASES: ReadonlySet<string> = new Set(["intake", "plan", "tdd", "review", "adhoc"]);
const VALID_SOURCES: ReadonlySet<string> = new Set(["jira", "slack", "github", "linear", "git", "manual"]);

interface PersistedWorkState {
	workId?: string;
	workSource?: WorkSource;
	phase?: WorkflowPhase;
	explicit?: boolean;
	cleared?: boolean;
}

export function parseWorkRef(raw: string): { workId: string; workSource: WorkSource } {
	const trimmed = raw.trim();

	// Slack archive URL: https://<workspace>.slack.com/archives/<CHANNEL>/p<TS>
	const slackUrl = trimmed.match(/slack\.com\/archives\/([A-Z0-9]+)(?:\/p(\d+))?/i);
	if (slackUrl) {
		const id = slackUrl[2] ? `slack:${slackUrl[1]}/${slackUrl[2]}` : `slack:${slackUrl[1]}`;
		return { workId: id, workSource: "slack" };
	}

	// GitHub issue/PR URL: https://github.com/<owner>/<repo>/(issues|pull)/<num>
	const ghUrl = trimmed.match(/github\.com\/[^/]+\/([^/]+)\/(?:issues|pull)\/(\d+)/i);
	if (ghUrl) {
		return { workId: `${ghUrl[1]}#${ghUrl[2]}`, workSource: "github" };
	}

	// Explicit prefixes: slack:..., jira:..., github:..., gh:..., gh#..., linear:...
	const prefixMatch = trimmed.match(/^(slack|jira|github|gh|linear|git|manual)[:#](.+)$/i);
	if (prefixMatch) {
		const pfx = prefixMatch[1].toLowerCase();
		const rest = prefixMatch[2].trim();
		if (pfx === "gh" || pfx === "github") {
			const clean = rest.replace(/^#/, "");
			return { workId: `gh#${clean}`, workSource: "github" };
		}
		if (pfx === "slack") {
			return { workId: `slack:${rest}`, workSource: "slack" };
		}
		return { workId: rest, workSource: pfx as WorkSource };
	}

	// Jira-style key (e.g. RS-128, VOR-4201)
	if (/^[A-Z][A-Z0-9]{1,9}-\d+$/.test(trimmed)) {
		return { workId: trimmed, workSource: "jira" };
	}

	// Compact GitHub shorthand: #412
	if (/^#\d+$/.test(trimmed)) {
		return { workId: `gh${trimmed}`, workSource: "github" };
	}

	return { workId: trimmed, workSource: "manual" };
}

function tryDetectExplicitRef(token: string): { workId: string; workSource: WorkSource } | null {
	const parsed = parseWorkRef(token);
	return parsed.workSource !== "manual" ? parsed : null;
}

function detectGitBranch(cwd: string): string | null {
	try {
		const branch = execSync("git rev-parse --abbrev-ref HEAD", {
			cwd,
			encoding: "utf-8",
			timeout: 1500,
			stdio: ["ignore", "pipe", "ignore"],
		}).trim();
		if (!branch || branch === "HEAD") return null;
		return branch;
	} catch {
		return null;
	}
}

function defaultWorkFromEnvOrGit(cwd: string): WorkContextEvent {
	const envId = process.env.PI_WORK_ID?.trim();
	const envSourceRaw = process.env.PI_WORK_SOURCE?.trim().toLowerCase();
	const envPhaseRaw = process.env.PI_WORK_PHASE?.trim().toLowerCase();
	const phase: WorkflowPhase = envPhaseRaw && VALID_PHASES.has(envPhaseRaw) ? (envPhaseRaw as WorkflowPhase) : "adhoc";

	if (envId) {
		const inferred = parseWorkRef(envId);
		const workSource: WorkSource =
			envSourceRaw && VALID_SOURCES.has(envSourceRaw) ? (envSourceRaw as WorkSource) : inferred.workSource;
		return { workId: inferred.workId, workSource, phase, explicit: true };
	}

	const branch = detectGitBranch(cwd);
	if (branch) {
		return { workId: branch, workSource: "git", phase, explicit: false };
	}

	return {
		workId: path.basename(cwd) || "workspace",
		workSource: "manual",
		phase,
		explicit: false,
	};
}

export default function (pi: ExtensionAPI) {
	let current: WorkContextEvent = {
		workId: "workspace",
		workSource: "manual",
		phase: "adhoc",
		explicit: false,
	};

	const syncEnvAndEmit = (ctx: ExtensionContext) => {
		if (current.explicit) {
			process.env.PI_WORK_ID = current.workId;
			process.env.PI_WORK_SOURCE = current.workSource;
		} else {
			delete process.env.PI_WORK_ID;
			delete process.env.PI_WORK_SOURCE;
		}
		if (current.phase !== "adhoc") {
			process.env.PI_WORK_PHASE = current.phase;
		} else {
			delete process.env.PI_WORK_PHASE;
		}

		pi.events.emit(WORKFLOW_EVENTS.WORK_CHANGED, { ...current });

		if (!ctx.hasUI) return;
		if (current.explicit || current.phase !== "adhoc") {
			const phasePart = current.phase !== "adhoc" ? ` · ${current.phase}` : "";
			ctx.ui.setStatus("work-context", ctx.ui.theme.fg("accent", `[${current.workId}${phasePart}]`));
		} else {
			ctx.ui.setStatus("work-context", undefined);
		}
	};

	const persist = () => {
		pi.appendEntry<PersistedWorkState>("workflow-work", {
			workId: current.workId,
			workSource: current.workSource,
			phase: current.phase,
			explicit: current.explicit,
		});
	};

	const restore = (ctx: ExtensionContext) => {
		current = defaultWorkFromEnvOrGit(ctx.cwd);
		const branch = ctx.sessionManager.getBranch();
		for (let i = branch.length - 1; i >= 0; i--) {
			const entry = branch[i];
			if (entry.type === "custom" && entry.customType === "workflow-work") {
				const data = entry.data as PersistedWorkState | undefined;
				if (data && !data.cleared && data.workId && data.workSource) {
					current = {
						workId: data.workId,
						workSource: data.workSource,
						phase: data.phase && VALID_PHASES.has(data.phase) ? data.phase : "adhoc",
						explicit: Boolean(data.explicit),
					};
				}
				break;
			}
		}
		syncEnvAndEmit(ctx);
	};

	pi.on("session_start", (_event, ctx) => {
		restore(ctx);
	});

	pi.on("session_tree", (_event, ctx) => {
		restore(ctx);
	});

	pi.on("input", (event, ctx) => {
		if (event.source === "extension") return { action: "continue" };
		const trimmed = event.text.trim();
		const phaseCmd = trimmed.match(/^\/(intake|plan|tdd|review)(?:\s+(.*))?$/i);
		if (!phaseCmd) return { action: "continue" };

		const nextPhase = phaseCmd[1].toLowerCase() as WorkflowPhase;
		const rest = (phaseCmd[2] ?? "").trim();
		let changed = current.phase !== nextPhase;
		current.phase = nextPhase;

		// On `/intake <ref>` with no explicit `/work` yet, auto-adopt recognizable refs (Jira/Slack/GitHub)
		if (nextPhase === "intake" && !current.explicit && rest) {
			const firstToken = rest.split(/\s+/)[0] ?? "";
			const detected = tryDetectExplicitRef(firstToken);
			if (detected) {
				current.workId = detected.workId;
				current.workSource = detected.workSource;
				current.explicit = true;
				changed = true;
			}
		}

		if (changed) {
			persist();
			syncEnvAndEmit(ctx);
		}
		return { action: "continue" };
	});

	pi.registerCommand("work", {
		description: "Set source-agnostic work context (Slack/Jira/GitHub/branch) & phase: /work [status|<ref>|phase <p>|clear]",
		handler: async (args, ctx) => {
			const trimmed = args.trim();
			if (!trimmed || /^status$/i.test(trimmed)) {
				ctx.ui.notify(
					`work: ${current.workId} | source: ${current.workSource}${current.explicit ? "" : " (auto)"} | phase: ${current.phase}`,
					"info",
				);
				return;
			}

			if (/^(clear|off|reset)$/i.test(trimmed)) {
				current = defaultWorkFromEnvOrGit(ctx.cwd);
				current.phase = "adhoc";
				current.explicit = false;
				pi.appendEntry<PersistedWorkState>("workflow-work", { cleared: true });
				syncEnvAndEmit(ctx);
				ctx.ui.notify(`Cleared explicit work context (auto: ${current.workId} [${current.workSource}]).`, "info");
				return;
			}

			const phaseMatch = trimmed.match(/^phase\s+(\S+)$/i);
			if (phaseMatch) {
				const candidate = phaseMatch[1].toLowerCase();
				if (!VALID_PHASES.has(candidate)) {
					ctx.ui.notify("Valid phases: intake, plan, tdd, review, adhoc", "warning");
					return;
				}
				current.phase = candidate as WorkflowPhase;
				persist();
				syncEnvAndEmit(ctx);
				ctx.ui.notify(`Work phase set to ${current.phase} (${current.workId}).`, "info");
				return;
			}

			const parsed = parseWorkRef(trimmed);
			current = {
				workId: parsed.workId,
				workSource: parsed.workSource,
				phase: current.phase,
				explicit: true,
			};
			persist();
			syncEnvAndEmit(ctx);
			ctx.ui.notify(`Work context set: ${current.workId} [${current.workSource}] (phase: ${current.phase})`, "info");
		},
	});
}
