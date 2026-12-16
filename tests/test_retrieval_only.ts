import { expect, test } from "bun:test";
import { allowed } from "../integrations/retrieval-only";

test("only guide reads and literal read-only lookups are allowed", () => {
	for (const path of ["skill://impeccable", "skill://research-engine/references/design.md:1-10"]) {
		expect(allowed("read", { path }, false)).toBe(true);
	}
	for (const path of ["https://example.org", "skill://foo/../secret", "skill://foo/scripts/test.py", "project.py"]) {
		expect(allowed("read", { path }, false)).toBe(false);
	}
	const query = "skill-drawer resolve --no-mark-used --hops 0 --max-nodes 1 -- 'literature review'";
	expect(allowed("bash", { command: query }, false)).toBe(true);
	expect(allowed("bash", { command: query }, true)).toBe(false);
	expect(allowed("bash", { command: query, env: { PATH: "." } }, false)).toBe(false);
	for (const command of ["touch file", `${query}; ls`, `${query}\nls`, query.replace("review", "$(ls)"), "skill-drawer maintain --apply"]) {
		expect(allowed("bash", { command }, false)).toBe(false);
	}
	expect(allowed("write", { path: "skill://foo" }, false)).toBe(false);
});
