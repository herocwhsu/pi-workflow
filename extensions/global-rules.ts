/**
 * Global Rules Auto-Loader Extension for Pi
 *
 * Automatically injects `<pi-workflow>/templates/AGENTS.md` into the system prompt
 * via `systemPromptOptions.sections` (prompt-cache friendly) whenever the host does
 * NOT already provide its own global rules file in `~/.pi/agent/`
 * (`AGENTS.override.md`, `AGENTS.md`, `AGENTS.MD`, `CLAUDE.md`, or `CLAUDE.MD`).
 *
 * This lets any fresh host get your engineering rules from `pi install git:...`
 * alone, with zero manual symlinks and zero duplication when a local file exists.
 *
 * Set `PI_WORKFLOW_DISABLE_RULES=1` to opt out.
 */

import * as fs from "node:fs";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import { type ExtensionAPI, getAgentDir } from "@earendil-works/pi-coding-agent";

const GLOBAL_RULE_FILENAMES = [
	"AGENTS.override.md",
	"AGENTS.md",
	"AGENTS.MD",
	"CLAUDE.md",
	"CLAUDE.MD",
] as const;

function hasUserGlobalRules(agentDir: string): boolean {
	return GLOBAL_RULE_FILENAMES.some((name) => fs.existsSync(path.join(agentDir, name)));
}

function loadBundledRules(): string | null {
	const rulesPath = path.resolve(
		path.dirname(fileURLToPath(import.meta.url)),
		"..",
		"templates",
		"AGENTS.md",
	);
	try {
		const content = fs.readFileSync(rulesPath, "utf-8").trim();
		return content || null;
	} catch {
		return null;
	}
}

export default function (pi: ExtensionAPI) {
	const bundledRules = loadBundledRules();

	pi.on("before_agent_start", (event) => {
		if (process.env.PI_WORKFLOW_DISABLE_RULES === "1") return;
		if (!bundledRules) return;

		const agentDir = path.resolve(getAgentDir());
		if (hasUserGlobalRules(agentDir)) return;

		// Extra safety: skip if a context file from agentDir is already loaded
		const alreadyLoaded = event.systemPromptOptions.contextFiles.some((f) =>
			path.resolve(f.path).startsWith(`${agentDir}${path.sep}`),
		);
		if (alreadyLoaded) return;

		event.systemPromptOptions.sections["pi-workflow-rules"] = bundledRules;
	});
}
