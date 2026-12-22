"""Tests for the typed Skill Graph and periodic maintenance engine."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

from skill_drawer.drawer import _build_from_scripts, _import_approved, drawer_root, rebuild_indexes
from skill_drawer.graph import SkillGraph, format_resolved_markdown
from skill_drawer.maintain import configure_schedule, maintenance_history, run_maintenance
from skill_drawer.preflight import BODY_TOKENS, INPUT_LIMIT, preflight, render_preflight


def _write_drawer_skill(state: Path, domain: str, subcategory: str, slug: str, *,
                        description: str, body: str, extra_fm: str = "") -> Path:
    d = drawer_root(state) / "drawers" / domain / subcategory / slug
    d.mkdir(parents=True, exist_ok=True)
    fm = (
        f"---\n"
        f"name: {slug}\n"
        f"description: {json.dumps(description)}\n"
        f"domain: {domain}\n"
        f"subcategory: {subcategory}\n"
        f"{extra_fm}"
        f"---\n\n"
    )
    path = d / "SKILL.md"
    path.write_text(fm + body.strip() + "\n", encoding="utf-8")
    return path


class SkillGraphAndMaintainTests(unittest.TestCase):
    def test_bounded_walk_bridges_redirects_conflicts_and_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            state.mkdir()

            _write_drawer_skill(
                state, "agent-ops", "codebase-mapping", "map-codebase",
                description="Use when mapping an unfamiliar codebase. Not for CSS styling.",
                body="# Map Codebase\n\nRun static scan.\n\n## Completion Check\n\n- Verify map JSON exists.",
            )
            _write_drawer_skill(
                state, "backend", "security-auth", "security-audit",
                description="Use when auditing app security boundaries. Not for UI layout.",
                body="# Security Audit\n\nCheck RLS and secrets.\n\n## Completion Check\n\n- Verify zero exposed keys.",
            )
            _write_drawer_skill(
                state, "agent-ops", "verification-testing", "devtools-verify",
                description="Use when verifying frontend browser UI layout and CSS regressions in DevTools. Not for ML training.",
                body="# DevTools Verify\n\nInspect DOM and CSS contrast in Chrome DevTools.\n\n## Completion Check\n\n- Verify layout passes.",
                extra_fm="also_domains: [\"frontend\"]\n",
            )
            _write_drawer_skill(
                state, "frontend", "visual-design", "ui-craft-v1",
                description="Use when designing frontend visual typography and color. Not for backend APIs.",
                body="# UI Craft v1\n\nOld guide.\n\n## Completion Check\n\n- Verify typography.",
            )
            _write_drawer_skill(
                state, "frontend", "visual-design", "ui-craft-v2",
                description="Use when designing frontend visual typography and color. Not for backend APIs.",
                body="# UI Craft v2\n\nNew studio guide.\n\n## Completion Check\n\n- Verify contrast and typography.",
                extra_fm="supersedes: [\"ui-craft-v1\"]\n",
            )
            _write_drawer_skill(
                state, "frontend", "visual-design", "ui-competing",
                description="Use when designing frontend visual typography and color palettes. Not for backend APIs.",
                body="# UI Competing\n\nCompeting aesthetic rules.\n\n## Completion Check\n\n- Verify colors.",
                extra_fm="conflicts_with: [\"ui-craft-v2\"]\n",
            )
            _write_drawer_skill(
                state, "ai-research", "evals", "llm-eval-suite",
                description="Use when running LLM benchmark evaluations. Not for frontend UI.",
                body="# LLM Evals\n\nRun eval suite.\n\n## Completion Check\n\n- Verify accuracy.",
            )

            rebuild_indexes(state)
            with SkillGraph(state) as sg:
                stats = sg.sync()
                self.assertEqual(stats["active_skills"], 7)
                self.assertGreaterEqual(stats["bridges"], 1)

                # Explicit workflow edge: map-codebase precedes security-audit
                sg.add_link("map-codebase", "precedes", "security-audit", reason="Map repo before security audit")

                # 1. Cross-domain bridge: walking domain='frontend' finds devtools-verify (lives in agent-ops)
                fe_walk = sg.walk("browser devtools css", domain="frontend", hops=1)
                self.assertTrue(any(n["slug"] == "devtools-verify" and n["via_bridge"] for n in fe_walk["nodes"]))
                self.assertFalse(any(n["slug"] == "llm-eval-suite" for n in fe_walk["nodes"]))

                # 2. Supersedes redirect: asking for ui-craft-v1 redirects to ui-craft-v2
                redir = sg.walk("ui-craft-v1", hops=0)
                self.assertEqual(redir["nodes"][0]["slug"], "ui-craft-v2")
                self.assertEqual(redir["redirects"][0]["from"], "ui-craft-v1")
                self.assertEqual(redir["redirects"][0]["to"], "ui-craft-v2")

                # 3. Conflict suppression: ui-competing never loads alongside ui-craft-v2
                conf = sg.walk("frontend visual typography color", domain="frontend", hops=1)
                returned_slugs = {n["slug"] for n in conf["nodes"]}
                self.assertFalse({"ui-craft-v2", "ui-competing"}.issubset(returned_slugs))

                # 4. Progressive disclosure: focal gets load_full=True, neighbor stays tier1_pointer_only
                chain = sg.walk("map-codebase", hops=1, token_budget=1800, mark_used=True)
                by_slug = {n["slug"]: n for n in chain["nodes"]}
                self.assertTrue(by_slug["map-codebase"]["load_full"])
                self.assertIn("security-audit", by_slug)
                self.assertFalse(by_slug["security-audit"]["load_full"])
                self.assertEqual(by_slug["security-audit"]["disclosure"], "tier1_pointer_only")

                # Verify use_count incremented on focal skill
                cnt = sg.db.execute("SELECT use_count FROM skills WHERE slug='map-codebase'").fetchone()[0]
                self.assertEqual(cnt, 1)

    def test_periodic_maintenance_optimizes_and_archives_superseded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            state.mkdir()

            # Superseded pair
            _write_drawer_skill(
                state, "agent-ops", "codebase-mapping", "old-mapper",
                description="Use when mapping repos. Not for frontend.",
                body="# Old Mapper\n\nLegacy steps.\n\n## Completion Check\n\n- Done.",
            )
            _write_drawer_skill(
                state, "agent-ops", "codebase-mapping", "new-mapper",
                description="Use when mapping repos incrementally. Not for frontend.",
                body="# New Mapper\n\nFast scan.\n\n## Completion Check\n\n- Verify map.",
                extra_fm="supersedes: [\"old-mapper\"]\n",
            )
            # Bloated skill with Prerequisites + long Examples section
            profiler = _write_drawer_skill(
                state, "backend", "debugging-perf", "bloated-profiler",
                description="Profile backend latency.",
                body=(
                    "# Bloated Profiler\n\n"
                    "## Prerequisites\n\nCheck if Python is installed:\n```bash\nbrew install python3\n```\n\n"
                    "## Examples\n\n" + ("Detailed profiling trace example line.\n" * 60)
                ),
            )
            original = profiler.read_text()

            # Add a watched external directory with 1 new skill
            watch_dir = root / "external-skills"
            (watch_dir / "fresh-tool").mkdir(parents=True)
            (watch_dir / "fresh-tool" / "SKILL.md").write_text(
                "---\nname: fresh-tool\ndescription: Use when testing fresh tool. Not for UI.\n---\n\n# Fresh\n\nVerify output.\n",
                encoding="utf-8",
            )

            # Preview maintenance
            preview = run_maintenance(state, apply=False, watch_dirs=[watch_dir])
            self.assertEqual(preview["mode"], "preview")
            self.assertTrue(Path(preview["digest"]).is_file())
            self.assertEqual(len(preview["pathologies"]["superseded"]), 1)
            self.assertGreaterEqual(len(preview["pathologies"]["bloated"]), 1)
            self.assertEqual(len(preview["watch_arrivals"]), 1)

            # Apply safe maintenance
            applied = run_maintenance(state, apply=True, watch_dirs=[watch_dir], import_new=True)
            self.assertEqual(applied["mode"], "apply")
            actions = {a["action"] for a in applied["actions_applied"]}
            self.assertIn("archive_superseded", actions)
            self.assertIn("optimize", actions)
            self.assertIn("stage_watched", actions)
            arrival, = [task for task in applied["agent_tasks"] if task["kind"] == "staged_arrival"]
            self.assertEqual(arrival["command"], f"skill-drawer review --inspect {arrival['revision']}")
            self.assertEqual(applied["after"]["active_skills"], 2)  # old-mapper archived!
            self.assertLess(applied["after"]["total_tokens"], applied["before"]["total_tokens"])
            compact = profiler.read_text()
            self.assertLess(len(compact), len(original))
            self.assertIn(original.split("## Examples")[0], compact)
            self.assertIn("references/examples.md", compact)
            self.assertEqual((profiler.parent / "references/examples.md").read_text(),
                             original[original.index("## Examples"):])

            # History records both runs
            hist = maintenance_history(state)
            self.assertEqual(len(hist["runs"]), 2)

            # Schedule preview returns valid OS-native schedule without installing
            sched = configure_schedule(state, calendar="Sun *-*-* 03:30:00", watch_dirs=[watch_dir], install=False)
            self.assertFalse(sched["installed"])
            if sched["backend"] == "systemd":
                self.assertIn("OnCalendar=Sun *-*-* 03:30:00", sched["timer_unit"])
                self.assertIn(f"skill-drawer --state {state.resolve()} maintain --apply", sched["service_unit"])
            elif sched["backend"] == "launchd":
                self.assertIn("com.skill-drawer.maintain", sched["plist_xml"])
                self.assertIn(str(state.resolve()), sched["plist_xml"])
            else:
                self.assertEqual(sched["backend"], "schtasks")
                self.assertIn("SkillDrawerMaintain", sched["schtasks_command"])

    def test_upstream_reference_drift_persists_until_reconciled(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            watch = state / "external"
            source = watch / "measure"
            (source / "references").mkdir(parents=True)
            (source / "SKILL.md").write_text("---\nname: measure\ndomain: backend\nsubcategory: performance\n"
                                              "description: Use when measuring latency. Not for CSS.\n---\n\nVerify the trace.\n")
            trace = source / "references/trace.md"
            trace.write_text("Use milliseconds.")
            self.assertEqual(_import_approved(state, [watch], apply=True)["imported"], 1)
            run_maintenance(state, apply=True, watch_dirs=[watch])
            installed = drawer_root(state) / "drawers/backend/performance/measure/references/trace.md"
            self.assertFalse(run_maintenance(state)["watch_arrivals"])
            trace.write_text("Use microseconds.")
            for apply in (True, False):
                result = run_maintenance(state, apply=apply, import_new=True)
                self.assertIn("upstream_modified", {task["kind"] for task in result["agent_tasks"]})
                self.assertEqual(installed.read_text(), "Use milliseconds.")
            installed.write_text(trace.read_text())
            self.assertFalse(run_maintenance(state, apply=True)["watch_arrivals"])

    def test_prefix_and_conflict_do_not_authorize_merging(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            guides = []
            for slug, action in (("export", "Write PNG."), ("export-text", "Write CSV."), ("export-print", "Write PDF.")):
                guides.append(_write_drawer_skill(state, "frontend", "export", slug, body=action,
                                                   description="Use when exporting charts. Not for text editors."))
            result = run_maintenance(state, apply=True, consolidate_sprawl=True)
            self.assertEqual(result["after"]["active_skills"], 3)
            for guide in guides:
                guide.write_text(guide.read_text().replace("Write CSV.", "Write PNG.").replace("Write PDF.", "Write PNG."))
            with SkillGraph(state) as graph:
                graph.sync()
                graph.add_link("export", "conflicts_with", "export-print", reason="Different destinations")
            result = run_maintenance(state, apply=True, consolidate_sprawl=True)
            self.assertEqual(result["pathologies"]["declared_conflicts"], [("export", "export-print")])
            self.assertTrue(all(guide.is_file() for guide in guides))
            self.assertFalse(any("merge " in row.get("command", "") for row in result["agent_tasks"]))

    def test_removed_supersession_does_not_archive_current_guide(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            for slug, meta in (("previous", ""), ("replacement", 'supersedes: ["previous"]\n')):
                guide = _write_drawer_skill(state, "backend", "runtime", slug, body="Verify worker count.",
                                            description="Use when scaling workers. Not for local builds.", extra_fm=meta)
            self.assertTrue(run_maintenance(state)["pathologies"]["superseded"])
            guide.write_text(guide.read_text().replace(meta, ""))
            result = run_maintenance(state, apply=True)
            self.assertEqual(result["after"]["active_skills"], 2)
            self.assertFalse(result["pathologies"]["superseded"])
            guide.write_text(guide.read_text().replace("---\n\n", meta + "---\n\n"))
            with SkillGraph(state) as graph:
                graph.add_link("replacement", "supersedes", "previous", reason="Manual decision")
                graph.sync()
                guide.write_text(guide.read_text().replace(meta, ""))
                graph.sync()
                self.assertEqual(graph.pathologies()["superseded"][0]["reason"], "Manual decision")

    def test_single_call_resolve_and_sprawl_consolidation(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            state.mkdir()

            for slug in ("caveman", "caveman-commit", "caveman-review"):
                _write_drawer_skill(
                    state, "communication", "output-style", slug,
                    description=f"Use when writing terse {slug} output. Not for frontend UI.",
                    body=f"# {slug}\n\nKeep sentences ultra brief.\n\n## Completion Check\n\n- Verify brevity.",
                )
            _write_drawer_skill(
                state, "agent-ops", "codebase-mapping", "map-repo",
                description="Use when mapping a codebase before auditing. Not for CSS styling.",
                body="# Map Repo\n\nScan files statically.\n\n## Completion Check\n\n- Verify map.",
            )
            _write_drawer_skill(
                state, "backend", "security-auth", "sec-check",
                description="Use when running app security checks. Not for UI layout.",
                body="# Sec Check\n\nVerify auth and secrets.\n\n## Completion Check\n\n- Verify zero leaks.",
            )

            rebuild_indexes(state)
            with SkillGraph(state) as sg:
                sg.sync()
                sg.add_link("map-repo", "precedes", "sec-check", reason="Map before security check")
                resolved = sg.resolve("map-repo", hops=1, token_budget=1800)
                self.assertEqual([x["slug"] for x in resolved["loaded"]], ["map-repo"])
                self.assertEqual([x["slug"] for x in resolved["neighbors"]], ["sec-check"])
                md = format_resolved_markdown(resolved)
                self.assertIn("Scan files statically.", md)
                self.assertIn("Skill pointers (not loaded)", md)
                self.assertNotIn("Verify auth and secrets.", md)  # neighbor NOT hydrated!

            # Autonomous sprawl consolidation collapses 3 caveman* skills into 1 + references/
            maint = run_maintenance(state, apply=True, consolidate_sprawl=True)
            self.assertTrue(any(a["action"] == "consolidate_sprawl" and a["target"] == "caveman" for a in maint["actions_applied"]))
            self.assertEqual(maint["after"]["active_skills"], 3)  # caveman + map-repo + sec-check
            parent_md = drawer_root(state) / "drawers/communication/output-style/caveman/SKILL.md"
            self.assertTrue(parent_md.is_file())
            self.assertTrue((parent_md.parent / "references/commit.md").is_file())
            self.assertTrue((parent_md.parent / "references/review.md").is_file())

    def test_accumulation_preserves_budget_and_guards_self_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            state.mkdir()

            # 1. Navigation targets don't block staging a distinct procedure.
            from skill_drawer.drawer import create_skill_from_scripts, export_router_skill, import_skills, optimize_skill
            distinct = [
                ("latency-eval", "measuring p95 token latency across streaming endpoints"),
                ("hallucination-grade", "grading factual faithfulness against source citations"),
                ("retrieval-recall", "computing top-k vector recall and MRR over corpora"),
                ("safety-redteam", "running adversarial jailbreak refusal probes"),
                ("schema-adherence", "checking strict JSON output contract compliance"),
            ]
            for slug_i, trig_i in distinct:
                sc = root / f"{slug_i}.py"
                sc.write_text(f'"""{trig_i}."""\ndef run(): pass\n', encoding="utf-8")
                res = _build_from_scripts(
                    state, slug_i, [sc],
                    use_when=trig_i,
                    domain="ai-research", subcategory="evals",
                )
                self.assertTrue(res["created"])

            sc6 = root / "toxicity-audit.py"
            sc6.write_text('"""scoring toxicity thresholds."""\ndef run(): pass\n', encoding="utf-8")
            staged = create_skill_from_scripts(
                state, "toxicity-audit", [sc6],
                use_when="scoring toxicity thresholds across multilingual completions",
                domain="ai-research", subcategory="evals",
            )
            self.assertFalse(staged["created"])
            self.assertTrue(staged["staged"])

            # 2. Budget-enforced optimizer compresses multi-section bloat below 1200 tokens
            sections = "\n\n".join(
                f"## Detail Section {k}\n\n" + (f"Specific rule {k} explanation line about backend architecture.\n" * 18)
                for k in range(1, 9)
            )
            _write_drawer_skill(
                state, "backend", "api-architecture", "many-small-sections",
                description="Use when designing APIs. Not for frontend.",
                body="# Many Sections\n\n## Workflow\n\n1. Check contract.\n\n" + sections,
            )
            opt = optimize_skill(state, "many-small-sections", apply=True)
            self.assertLessEqual(opt["after_tokens"], 1200)
            self.assertGreaterEqual(opt["after_score"], 90)

            # 3. Router meta-skill is never recursively imported into the drawer
            ext = root / "ext-skills"
            ext.mkdir()
            router = export_router_skill(state)
            (ext / "skill-drawer").symlink_to(Path(router["router_skill"]).parent)
            preview = import_skills(state, [ext])
            self.assertEqual(preview["skipped_existing"], 1)
            unlinked = root / "unlinked-skills" / "skill-drawer"
            unlinked.mkdir(parents=True)
            (unlinked / "SKILL.md").write_bytes(Path(router["router_skill"]).read_bytes())
            imp = import_skills(state, [ext, unlinked.parent], apply=True)
            self.assertEqual(imp["imported"], 0)
            self.assertEqual(imp["staged"], 0)
            self.assertEqual(imp["plan"], [])
            self.assertEqual(imp["skipped_existing"], 1)

    def test_resolve_ignores_weak_and_excluded_skill_triggers(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            for slug, description in (
                ("optical-padding", "Use for pill button icon spacing and optical alignment."),
                ("image-guide", "Use for icon file formats."),
                ("text-layout", "Use for paragraph layout. Not for pill icon spacing."),
                ("command-guide", "Use for launching a tool or grouping tool calls."),
            ):
                _write_drawer_skill(state, "frontend", "ui-engineering", slug,
                                    description=description, body=f"# {slug}\n\nApply the guide.")

            with SkillGraph(state) as sg:
                matches = sg.resolve("pill icon spacing; at most three tool calls", hops=0, mark_used=False)
                self.assertEqual([x["slug"] for x in matches["loaded"]], ["optical-padding"])
                self.assertEqual(matches["neighbors"], [])
                match = sg.resolve("image-guide", hops=0, mark_used=False)
                self.assertEqual([x["slug"] for x in match["loaded"]], ["image-guide"])
                miss = sg.resolve("!!!", mark_used=False)
                self.assertEqual(format_resolved_markdown(miss).strip(),
                                 "No matching saved skills or knowledge.")

                (state / "reviewed.sqlite3").symlink_to("missing.sqlite3")
                warning = io.StringIO()
                with redirect_stderr(warning):
                    partial = sg.resolve("optical-padding", hops=0, mark_used=False)
                self.assertEqual([x["slug"] for x in partial["loaded"]], ["optical-padding"])
                self.assertIn("saved knowledge lookup unavailable", warning.getvalue())

    def test_compare_saved_options_keeps_procedure_but_name_lookup_does_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            _write_drawer_skill(state, "frontend", "ui-engineering", "layout-transitions",
                                description="Compare React animation options for layout transitions.",
                                body="Check motion preferences.", extra_fm='sources: ["local"]\n')
            with SkillGraph(state) as graph:
                graph.sync()
            question = "Which saved React animation library handles layout transitions?"
            self.assertEqual(preflight(state, question)["skills"], [])
            self.assertEqual(preflight(state, question + " Compare the alternatives.")["skills"],
                             ["layout-transitions"])
            topic = "I need videos showing how to use React animation for layout transitions. Which site did I save?"
            self.assertEqual(preflight(state, topic)["skills"], [])
            for prompt in (
                "Compare React animation options and find the saved collection of fonts.",
                "Which saved font library was that? Then compare React animation options.",
                "Compare React animation options. Also find the saved font tool.",
                "Choose layout transitions and tell me which saved tool has free fonts.",
            ):
                with self.subTest(prompt=prompt):
                    self.assertEqual(preflight(state, prompt)["skills"], ["layout-transitions"])

    def test_scoped_examples_keep_shared_checks_and_manual_guide(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            _write_drawer_skill(
                state, "frontend", "ui-engineering", "layout-transitions",
                description="Choose transitions for layout changes.",
                body="Always check focus.\n<!-- when: scroll -->\nCheck reverse scrolling.\n<!-- end -->\n"
                     "<!-- when: button -->\nKeep the hit area still.\n<!-- end -->\nCheck reduced motion.",
                extra_fm='sources: ["local"]\n',
            )
            with SkillGraph(state) as graph:
                graph.sync()
                full = graph.resolve("layout-transitions", hops=0, mark_used=False)["loaded"][0]["body"]
            self.assertIn("reverse scrolling", full)
            self.assertIn("hit area", full)
            notes = preflight(state, "Choose layout transitions for buttons, not scroll effects.")["notes"]
            self.assertIn("check focus", notes)
            self.assertIn("reduced motion", notes)
            self.assertIn("hit area", notes)
            self.assertNotIn("reverse scrolling", notes)

    def test_preflight_hydrates_distinct_tasks_without_expanding_single_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            first = _write_drawer_skill(
                state, "frontend", "ui-engineering", "pill-offset",
                description="Fix optical spacing for pill icons.",
                body="Move the glyph toward the curved cap.", extra_fm='sources: ["reel-one"]\n',
            )
            second = _write_drawer_skill(
                state, "communication", "docs-adrs", "technical-english",
                description="Rewrite service manuals in controlled technical English.",
                body="Use one term for each concept.",
                extra_fm='sources: ["reel-two"]\ntags: ["accessibility-audit"]\n',
            )
            with SkillGraph(state) as graph:
                graph.sync()
            compound = "Fix optical spacing for a pill icon, then rewrite the manual in controlled technical English."
            padding = "The handoff still goes to the same reviewers, and the agreed dates remain unchanged. " * 3
            long_compound = (f"{padding}\nFix optical spacing for a pill icon.\n"
                             f"Rewrite the manual in controlled technical English.\n{padding}")
            for prompt, expected in (
                (compound, {"pill-offset", "technical-english"}),
                ("Fix optical spacing for pill icons and rewrite the manual in controlled technical English.",
                 {"pill-offset", "technical-english"}),
                (long_compound, {"pill-offset", "technical-english"}),
                (padding + "Fix optical spacing for a pill icon." + padding, {"pill-offset"}),
                ((" " * INPUT_LIMIT) + compound, set()),
                ("Fix optical spacing for a pill icon. Keep the text gap unchanged.", {"pill-offset"}),
                ("Fix optical spacing for a pill icon. We might rewrite the manual in technical English later.",
                 {"pill-offset"}),
                ("Run an accessibility audit on the settings dialog.", set()),
            ):
                with self.subTest(prompt=prompt):
                    result = preflight(state, prompt)
                    self.assertEqual(set(result["skills"]), expected)
                    self.assertLessEqual(result["body_tokens"], BODY_TOKENS)
            event = json.dumps({"hookEventName": "PreInvocation", "lastUserInput": long_compound})
            self.assertEqual(json.loads(render_preflight(state, event, "agy-hook")),
                             {"injectSteps": [{"userMessage": preflight(state, long_compound)["notes"]}]})

            for path in (first, second):
                path.write_text(path.read_text() + "Use a separate sentence for each step.\n" * 100)
            with SkillGraph(state) as graph:
                graph.sync()
            self.assertEqual(len(preflight(state, compound)["skills"]), 1)

    def test_preflight_excludes_manual_and_unsourced_skills_before_and_after_redirects(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            for slug, description, metadata in (
                ("manual-luminance", "Calibrate studio luminance.", 'invocation: user\nsources: ["reel-one"]\n'),
                ("unsourced-contrast", "Measure projected contrast.", ""),
                ("legacy-monitor", "Tune broadcast monitors.",
                 'sources: ["reel-two"]\n'),
                ("legacy-projector", "Adjust cinema projectors.",
                 'sources: ["reel-three"]\n'),
            ):
                _write_drawer_skill(state, "frontend", "visual-design", slug,
                                    description=description, body=f"# {slug}", extra_fm=metadata)
            with SkillGraph(state) as graph:
                graph.sync()
                graph.add_link("manual-luminance", "supersedes", "legacy-monitor")
                graph.add_link("unsourced-contrast", "supersedes", "legacy-projector")
                for slug, canonical, prompt in (
                    ("manual-luminance", "manual-luminance", "Calibrate studio luminance"),
                    ("unsourced-contrast", "unsourced-contrast", "Measure projected contrast"),
                    ("legacy-monitor", None, "Tune broadcast monitors"),
                    ("legacy-projector", "unsourced-contrast", "Adjust cinema projectors"),
                ):
                    with self.subTest(slug=slug):
                        automatic = graph.walk(slug, hops=0, curated_only=True)
                        self.assertEqual(automatic["nodes"], [])
                        self.assertEqual(automatic.get("redirects", []), [])
                        self.assertEqual(preflight(state, prompt)["notes"], "")
                        manual = graph.resolve(slug, hops=0, mark_used=False)
                        self.assertEqual([skill["slug"] for skill in manual["loaded"]], [canonical] if canonical else [])
                self.assertEqual(graph.resolve("Calibrate studio luminance")["loaded"], [])

    def test_conditional_specialists_are_not_automatic_dependencies(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            branches = ["leaf: detailed finish", "absent: missing", "manual: restricted",
                        "private: unsourced", "old: replaced", "rival: incompatible"]
            parent = _write_drawer_skill(
                state, "frontend", "visual-design", "studio",
                description="Plan an exhibition.", body="Select the exhibits.",
                extra_fm=f'sources: ["brief"]\nbranches: {json.dumps(branches)}\n',
            )
            for name in ("leaf", "manual", "private", "old", "rival"):
                fm = '' if name == "private" else 'sources: ["handbook"]\n'
                if name == "leaf":
                    fm += 'tags: ["trigger:paper|fabric finishes|samples"]\n'
                if name == "manual":
                    fm += "invocation: user\n"
                _write_drawer_skill(state, "frontend", "ui-engineering", name,
                                    description="Choose paper finishes." if name == "leaf" else name,
                                    body="Compare paper samples.", extra_fm=fm)
            with SkillGraph(state) as graph:
                graph.sync()
                graph.add_link("studio", "conflicts_with", "rival")
                graph.add_link("manual", "supersedes", "old")
                basic = preflight(state, "Plan an exhibition")
                self.assertEqual(basic["skills"], ["studio"])
                self.assertIn("detailed finish: `leaf`", basic["notes"])
                self.assertNotIn("Compare paper samples", basic["notes"])
                direct = graph.resolve("studio", hops=0, max_nodes=1, mark_used=False)
                self.assertEqual(direct["loaded"][0]["branches"], {"leaf": "detailed finish"})
                mixed = preflight(state, "Plan an exhibition with paper finishes")
                self.assertCountEqual(mixed["skills"], ["studio", "leaf"])
                self.assertNotIn("detailed finish", mixed["notes"])
                self.assertEqual(preflight(state, "Choose paper finishes")["skills"], ["leaf"])
                self.assertEqual(preflight(state, "Compare fabric samples")["skills"], ["leaf"])
                self.assertEqual(preflight(state, "Compare fabric and paper")["skills"], [])
                long_brief = "Here is some background. " * 12 + "Plan an exhibition with fabric samples."
                self.assertCountEqual(preflight(state, long_brief)["skills"], ["studio", "leaf"])
                parent.write_text(parent.read_text().replace(json.dumps(branches), "[]"))
                graph.sync()
                self.assertNotIn("`leaf`", preflight(state, "Plan an exhibition")["notes"])

    def test_scoped_triggers_and_revoked_automatic_access(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            guide = _write_drawer_skill(
                state, "ai-research", "research-notes", "scientific-method",
                description="Use for literature review or experiment design. Not for product experiments.",
                body="Check the original paper.",
                extra_fm='sources: ["source"]\ntags: ["trigger:literature review", "trigger:design experiment"]\n',
            )
            with SkillGraph(state) as graph:
                graph.sync()
            for query in ("literature review", "Design two experiments", "scientific-method"):
                self.assertEqual(preflight(state, query)["skills"], ["scientific-method"])
            for query in ("Review my design", "Design a product experiment", "Exclude literature review"):
                self.assertEqual(preflight(state, query)["notes"], "")
            guide.write_text(guide.read_text().replace("sources:", "invocation: user\nsources:"))
            self.assertEqual(preflight(state, "literature review")["notes"], "")

    def test_maintenance_leaves_bundles_intact_and_does_not_restore_archived_skills(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            watch = state / "external"
            for slug in ("studio", "studio-style", "studio-camera"):
                guide = _write_drawer_skill(state, "frontend", "visual-design", slug,
                                             description="Use for studio lighting. Not for CSS.", body="Verify color.")
            reference = guide.parent / "references/lights.md"
            reference.parent.mkdir()
            reference.write_text("Use indirect light.")
            (watch / "studio-camera").mkdir(parents=True)
            run_maintenance(state, apply=True, consolidate_sprawl=True)
            self.assertEqual(reference.read_text(), "Use indirect light.")
            (watch / "studio-camera/SKILL.md").write_text(guide.read_text().replace("studio-camera", "old-studio"))
            self.assertEqual(_import_approved(state, [watch], apply=True)["imported"], 1)
            run_maintenance(state, apply=True, watch_dirs=[watch])
            old = drawer_root(state) / "drawers/frontend/visual-design/old-studio"
            old.rename(state / "archived")
            result = run_maintenance(state, apply=True, import_new=True, watch_dirs=[watch])
            self.assertNotIn("staged_arrival", {task["kind"] for task in result["agent_tasks"]})
            self.assertFalse(old.exists())

    def test_resolve_markdown_lists_bundle_paths_once_without_hiding_later_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            skill = _write_drawer_skill(
                state, "frontend", "visual-design", "projector-calibration",
                description="Calibrate cinema projectors.", body="Open `references/setup.md`.",
                extra_fm='sources: ["manual"]\n',
            )
            references = ["references/setup.md", "references/setup.md.old", "NOTES.md"]
            references += [f"references/modes/mode-{n}.md" for n in range(10)]
            script = "scripts/tools/calibrate.py"
            for name in (*references, script):
                path = skill.parent / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("")

            with SkillGraph(state) as graph:
                graph.sync()
                resolved = graph.resolve("projector-calibration", hops=0, mark_used=False)
            loaded, = resolved["loaded"]
            self.assertCountEqual(loaded["references"], [str(skill.parent / name) for name in references])
            self.assertEqual(loaded["scripts"], [str(skill.parent / script)])
            md = format_resolved_markdown(resolved)
            self.assertEqual(md.count(str(skill.parent)), 1)
            self.assertEqual(md.count("`references/setup.md`"), 1)
            for name in (*references, script):
                self.assertIn(f"`{name}`", md)
            automatic = preflight(state, "Calibrate cinema projectors")["notes"]
            self.assertIn("references/setup.md", automatic)
            self.assertNotIn("mode-9.md", automatic)

    def test_resolve_keeps_only_fitting_bodies_and_marks_actual_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            big_body = "Detailed optical padding instructions.\n" * 60
            _write_drawer_skill(state, "frontend", "ui-engineering", "optical-padding",
                                description="Use for optical padding.", body=big_body)
            small = _write_drawer_skill(state, "frontend", "ui-engineering", "fluid-layout",
                                        description="Use for fluid layout.", body="# Fluid Layout")
            with SkillGraph(state) as sg:
                sg.sync()
                walk = sg.walk("optical-padding", hops=0, token_budget=300, mark_used=True)
                self.assertFalse(walk["nodes"][0]["load_full"])

                fitting = sg.resolve("fluid-layout", hops=0, token_budget=300)
                self.assertEqual([x["slug"] for x in fitting["loaded"]], ["fluid-layout"])
                small.write_text(big_body, encoding="utf-8")
                for slug in ("optical-padding", "fluid-layout"):
                    with self.subTest(slug=slug):
                        result = sg.resolve(slug, hops=0, token_budget=300)
                        self.assertEqual(result["loaded"], [])
                        self.assertEqual(result["budget"]["allocated_full_tokens"], 0)
                        self.assertEqual(result["budget"]["pointer_only_nodes"], 1)
                        md = format_resolved_markdown(result)
                        self.assertIn(f"skill-drawer resolve --no-mark-used -- {slug}", md)
                        self.assertNotIn("Detailed optical padding instructions.", md)
                counts = dict(sg.db.execute("SELECT slug, use_count FROM skills"))
                self.assertEqual(counts, {"optical-padding": 0, "fluid-layout": 1})



if __name__ == "__main__":
    unittest.main()
