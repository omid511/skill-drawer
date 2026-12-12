import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import { appendFileSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

// Evaluation only. Never install this in the normal extension directory.
const slug = "[a-z0-9][a-z0-9-]*";
const reference = "(?:references?/)?[a-zA-Z0-9_-]+\\.md";
const native = new RegExp(`^skill://${slug}(?:/${reference})?$`);
const bundle = new RegExp(`^${slug}/${slug}/${slug}/(?:SKILL\\.md|${reference})$`);
const root = join(process.env.XDG_STATE_HOME || join(homedir(), ".local/state"), "ig-sync/skill-drawer/drawers/");
const lookup = /^(?:skill-drawer resolve --no-mark-used(?: --hops 0 --max-nodes 1)?|saved-sync graph find --brief) -- (?:'[a-zA-Z0-9 _,.:/+?-]+'|"[a-zA-Z0-9 _,.:/+?-]+"|[a-zA-Z0-9_.-]+)$/;

export function allowed(tool: string, input: Record<string, unknown>, disabled: boolean) {
	if (tool === "read" && typeof input.path === "string" && !input.rev) {
		const path = input.path.replace(/(?::(?:raw|[0-9,+-]+))+$/, "");
		if (native.test(path)) return !(disabled && /^skill:\/\/skill-drawer(?:\/|$)/.test(path));
		return !disabled && path.startsWith(root) && bundle.test(path.slice(root.length));
	}
	return !disabled && tool === "bash" && typeof input.command === "string" && lookup.test(input.command)
		&& Object.entries(input).every(([key, value]) => value == null || ["i", "command", "timeout"].includes(key));
}

export default function retrievalOnly(pi: ExtensionAPI) {
	const audit = process.env.DRAWER_EVAL_AUDIT;
	if (!audit) throw new Error("Use the retrieval-only evaluation launcher");
	const disabled = process.env.DRAWER_EVAL_ARM === "none";
	let calls = 0;
	pi.on("tool_call", (event) => {
		if (++calls > 5 || !allowed(event.toolName, event.input, disabled)) {
			appendFileSync(audit, "blocked\n");
			return { block: true, reason: "Retrieval only. Stop with READY; no task execution." };
		}
		appendFileSync(audit, event.toolName === "read" ? "read\n" : "lookup\n");
	});
	pi.on("before_agent_start", () => {
		writeFileSync(audit, "active\n");
		const notes = process.env.DRAWER_EVAL_ORACLE;
		return { message: { customType: notes ? "skill-drawer-preflight" : "retrieval-guard",
			display: false, content: notes || "Retrieval only. Stop with READY." } };
	});
}
