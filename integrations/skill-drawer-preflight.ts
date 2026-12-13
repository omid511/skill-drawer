import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import { homedir } from "node:os";
import { join } from "node:path";

// Both harnesses use the installed read-only retrieval policy.
const home = homedir();
const command = [join(home, ".local/bin/skill-drawer"), "preflight"];
const noteType = "skill-drawer-preflight";

function report(status: string) {
	if (process.env.DRAWER_EVAL_AUDIT) process.stderr.write(`drawer-preflight:${status}\n`);
}

function isBareContinuation(content: string | readonly { type: string; text?: string }[]) {
	if (typeof content !== "string") {
		if (!content.every(block => block.type === "text" && typeof block.text === "string")) return false;
		content = content.map(block => block.text).join("\n");
	}
	return /^(?:please\s+)?(?:continue|proceed|go on|keep going|carry on)(?:\s+please)?[.!]*$/i.test(content.trim());
}

function isPreflightNote(message: { role: string; customType?: string }) {
	return message.role === "custom" && message.customType === noteType;
}

export default function skillDrawerPreflight(pi: ExtensionAPI) {
	pi.on("context", ({ messages }) => {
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
		if (!messages.some((message, index) => index !== keep && isPreflightNote(message))) return;
		return { messages: messages.filter((message, index) => index === keep || !isPreflightNote(message)) };
	});
	pi.on("before_agent_start", async ({ prompt, images }) => {
		if (!prompt || prompt.trimStart().startsWith("/") || (!images?.length && isBareContinuation(prompt))) return;

		let notes: string;
		const signal = AbortSignal.timeout(1500);
		try {
			const child = Bun.spawn(command, {
				cwd: home,
				stdin: new Blob([prompt]),
				stdout: "pipe",
				stderr: "ignore",
				signal,
			});
			const [exitCode, output] = await Promise.all([child.exited, new Response(child.stdout).text()]);
			if (signal.aborted) return report("timeout");
			if (exitCode !== 0) return report("exit");
			if (output.length > 12_000) return report("oversize");
			notes = output.trim();
		} catch {
			return report(signal.aborted ? "timeout" : "error");
		}
		report(notes ? "ready" : "empty");
		if (!notes) return;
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
