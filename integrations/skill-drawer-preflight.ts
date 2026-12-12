import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import { homedir } from "node:os";
import { join } from "node:path";

// Both harnesses use the installed read-only retrieval policy.
const home = homedir();
const command = [join(home, ".local/bin/skill-drawer"), "preflight"];
const noteType = "skill-drawer-preflight";

export default function skillDrawerPreflight(pi: ExtensionAPI) {
	pi.on("context", ({ messages }) => {
		const lastUser = messages.findLastIndex(message => message.role === "user");
		const boundary = lastUser < 0 ? messages.length : lastUser;
		if (!messages.some((message, index) =>
			index < boundary && message.role === "custom" && message.customType === noteType)) return;
		return { messages: messages.filter((message, index) =>
			index >= boundary || message.role !== "custom" || message.customType !== noteType) };
	});
	pi.on("before_agent_start", async ({ prompt }) => {
		if (!prompt) return;

		let notes: string;
		try {
			const child = Bun.spawn(command, {
				cwd: home,
				stdin: new Blob([prompt]),
				stdout: "pipe",
				stderr: "ignore",
				signal: AbortSignal.timeout(1500),
			});
			const [exitCode, output] = await Promise.all([child.exited, new Response(child.stdout).text()]);
			if (exitCode !== 0 || output.length > 12_000) return;
			notes = output.trim();
		} catch {
			return; // Retrieval is optional; missing or slow local state must not block a turn.
		}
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
