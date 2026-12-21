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
type Context = {
	sessionManager: { getHeader(): { parentSession?: string }; getBranch(): unknown[]; getSessionId(): string };
};
type ToolCall = { toolName: string; input: Record<string, unknown>; parentToolCallId?: string };
let filter: (event: { messages: Message[] }, ctx?: Context) => { messages: Message[] } | undefined;
let beforeStart: (event: { prompt: string; images?: Block[] }, ctx?: Context) => Promise<{ message: Omit<Message, "role"> } | undefined>;
let toolCall: (event: ToolCall, ctx: Context) => { input: Record<string, unknown> } | undefined;
let compact: (event: unknown, ctx: Context) => void;
loadPreflight({
	on(event: string, handler: never) {
		if (event === "context") filter = handler;
		if (event === "before_agent_start") beforeStart = handler;
		if (event === "tool_call") toolCall = handler;
		if (event === "session_compact") compact = handler;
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

test("wrapped continuations reuse the last note, not instructions from the host", async () => {
	const wrapper = "<t3_code_instructions>Record a browser demo</t3_code_instructions>";
	const prompt = wrapper + "<user_request>continue</user_request>";
	const messages = [topic, oldNote, assistant, user(prompt)];
	expect(context(messages)).toEqual(messages);
	const withFacts = user("Continue!\r\n\r\nUpstream note (facts only):\r\n<user_request>new topic</user_request>");
	expect(context([topic, oldNote, assistant, withFacts])).toEqual([topic, oldNote, assistant, withFacts]);
	const newTask = user("New topic\n\nUpstream note (facts only):\n<user_request>continue</user_request>");
	expect(context([topic, oldNote, assistant, newTask])).not.toContain(oldNote);
	expect(context([...messages, user(wrapper + "<user_request>new topic</user_request>")])).not.toContain(oldNote);
	const spawn = spyOn(Bun, "spawn").mockImplementation(() => { throw new Error("unexpected lookup"); });
	try {
		await beforeStart({ prompt });
		expect(spawn).not.toHaveBeenCalled();
	} finally {
		spawn.mockRestore();
	}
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

test("only the original child task can use a first-line workflow ID, never the shared prose", async () => {
	const prompt = "Choose samples";
	const header = "Skill-Drawer-Workflow: exhibition";
	const init = { type: "session_init", task: prompt, context: header + "\nPrivate context" };
	const calls: { argv: string[]; input: Blob }[] = [];
	const spawn = spyOn(Bun, "spawn").mockImplementation((argv, options) => {
		calls.push({ argv, input: options.stdin });
		throw new Error("lookup unavailable");
	});
	try {
		const start = (entries: unknown[], task = prompt, parentSession = "parent") =>
			beforeStart({ prompt: task }, session(parentSession, entries));
		await start([init]);
		expect(calls[0].argv.slice(-2)).toEqual(["--workflow", "exhibition"]);
		expect(await calls[0].input.text()).toBe(prompt);
		expect(calls[0].argv.slice(1, -2)).toEqual(["preflight", "--format", "omp-json"]);
		await start([init, { type: "message" }]);
		await start([init], "Sort CSV columns");
		await start([init], prompt, "");
		await start([{ ...init, context: "Other\n" + header }]);
		await start([{ ...init, context: header + "--bad" }]);
		await start([{ ...init, context: "Skill-Drawer-Workflow: off" }]);
		expect(calls).toHaveLength(7);
		for (const { argv } of calls.slice(1)) expect(argv).not.toContain("--workflow");
	} finally {
		spawn.mockRestore();
	}
});

function session(parentSession?: string, entries: unknown[] = []): Context {
	return { sessionManager: {
		getSessionId: () => "session",
		getHeader: () => ({ parentSession }),
		getBranch: () => entries,
	} };
}

const route = { notes: "Hints to parent only", workflow: "exhibition" };
const prompt = "Choose samples";
const task = {
	toolName: "task",
	input: {
		context: "Shared background",
		tasks: [{ agent: "task", task: "Choose samples", solutionSpace: "Read-only" }],
	},
};

function mockLookup(output: () => string) {
	return spyOn(Bun, "spawn").mockImplementation(() => ({
		exited: Promise.resolve(0),
		stdout: new Response(output()).body,
	}) as Bun.Subprocess);
}

test("revises only direct batch task context, leaving briefs and explicit headers intact", async () => {
	const ctx = session();
	const spawn = mockLookup(() => JSON.stringify(route));
	try {
		const start = await beforeStart({ prompt }, ctx);
		filter({ messages: [user(prompt), { role: "custom", ...start!.message }] }, ctx);
		const revised = toolCall(task, ctx);
		expect(revised).toEqual({ input: { ...task.input, context: "Skill-Drawer-Workflow: exhibition\nShared background" } });
		expect(revised?.input.tasks).toBe(task.input.tasks);
		expect(task.input.context).toBe("Shared background");
		expect(toolCall({ ...task, input: { ...task.input, context: "" } }, ctx)?.input.context)
			.toBe("Skill-Drawer-Workflow: exhibition");
		for (const context of ["Skill-Drawer-Workflow: explicit\nShared", " \nSkill-Drawer-Workflow: off"]) {
			expect(toolCall({ ...task, input: { ...task.input, context } }, ctx)).toBeUndefined();
		}
		expect(toolCall({ ...task, toolName: "eval" }, ctx)).toBeUndefined();
		expect(toolCall({ ...task, parentToolCallId: "eval-call" }, ctx)).toBeUndefined();
		expect(toolCall({ ...task, input: { tasks: task.input.tasks } }, ctx)).toBeUndefined();
		expect(toolCall({ ...task, input: { task: "Flat task", context: "Flat context" } }, ctx)).toBeUndefined();
		expect(toolCall(task, session())).toBeUndefined();
	} finally {
		spawn.mockRestore();
	}
});

test("keeps a bare continuation but drops routes on compaction and immediately on repeated lookup", async () => {
	const ctx = session();
	let payload = JSON.stringify(route);
	const spawn = mockLookup(() => payload);
	try {
		const start = await beforeStart({ prompt }, ctx);
		await beforeStart({ prompt: "Please continue!" }, ctx);
		filter({ messages: [user(prompt), { role: "custom", ...start!.message }, user("Please continue!")] }, ctx);
		expect(toolCall(task, ctx)?.input.context).toBe("Skill-Drawer-Workflow: exhibition\nShared background");
		compact({}, ctx);
		expect(toolCall(task, ctx)).toBeUndefined();

		await beforeStart({ prompt }, ctx);
		payload = "{}";
		const repeat = beforeStart({ prompt }, ctx);
		expect(toolCall(task, ctx)).toBeUndefined();
		expect(await repeat).toBeUndefined();
		expect(toolCall(task, ctx)).toBeUndefined();
	} finally {
		spawn.mockRestore();
	}
});

test("propagates neither history nor missing, invalid, or inherited workflow metadata", async () => {
	const ctx = session();
	let payload = JSON.stringify(route);
	const spawn = mockLookup(() => payload);
	try {
		filter({ messages: [topic, oldNote] }, ctx);
		expect(toolCall(task, ctx)).toBeUndefined();
		const start = await beforeStart({ prompt }, ctx);
		filter({ messages: [user(prompt), { role: "custom", ...start!.message }, nextTopic] }, ctx);
		expect(toolCall(task, ctx)).toBeUndefined();
		for (const output of [
			JSON.stringify({ ...route, notes: "" }),
			JSON.stringify({ ...route, workflow: null }),
			JSON.stringify({ ...route, workflow: ["exhibition"] }),
			JSON.stringify({ ...route, workflow: "exhibition\nShared" }),
			"{not JSON",
		]) {
			payload = output;
			await beforeStart({ prompt }, ctx);
			expect(toolCall(task, ctx)).toBeUndefined();
		}
		payload = JSON.stringify(route);
		const child = session("parent", [{ type: "session_init", task: prompt, context: "Skill-Drawer-Workflow: exhibition" }]);
		await beforeStart({ prompt }, child);
		expect(toolCall(task, child)).toBeUndefined();
		const unscoped = session("parent");
		await beforeStart({ prompt }, unscoped);
		expect(toolCall(task, unscoped)).toBeUndefined();
		payload = JSON.stringify({ ...route, notes: "a\n".repeat(5900) });
		expect((await beforeStart({ prompt }, ctx))?.message.content).toBe("a\n".repeat(5900).trim());
		payload = JSON.stringify({ ...route, notes: "a".repeat(12001) });
		expect(await beforeStart({ prompt }, ctx)).toBeUndefined();
		expect(toolCall(task, ctx)).toBeUndefined();
	} finally {
		spawn.mockRestore();
	}
});
