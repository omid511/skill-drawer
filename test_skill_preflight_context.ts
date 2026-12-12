import { expect, test } from "bun:test";
import { homedir } from "node:os";
import { join } from "node:path";

// Exercise the installed extension; the user’s home is only known at runtime.

const path = join(homedir(), ".omp/agent/extensions/skill-drawer-preflight.ts");
const { default: loadPreflight } = await import(path);
const user = { role: "user" };
const assistant = { role: "assistant" };
const result = { role: "toolResult" };
const oldNote = { role: "custom", customType: "skill-drawer-preflight", content: "Old lookup" };
const currentNote = { ...oldNote, content: "Current lookup" };
const unrelated = { role: "custom", customType: "another-extension" };
type Message = typeof user | typeof oldNote | typeof unrelated;
let filter: (event: { messages: Message[] }) => { messages: Message[] } | undefined;
loadPreflight({ on(event: string, handler: typeof filter) { if (event === "context") filter = handler; } });

test("leaves previous lookup out of a new, unrelated turn", () => {
	const messages = [user, oldNote, assistant, unrelated, user];
	expect(filter({ messages })?.messages).toEqual([user, assistant, unrelated, user]);
	expect(messages[1]).toBe(oldNote);
});

test("keeps the active lookup through tool follow-ups", () => {
	const messages = [user, oldNote, assistant, user, currentNote, assistant, result];
	expect(filter({ messages })?.messages).toEqual([user, assistant, user, currentNote, assistant, result]);
	expect(filter({ messages: [user, currentNote, assistant, result] })).toBeUndefined();
});

test("drops orphaned lookup after a context reset", () => {
	expect(filter({ messages: [oldNote, unrelated] })?.messages).toEqual([unrelated]);
});
