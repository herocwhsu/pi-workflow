/**
 * Shared inter-extension event contracts for `pi-workflow`.
 * Imported by extensions — not registered as an extension itself.
 */

export type WorkSource = "jira" | "slack" | "github" | "linear" | "git" | "manual";
export type WorkflowPhase = "intake" | "plan" | "tdd" | "review" | "adhoc";

export interface WorkContextEvent {
	workId: string;
	workSource: WorkSource;
	phase: WorkflowPhase;
	explicit: boolean;
}

export interface GateResultEvent {
	/** Short score metric name, e.g. "harness_verify", "shell_syntax", "loop_verify". */
	gate: string;
	passed: boolean;
	exitCode?: number;
	command?: string;
	detail?: string;
}

export const WORKFLOW_EVENTS = {
	WORK_CHANGED: "workflow:work_changed",
	GATE_RESULT: "workflow:gate_result",
} as const;
