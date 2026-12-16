import { expect, spyOn, test } from "bun:test";
import loadPreflight from "../integrations/skill-drawer-preflight";

type Block = { type: "text"; text: string } | { type: "image"; data: string; mimeType: string };
const user = (content: string | Block[]) => ({ role: "user", content });
const topic = user("Find the deployment checklist");
const nextTopic = user("Find a backup strategy");
const assistant = { role: "assistant" };
const result = { role: "toolResult" };
const oldNote = { role: "custom", customType: "skill-drawer-preflight", content: "Old lookup" };
const currentNote = { ...oldNote, content: "Current lookup" };
const unrelated = { role: "custom", customType: "another-extension" };
type Message = { role: string; content?: string | Block[]; customType?: string; attribution?: string };
let filter: (event: { messages: Message[] }) => { messages: Message[] } | undefined;
let beforeStart: (event: { prompt: string; images?: Block[] }) => Promise<unknown>;
loadPreflight({
	on(event: string, handler: never) {
		if (event === "context") filter = handler;
		if (event === "before_agent_start") beforeStart = handler;
	},
} as Parameters<typeof loadPreflight>[0]);

function context(messages: Message[]) {
	return filter({ messages })?.messages ?? messages;
}

test("leaves previous lookup out of a new, unrelated turn", () => {
	const messages = [topic, oldNote, assistant, unrelated, nextTopic];
	expect(context(messages)).toEqual([topic, assistant, unrelated, nextTopic]);
	expect(messages[1]).toBe(oldNote);
});

test("keeps the active lookup through tool follow-ups", () => {
	const messages = [topic, oldNote, assistant, nextTopic, currentNote, assistant, result];
	expect(context(messages)).toEqual([topic, assistant, nextTopic, currentNote, assistant, result]);
	expect(context([nextTopic, currentNote, assistant, result])).toEqual([nextTopic, currentNote, assistant, result]);
});

test("drops orphaned lookup after a context reset", () => {
	const continued = user("continue");
	const reset = { role: "compactionSummary" };
	expect(context([oldNote, unrelated, continued])).toEqual([unrelated, continued]);
	expect(context([topic, oldNote, reset, continued])).toEqual([topic, reset, continued]);
});

test("reuses only the most recent lookup across consecutive bare continuations", () => {
	const goOn = user([{ type: "text", text: " Please " }, { type: "text", text: "go on." }]);
	const keepGoing = user("keep going!");
	const messages = [topic, oldNote, nextTopic, currentNote, assistant, goOn, unrelated, assistant, keepGoing];
	expect(context(messages)).toEqual([topic, nextTopic, currentNote, assistant, goOn, unrelated, assistant, keepGoing]);
});

test("does not pass through a subject change, slash command, or attachment", () => {
	const continued = user("proceed");
	for (const boundary of [
		user("continue with the backup strategy"),
		user("/skill:backup"),
		{ role: "custom", customType: "skill-prompt", attribution: "user", content: "Back up the database" },
		user([{ type: "text", text: "continue" }, { type: "image", mimeType: "image/png", data: "" }]),
	]) {
		expect(context([topic, oldNote, boundary, assistant, continued])).toEqual([topic, boundary, assistant, continued]);
	}
});

test("prefers a fresh note over stale notes and does not duplicate it", () => {
	const continued = user("continue");
	const messages = [topic, oldNote, assistant, continued, oldNote, currentNote, result];
	expect(context(messages)).toEqual([topic, assistant, continued, currentNote, result]);
});

test("skips spawning on bare continuations and slash commands, not on a new subject", async () => {
	const spawn = spyOn(Bun, "spawn").mockImplementation(() => { throw new Error("lookup unavailable"); });
	try {
		for (const prompt of ["continue", "Proceed.", "GO ON!", "keep going", "/skill:backup"]) await beforeStart({ prompt });
		expect(spawn).not.toHaveBeenCalled();
		await beforeStart({ prompt: "continue with the backup strategy" });
		expect(spawn).toHaveBeenCalledTimes(1);
	} finally {
		spawn.mockRestore();
	}
});
