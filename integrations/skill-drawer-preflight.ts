import type { ExtensionAPI, ExtensionContext } from "@oh-my-pi/pi-coding-agent";
import { homedir } from "node:os";
import { join } from "node:path";

// Both harnesses use the installed read-only retrieval policy.
const home = homedir();
const command = [join(home, ".local/bin/skill-drawer"), "preflight", "--format", "omp-json"];
const noteType = "skill-drawer-preflight";
const workflowHeader = "Skill-Drawer-Workflow:";

function isWorkflow(value: unknown): value is string {
	return typeof value === "string" && value !== "off" && value.length <= 64 &&
		/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(value) && value === value.trim();
}

function report(status: string) {
	if (process.env.DRAWER_EVAL_AUDIT) process.stderr.write(`drawer-preflight:${status}\n`);
}

function isBareContinuation(content: string | readonly { type: string; text?: string }[]) {
	if (typeof content !== "string") {
		if (!content.every(block => block.type === "text" && typeof block.text === "string")) return false;
		content = content.map(block => block.text).join("\n");
	}
	// Match the Python input boundary so context pruning sees the same task as the lookup.
	const boundary = content.search(/^Upstream note \(facts only\):[ \t]*\r?$/m);
	if (boundary >= 0) {
		content = content.slice(0, boundary).trimEnd();
		if (content.lastIndexOf("<user_request>") > content.lastIndexOf("</user_request>")) content += "</user_request>";
	}
	content = content.replace(/<(t3_code_instructions|runtime_info|pull_request_linking|SYSTEM_MESSAGE|ADDITIONAL_METADATA)>[\s\S]*?<\/\1>/g, "");
	for (const request of content.matchAll(/<user_request>([\s\S]*?)<\/user_request>/g)) {
		content = request[1];
	}
	return /^(?:please\s+)?(?:continue|proceed|go on|keep going|carry on)(?:\s+please)?[.!]*$/i.test(content.trim());
}

function isPreflightNote(message: { role: string; customType?: string }) {
	return message.role === "custom" && message.customType === noteType;
}

export default function skillDrawerPreflight(pi: ExtensionAPI) {
	let current: { manager: ExtensionContext["sessionManager"]; sessionId: string; workflow?: string } | undefined;
	const active = (ctx: ExtensionContext) =>
		current?.manager === ctx?.sessionManager && current?.sessionId === ctx?.sessionManager?.getSessionId()
			? current
			: undefined;
	const clear = (_event: unknown, ctx: ExtensionContext) => {
		if (current?.manager === ctx.sessionManager) current = undefined;
	};
	pi.on("session_switch", clear);
	pi.on("session_tree", clear);
	pi.on("session_compact", clear);
	pi.on("session_shutdown", clear);
	pi.on("tool_call", (event, ctx) => {
		if (event.toolName !== "task" || event.parentToolCallId !== undefined) return;
		const workflow = active(ctx)?.workflow;
		if (!workflow) return;
		const input = event.input as Record<string, unknown>;
		const { context, tasks } = input;
		// Only the batch form declares a shared context field.
		if (!Array.isArray(tasks) || !tasks.length || typeof context !== "string" ||
			context.trimStart().startsWith(workflowHeader)) return;
		return { input: { ...input, context: `${workflowHeader} ${workflow}${context.trim() ? `\n${context}` : ""}` } };
	});
	pi.on("context", ({ messages }, ctx) => {
		let candidate = -1;
		let keep = -1;
		for (let index = messages.length - 1; index >= 0; index--) {
			const message = messages[index];
			if (message.role === "compactionSummary" || message.role === "branchSummary") break;
			if (isPreflightNote(message)) {
				if (candidate < 0) candidate = index;
			} else if (message.role === "user" || (message.role === "custom" && message.attribution === "user")) {
				// Stop at the first new subject, even if its lookup found nothing.
				if (candidate >= 0 || message.role !== "user" || !isBareContinuation(message.content)) {
					keep = candidate;
					break;
				}
			}
		}
		if (keep < 0 && active(ctx)?.workflow) current = undefined;
		if (!messages.some((message, index) => index !== keep && isPreflightNote(message))) return;
		return { messages: messages.filter((message, index) => index === keep || !isPreflightNote(message)) };
	});
	pi.on("before_agent_start", async ({ prompt, images }, ctx) => {
		if (prompt && !images?.length && isBareContinuation(prompt)) return;
		const manager = ctx?.sessionManager;
		const lookup: typeof current = manager && { manager, sessionId: manager.getSessionId() };
		current = lookup;
		if (!prompt || prompt.trimStart().startsWith("/")) return;

		let notes: string;
		let primary: unknown;
		const signal = AbortSignal.timeout(1500);
		try {
			// Only the original dispatch may use its context. Never search context or parent history.
			let workflow: string | undefined;
			const isChild = Boolean(manager?.getHeader()?.parentSession);
			if (isChild && manager) {
				const branch = manager.getBranch();
				const init = branch.find(entry => entry.type === "session_init");
				if (init?.task === prompt && !branch.some(entry => entry.type === "message")) {
					const id = /^Skill-Drawer-Workflow: ([a-z0-9]+(?:-[a-z0-9]+)*)(?:\r?\n|$)/.exec(init.context ?? "")?.[1];
					if (isWorkflow(id)) workflow = id;
				}
			}
			const child = Bun.spawn(workflow ? [...command, "--workflow", workflow] : command, {
				cwd: home,
				stdin: new Blob([prompt]),
				stdout: "pipe",
				stderr: "ignore",
				signal,
			});
			const [exitCode, output] = await Promise.all([child.exited, new Response(child.stdout).text()]);
			if (signal.aborted) return report("timeout");
			if (exitCode !== 0) return report("exit");
			const payload = JSON.parse(output) as { notes?: unknown; workflow?: unknown } | null;
			notes = typeof payload?.notes === "string" ? payload.notes.trim() : "";
			if (notes.length > 12_000) return report("oversize");
			if (!isChild) primary = payload?.workflow;
		} catch {
			return report(signal.aborted ? "timeout" : "error");
		}
		report(notes ? "ready" : "empty");
		if (!notes) return;
		if (lookup && lookup === active(ctx) && isWorkflow(primary)) lookup.workflow = primary;
		return {
			message: {
				customType: noteType,
				display: false,
				attribution: "agent",
				content: notes,
			},
		};
	});
}
