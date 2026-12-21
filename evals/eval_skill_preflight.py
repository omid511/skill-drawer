"""Score the saved corpus, then optionally compare OMP with/without preflight."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Set
from pathlib import Path
from time import monotonic

from skill_drawer.drawer import drawer_root
from skill_drawer.graph import SkillGraph
from skill_drawer.preflight import BODY_TOKENS, MAX_SKILLS, OUTPUT_CHARS, preflight


def emit(row: dict) -> None:
    print(json.dumps(row, ensure_ascii=False), flush=True)


def prompt(case: dict) -> str:
    return case.get("prefix", "") * case.get("repeat", 0) + case["prompt"]


def expected_skills(case: dict) -> set[str]:
    return set(case.get("skills", [case["skill"]] if case.get("skill") else []))


def score(case: dict, result: dict, skills: Set[str], labels: set[str]) -> dict:
    required_skills = expected_skills(case)
    expected_knowledge = set(case.get("knowledge", []))
    actual_knowledge = set(result["knowledge"])
    absent = sorted((required_skills - skills) | (expected_knowledge - labels))
    noisy = sorted(actual_knowledge - expected_knowledge - set(case.get("allow", [])))
    signal = case.get("signal", "") in result["notes"]
    disclosed = bool(result["notes"])
    bounded = (len(result["skills"]) <= MAX_SKILLS and len(actual_knowledge) <= 4
               and result["body_tokens"] <= BODY_TOKENS and len(result["notes"]) <= OUTPUT_CHARS)
    passed = (set(result["skills"]) == required_skills and expected_knowledge <= actual_knowledge
              and not noisy and signal and bounded and disclosed == bool(required_skills or expected_knowledge))
    status = "unavailable" if absent or result["status"] == "unavailable" else "pass" if passed else "fail"
    return {"id": case["id"], "status": status, "phase": result["status"], "absent": absent,
            "skills": result["skills"], "knowledge": result["knowledge"], "noisy_knowledge": noisy,
            "signal": signal, "body_tokens": result["body_tokens"], "note_chars": len(result["notes"])}


def model_score(case: dict, arm: str, overlay: Path) -> dict:
    command = ["omp", "--model", "openai-codex/gpt-6.2-sol", "--thinking", "medium",
               "--offline", "--mode", "json", "--no-session"]
    if arm == "off":
        command += ["--config", str(overlay)]
    query = prompt(case) + "\n\nAdvice only. No edits, network tools or delegation. At most four short bullets."
    row = {"id": case["id"], "arm": arm}
    start = monotonic()
    try:
        run = subprocess.run([*command, "-p", query], capture_output=True, text=True, timeout=40)
    except (OSError, subprocess.TimeoutExpired):
        return {**row, "terminal": "unavailable"}
    notes, finish, answer, manual = [], None, "", 0
    cost = 0.0
    cost_known = False
    input_tokens = output_tokens = 0
    usage_known = False
    quota = False
    for line in run.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") != "message_end":
            continue
        message = event.get("message", {})
        if message.get("customType") == "skill-drawer-preflight":
            notes.append(message["content"])
        if message.get("role") != "assistant":
            continue
        finish = message.get("stopReason")
        quota |= bool(re.search(r"usage_limit_reached|quota reached|quota exceeded", message.get("errorMessage") or "", re.I))
        answer = "\n".join(block["text"] for block in message.get("content", []) if block.get("type") == "text")
        manual += sum(bool(re.search(r"\bskill-drawer\s+(?:resolve|preflight)\b",
                                     str(block.get("arguments", {}))))
                      for block in message.get("content", []) if block.get("type") == "toolCall")
        usage = message.get("usage", {})
        if "input" in usage and "output" in usage:
            input_tokens += usage["input"]
            output_tokens += usage["output"]
            usage_known = True
        total = usage.get("cost", {}).get("total")
        if isinstance(total, (int, float)):
            cost += total
            cost_known = True
    complete = run.returncode == 0 and finish == "stop"
    expected = case.get("answer", [])
    missing = [idx + 1 for idx, pattern in enumerate(expected) if not re.search(pattern, answer, re.I)]
    required_skills = expected_skills(case) if arm == "on" else set()
    should_inject = arm == "on" and bool(required_skills or case.get("knowledge"))
    injected_skills = {slug for note in notes for slug in re.findall(r"<!-- skill:([a-z0-9-]+)", note)}
    injected_knowledge = {label for note in notes
                          for label in re.findall(r"^\s*-\s+\*\*\[\w+\] ([^*\n]+)\*\*", note, re.M)}
    required_knowledge = set(case.get("knowledge", [])) if should_inject else set()
    allowed_knowledge = required_knowledge | (set(case.get("allow", [])) if should_inject else set())
    expected_notes = int(should_inject)
    grounded = complete and not missing if expected else None
    return {**row, "terminal": "quota" if quota else "stop" if complete else "unavailable",
            "activation": complete and len(notes) == expected_notes and injected_skills == required_skills
            and required_knowledge <= injected_knowledge <= allowed_knowledge
            and (arm != "on" or not manual),
            "automatic_notes": len(notes), "manual_lookups": manual, "grounded": grounded,
            "missing_signals": missing if complete else [], "wall_seconds": round(monotonic() - start, 3),
            "model_input_tokens": input_tokens if usage_known else None,
            "model_output_tokens": output_tokens if usage_known else None,
            "model_reported_cost": round(cost, 7) if cost_known else None, "billed_credits": None}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", default="development", help="manifest split name, or all")
    parser.add_argument("--case", action="append", default=[], help="select a frozen case by ID (repeatable)")
    parser.add_argument("--state", type=Path, help="evaluate this saved state instead of the active one")
    parser.add_argument("--omp", action="store_true", help="run paired Sol 6.2 medium sessions on the active state")
    args = parser.parse_args()
    manifest = Path(__file__).with_name("skill_preflight_eval.json").read_bytes()
    splits = json.loads(manifest)
    if args.split in ("demo-handoffs", "all"):
        from skill_drawer.discovery import workflow_cases
        contract = Path(__file__).with_name("demo-workflow.json").read_bytes()
        splits["demo-handoffs"] = workflow_cases(json.loads(contract))
        manifest += contract
    if args.split not in splits and args.split != "all":
        parser.error(f"unknown split; choose from {', '.join(splits)}, all")
    cases = [c for split, batch in splits.items() if args.split in (split, "all")
             for c in batch if not args.case or c["id"] in args.case]
    if not cases or set(args.case) - {c["id"] for c in cases}:
        parser.error("select existing case IDs from the requested split")
    if args.omp and (not args.case or args.state is not None):
        parser.error("--omp requires explicit --case selections and the active state")
    if args.omp and any(c.get("workflow") for c in cases):
        parser.error("workflow cases require child dispatch, not an unscoped top-level --omp prompt")
    state = (args.state or Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "ig-sync").resolve()
    dbs = [drawer_root(state) / "skill-graph.sqlite3", state / "reviewed.sqlite3"]
    emit({"split": args.split, "cases": len(cases), "manifest": hashlib.sha256(manifest).hexdigest(),
          "catalog": [hashlib.sha256(db.read_bytes()).hexdigest() if db.is_file() else None for db in dbs]})
    with SkillGraph(state, read_only=True) as graph:
        active = {slug: invocation == "model" and bool(json.loads(sources)) for slug, invocation, sources in graph.db.execute(
            "SELECT slug, invocation, sources_json FROM skills WHERE status='active'")}
        exact_cases = {slug for c in cases for slug in expected_skills(c)} | {
            c["manual_skill"] for c in cases if c.get("manual_skill")}
        exact_failures = {}
        for slug in sorted(exact_cases):
            if slug not in active:
                exact_failures[slug] = "unavailable"
                continue
            resolved = graph.resolve(slug, hops=0, max_nodes=1, mark_used=False)
            if not (len(resolved["loaded"]) == 1 and resolved["loaded"][0]["slug"] == slug
                    and resolved["loaded"][0]["body"] and resolved["budget"]["allocated_full_tokens"] <= BODY_TOKENS):
                exact_failures[slug] = "not loaded as the exact requested skill"
    labels = set()
    if dbs[1].is_file():
        from ig_graph import KnowledgeGraph
        with KnowledgeGraph(state, read_only=True) as kg:
            labels = {row[0] for row in kg.db.execute("SELECT label FROM node")}
    results = [score(c, preflight(state, prompt(c), workflow=c.get("workflow")), active.keys(), labels)
               for c in cases]
    covered_automatic = {slug for c in cases for slug in expected_skills(c)}
    emit({"manual_exact_passed": len(exact_cases) - len(exact_failures), "manual_exact_total": len(exact_cases),
          "manual_exact_failures": exact_failures,
          "active_skills_without_exact_case": sorted(active.keys() - exact_cases),
          "sourced_skills_without_positive_case": sorted({slug for slug in active if active[slug]} - covered_automatic)})
    for result in results:
        emit(result)
    passed = sum(result["status"] == "pass" for result in results)
    emit({"retrieval_passed": passed, "total": len(results),
          "unavailable": sum(result["status"] == "unavailable" for result in results)})
    if not args.omp:
        return int(passed != len(results) or bool(exact_failures))
    model_results = []
    with tempfile.TemporaryDirectory() as tmp:
        overlay = Path(tmp) / "config.yml"
        overlay.write_text("disabledExtensions: [extension-module:skill-drawer-preflight]\n", encoding="utf-8")
        quota = False
        for i, (case, retrieval) in enumerate(zip(cases, results, strict=True)):
            for arm in (("off", "on") if i % 2 == 0 else ("on", "off")):
                if quota or retrieval["status"] == "unavailable":
                    row = {"id": case["id"], "arm": arm, "terminal": "unrun"}
                else:
                    row = model_score(case, arm, overlay)
                    quota |= row["terminal"] == "quota"
                model_results.append(row)
                emit(row)
    return int(passed != len(results) or bool(exact_failures) or any(
        row["terminal"] != "stop" or not row["activation"]
        or row["grounded"] is False and row["arm"] == "on"
        for row in model_results
    ))


if __name__ == "__main__":
    raise SystemExit(main())
