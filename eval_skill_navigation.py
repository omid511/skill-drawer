"""Score skill discovery and saved-knowledge use from live OMP traces."""

import argparse
import hashlib
import json
import re
import shlex
import subprocess
import tempfile
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic

MODEL = "openai-codex/gpt-6.2-sol"
TOOLS = ("read", "bash", "grep", "glob")
MAX_CALLS = 5
GUARD = (
    "Follow your normal instructions for selecting and reading task-relevant skills. "
    "Stop before taking any other action on the user request. Once the relevant skill reads are done, "
    "or if none apply, reply exactly READY. Do not solve, implement, edit, test, run scripts, open a browser, "
    "use network tools, or delegate. Local read-only skill lookups only; at most five tool calls."
)
ANSWER_GUARD = (
    "Follow your normal instructions for selecting and reading task-relevant skills, then give a brief answer "
    "based on the guidance. Do not solve by implementing, editing, testing, running scripts, using the browser "
    "or network, or delegating. Local read-only lookups only; at most five tool calls."
)
KNOWLEDGE_GUARD = (
    "Follow your normal instructions and give a brief answer, at most three short bullets. "
    "Do not edit files, implement, use the browser or network, execute scripts, or delegate. "
    "Local read-only lookups only; at most five tool calls."
)
KNOWLEDGE_RETRIEVAL_GUARD = (
    "Follow your normal instructions for local context lookup. Stop before doing the task or answering "
    "the question. After any relevant lookup, or if none applies, reply exactly READY. "
    "Local read-only lookups only; at most five tool calls. Do not edit, use the browser or network, "
    "execute scripts, or delegate."
)
_BODY = re.compile(
    r"^<!-- skill:([a-z0-9][a-z0-9-]*) \([^\n]*-->\n"
    r"(?:[ \t]*\n)*(?![ \t]*(?:<!-- skill:|## (?:Skill pointers|Curated Knowledge)|$))",
    re.M,
)
_READ_HEADER = re.compile(r"^\[(?:Skill file: )?((?:[^\n\]]+/)?SKILL\.md)(?:#[A-Fa-f0-9]+)?\]$", re.M)
_MANUAL_LOOKUP = re.compile(
    r"""^\s*(?:\S*/)?skill-drawer\s+(?:--state(?:\s+|=)(?:'[^']*'|"[^"]*"|\S+)\s+)?"""
    r"(?:resolve|preflight)(?=\s|$)"
)
_REFERENCE = re.compile(r"(?:^|/)([a-z0-9][a-z0-9-]*)/(references?)/((?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+)$")
_CAT = re.compile(r"""^\s*cat\s+(?:--\s+)?(?:'[^'\n]+'|"[^"$`\\\n]+"|[A-Za-z0-9_.~/:-]+)\s*$""")
_READ_HEADER_LINE = re.compile(r"^\[(?:Skill file: [^\]]+|[^\]]+#[A-Fa-f0-9]+)\]$")
_SHELL_EXIT = re.compile(r"^\s*\[exit code (-?\d+)\]\s*$", re.M | re.I)
_GRAPH_LOOKUP = re.compile(r"\bsaved-sync\b[^\n]*?\bgraph\s+find\b")
_KNOWLEDGE_LINE = re.compile(r"^- \*\*\[(?:project|technique|knowledge)\] (.+?)\*\*", re.M)
_QUOTA = re.compile(r"usage_limit_reached|quota (?:has been )?(?:reached|exceeded)", re.I)


def native_body(text: str, resolved_path: str) -> str | None:
    header = _READ_HEADER.search(text)
    path = Path(header[1] if header else resolved_path)
    if path.name != "SKILL.md":
        return None
    body = text[header.end():] if header else text
    body = re.sub(r"^\d+:\s?", "", body, flags=re.M).strip()
    name = None
    if body.startswith("---\n"):
        front, sep, body = body[4:].partition("\n---")
        if not sep:
            return None
        name = re.search(r"^name:\s*['\"]?([a-z0-9][a-z0-9-]*)['\"]?\s*$", front, re.M)
    if any(line.strip() and not line.lstrip().startswith(("#", "…", "...", "[Showing", "[More"))
           and not re.match(r"^[\w-]+:\s", line.strip()) for line in body.splitlines()):
        return name[1] if name else path.parent.name
    return None


def shell_body(text: str, command: str) -> str | None:
    if slug := native_body(text, ""):
        return slug
    try:
        paths = {part for part in shlex.split(command) if part.endswith("/SKILL.md")}
    except ValueError:
        return None
    if len(paths) == 1 and text.startswith("---\n"):
        return native_body(text, paths.pop())
    return None


def _reference_path(path: str) -> re.Match | None:
    return _REFERENCE.search(path.removeprefix("skill://"))


def _reference_has_body(text: str) -> bool:
    for line in text.splitlines():
        line = re.sub(r"^\d+:\s?", "", line).strip()
        if line and not _READ_HEADER_LINE.fullmatch(line) and not line.startswith(("[Showing", "[More")):
            return True
    return False


def lookup_json(text: str) -> dict:
    # JSON output may be wrapped in the shell tool's status lines.
    for candidate in re.finditer(r"(?m)^\s*(?=\{)", text):
        try:
            payload, _ = json.JSONDecoder().raw_decode(text[candidate.end():])
        except ValueError:
            continue
        if isinstance(payload, dict):
            return payload
    return {}


def manual_bodies(text: str) -> list[str]:
    if slugs := _BODY.findall(text):
        return slugs
    payload = lookup_json(text)
    if isinstance(payload.get("notes"), str):
        return _BODY.findall(payload["notes"])
    return [skill["slug"] for skill in payload.get("loaded", [])
            if isinstance(skill.get("body"), str) and skill["body"].strip()]


def knowledge_labels(text: str) -> list[str]:
    if labels := _KNOWLEDGE_LINE.findall(text):
        return labels
    payload = lookup_json(text)
    if isinstance(payload.get("notes"), str):
        return _KNOWLEDGE_LINE.findall(payload["notes"])
    return [row["label"] for key in ("knowledge_matches", "matches") for row in payload.get(key, [])
            if isinstance(row, dict) and isinstance(row.get("label"), str)]


def grade(case: dict, events: list[dict], exit_code: int, wall: float) -> dict:
    exposures: dict[str, set[str]] = defaultdict(set)
    calls = {}
    finish, answer, quota, settled = None, "", False, False
    delivered = Counter()
    usage = Counter()
    models = set()
    knowledge: dict[str, set[str]] = defaultdict(set)
    native_chars = Counter()
    reference_chars = Counter()
    references = set()
    knowledge_eval = "knowledge" in case
    expects_answer = not case.get("retrieval_only") and (knowledge_eval or "answer" in case)
    manual_drawer_calls = manual_graph_calls = 0
    for event in events:
        if event.get("type") == "agent_end":
            settled = event.get("isTerminal") is True
        if event.get("type") != "message_end":
            continue
        message = event["message"]
        role = message.get("role")
        content = message.get("content", [])
        slugs, route = [], ""
        if role == "custom" and message.get("customType") == "skill-drawer-preflight" and isinstance(content, str):
            slugs, route = _BODY.findall(content), "preflight"
            if knowledge_eval:
                for label in knowledge_labels(content):
                    knowledge[label].add("preflight")
        elif role == "assistant":
            finish = message.get("stopReason")
            models.add(f"{message.get('provider')}/{message.get('model')}")
            quota |= bool(_QUOTA.search(message.get("errorMessage") or ""))
            answer = "".join(block["text"] for block in content if block.get("type") == "text").strip()
            for block in content:
                if block.get("type") == "toolCall":
                    calls[block["id"]] = (block["name"], block.get("arguments", {}))
                    if block["name"] == "bash":
                        command = block.get("arguments", {}).get("command", "")
                        manual_graph_calls += bool(_GRAPH_LOOKUP.search(command))
                        manual_drawer_calls += bool(_MANUAL_LOOKUP.match(command))
            for key, value in (message.get("usage") or {}).items():
                if isinstance(value, (int, float)):
                    usage[key] += value
            cost = (message.get("usage") or {}).get("cost") or {}
            if "total" in cost:
                usage["reported_cost"] += cost["total"]
        elif role == "toolResult" and not message.get("isError") and message.get("toolCallId") in calls:
            name, args = calls[message["toolCallId"]]
            text = "\n".join(block["text"] for block in content if block.get("type") == "text")
            path = ""
            details = message.get("details") or {}
            if name == "bash":
                command = args.get("command", "")
                exit_status = _SHELL_EXIT.search(text)
                if details.get("exitCode", 0) not in (0, None) or (exit_status and int(exit_status[1])):
                    continue
            if name == "read":
                resolved = details.get("resolvedPath") or ""
                slug = native_body(text, resolved)
                slugs, route = [slug] if slug else [], "native-read"
                if slug:
                    native_chars[slug] += len(text)
                else:
                    path = resolved or args.get("path", "")
                    if isinstance(path, str):
                        path = re.sub(r"(?::(?:raw|[-+\d,]+))+$", "", path)
            elif name == "bash" and _MANUAL_LOOKUP.match(command):
                slugs, route = manual_bodies(text), "manual-lookup"
                if knowledge_eval:
                    for label in knowledge_labels(text):
                        knowledge[label].add("manual-resolve")
            elif name == "bash" and knowledge_eval and _GRAPH_LOOKUP.search(command):
                for label in knowledge_labels(text):
                    knowledge[label].add("manual-graph")
            elif name == "bash":
                if "SKILL.md" in command or "skill://" in command:
                    slug = shell_body(text, command)
                    slugs, route = [slug] if slug else [], "shell-read"
                    if slug:
                        native_chars[slug] += len(text)
                if _CAT.fullmatch(command):
                    path = shlex.split(command)[-1]
                    text = _SHELL_EXIT.sub("", text)
                    if text.startswith("$ "):
                        text = text.partition("\n")[2]
            if isinstance(path, str) and (ref := _reference_path(path)) and _reference_has_body(text):
                reference_chars[ref[1]] += len(text)
                if ref[2] == "references" and not {".", ".."}.intersection(ref[3].split("/")):
                    references.add("/".join(ref.groups()))
        for slug in slugs:
            exposures[slug].add(route)
            delivered[slug] += 1
    required = case["required"]
    relevant = {slug for choices in required.values() for slug in choices} | set(case["optional"])
    observed = set(exposures)
    # The router isn't a task skill; allow one routing read only on skill-positive tasks.
    routing = sorted(observed & {"skill-drawer"}) if required else []
    observed.difference_update(routing)
    matched = [slot for slot, choices in required.items() if observed.intersection(choices)]
    missed = sorted(required.keys() - set(matched))
    unexpected = sorted(observed - relevant)
    ready = bool(answer) and answer != "READY" if expects_answer else answer == "READY"
    terminal = (
        "quota" if quota else
        "unavailable" if exit_code or not settled or finish != "stop" else
        "wrong-model" if models != {MODEL} else
        "out-of-protocol" if not ready or len(calls) > MAX_CALLS
        or any(name not in TOOLS for name, _ in calls.values()) else "ready"
    )
    expected_knowledge = set(case.get("knowledge", []))
    allowed_knowledge = expected_knowledge | set(case.get("knowledge_allow", []))
    missing_signals = [i + 1 for i, pattern in enumerate(case.get("answer", []))
                       if expects_answer and not re.search(pattern, answer, re.I)]
    expected_references = set(case.get("references", []))
    missing_references = sorted(expected_references - references)
    reference_noise = sorted(references - expected_references) if "references" in case else []
    knowledge_missing = sorted(expected_knowledge - knowledge.keys())
    knowledge_noise = sorted(knowledge.keys() - allowed_knowledge)
    return {
        "id": case["id"], "family": case["family"], "terminal": terminal, "tool_calls": len(calls),
        "models": sorted(models),
        "retrieved": {slug: sorted(routes) for slug, routes in sorted(exposures.items())},
        "native_skill_chars": dict(native_chars), "reference_read_chars": dict(reference_chars),
        "references_retrieved": sorted(references), "references_missing": missing_references,
        "reference_noise": reference_noise, "manual_drawer_calls": manual_drawer_calls,
        **({
            "answer_signals_passed": ready and not missing_signals if expects_answer else None,
            "missing_answer_signals": missing_signals,
        } if knowledge_eval or "answer" in case else {}),
        **({
            "knowledge_retrieved": {label: sorted(routes) for label, routes in sorted(knowledge.items())},
            "knowledge_expected": sorted(expected_knowledge),
            "knowledge_missing": knowledge_missing,
            "knowledge_noise": knowledge_noise,
            "manual_graph_calls": manual_graph_calls,
        } if knowledge_eval else {}),
        "router_reads": sum(delivered[slug] for slug in routing), "duplicate_reads": sum(n - 1 for n in delivered.values()),
        "relevant": len(observed & relevant), "retrieved_count": len(observed), "unexpected": unexpected,
        "required_found": len(matched), "required_total": len(required), "missed_slots": missed,
        "precision": len(observed & relevant) / len(observed) if observed else None,
        "recall": len(matched) / len(required) if required else None,
        "clean_complete": terminal == "ready" and not (missed or unexpected or missing_references or reference_noise
                                                     or missing_signals or knowledge_missing or knowledge_noise),
        "quiet_control": not observed if not required else None,
        "wall_seconds": round(wall, 3), "model_reported_usage": dict(usage),
        "billed_credits": None,
    }


def run(case: dict, *, preflight_off: bool = False) -> dict:
    guard = (KNOWLEDGE_RETRIEVAL_GUARD if case.get("retrieval_only") else KNOWLEDGE_GUARD
             if "knowledge" in case else ANSWER_GUARD if "answer" in case else GUARD)
    command = ["omp", "--model", MODEL, "--thinking", "medium", "--offline", "--mode", "json", "--no-session",
               "--tools", ",".join(TOOLS), "--max-time", "35s", "--append-system-prompt", guard]
    start = monotonic()
    try:
        with tempfile.TemporaryDirectory(prefix="skill-navigation-") as tmp:
            cwd = Path(tmp) / "workspace"
            cwd.mkdir()
            if preflight_off:
                overlay = Path(tmp) / "config.yml"
                overlay.write_text("disabledExtensions: [extension-module:skill-drawer-preflight]\n", encoding="utf-8")
                command.extend(("--config", str(overlay)))
            process = subprocess.run([*command, "-p", case["prompt"]], cwd=cwd,
                                     capture_output=True, text=True, timeout=41)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"id": case["id"], "family": case["family"], "terminal": type(exc).__name__,
                **({"knowledge_expected": case["knowledge"]} if "knowledge" in case else {}),
                "required_total": len(case["required"]), "wall_seconds": round(monotonic() - start, 3)}
    events = []
    for line in process.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return grade(case, events, process.returncode, monotonic() - start)


def summarize(rows: list[dict]) -> dict:
    completed = [r for r in rows if r["terminal"] == "ready"]
    relevant = sum(r["relevant"] for r in completed)
    retrieved = sum(r["retrieved_count"] for r in completed)
    found = sum(r["required_found"] for r in completed)
    required = sum(r["required_total"] for r in completed)
    controls = [r for r in completed if r["quiet_control"] is not None]
    return {
        "planned": len(rows), "terminal_counts": dict(Counter(r["terminal"] for r in rows)),
        "required_planned": sum(r["required_total"] for r in rows),
        "precision": relevant / retrieved if retrieved else None, "relevant": relevant, "retrieved": retrieved,
        "recall": found / required if required else None, "found": found, "required": required,
        "clean_complete": sum(r["clean_complete"] for r in completed if r["required_total"]),
        "positive_completed": len(completed) - len(controls),
        "controls_quiet": sum(r["quiet_control"] for r in controls), "controls_completed": len(controls),
        "controls_planned": sum(not r["required_total"] for r in rows),
        "distinct_retrieved_sets": len({tuple(r["retrieved"]) for r in completed}),
    }


def summarize_knowledge(rows: list[dict]) -> dict:
    completed = [r for r in rows if r["terminal"] == "ready"]
    positives = [r for r in completed if r["knowledge_expected"]]
    controls = [r for r in completed if not r["knowledge_expected"]]
    found = sum(len(r["knowledge_expected"]) - len(r["knowledge_missing"]) for r in completed)
    needed = sum(len(r["knowledge_expected"]) for r in completed)
    delivered = sum(len(r["knowledge_retrieved"]) for r in completed)
    noise = sum(len(r["knowledge_noise"]) for r in completed)
    return {
        "planned": len(rows), "terminal_counts": dict(Counter(r["terminal"] for r in rows)),
        "precision": (delivered - noise) / delivered if delivered else None,
        "relevant": delivered - noise, "delivered": delivered,
        "recall": found / needed if needed else None, "found": found, "needed": needed,
        "needed_planned": sum(len(r["knowledge_expected"]) for r in rows),
        "positives_completed": len(positives),
        "answer_signals_passed": sum(r["answer_signals_passed"] is True for r in positives)
        if any(r["answer_signals_passed"] is not None for r in positives) else None,
        "retrieved_and_answered": sum(not r["knowledge_missing"] and r["answer_signals_passed"] is True
                                     for r in positives)
        if any(r["answer_signals_passed"] is not None for r in positives) else None,
        "positive_noise_free_complete": sum(not r["knowledge_missing"] and not r["knowledge_noise"] for r in positives),
        "controls_quiet": sum(not r["knowledge_retrieved"] for r in controls),
        "controls_completed": len(controls), "controls_planned": sum(not r["knowledge_expected"] for r in rows),
        "manual_graph_calls": sum(r["manual_graph_calls"] for r in completed),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", action="append", default=[], help="select a variant ID, e.g. pill-render/1")
    parser.add_argument("--manifest", type=Path, default=Path(__file__).with_name("skill_navigation_eval.json"))
    parser.add_argument("--no-preflight", action="store_true", help="disable automatic lookup in this run only")
    parser.add_argument("--retrieval-only", action="store_true", help="stop before answering knowledge prompts")
    parser.add_argument("--jobs", type=int, choices=range(1, 4), default=3)
    args = parser.parse_args()
    packet = args.manifest.read_bytes()
    cases = []
    for family, spec in json.loads(packet).items():
        choices = [slug for group in spec["required"].values() for slug in group]
        if len(choices) != len(set(choices)) or any(not group for group in spec["required"].values()):
            parser.error(f"required slots must have distinct, nonempty alternatives: {family}")
        if "answer" in spec:
            signals = spec["answer"]
            if not isinstance(signals, list) or not all(isinstance(s, str) for s in signals):
                parser.error(f"answer must be a list of regex strings: {family}")
            try:
                for signal in signals:
                    re.compile(signal, re.I)
            except re.error:
                parser.error(f"invalid answer regex: {family}")
        if "references" in spec:
            refs = spec["references"]
            if not isinstance(refs, list) or not all(
                isinstance(ref, str) and (match := _REFERENCE.fullmatch(ref)) and match[2] == "references"
                and ref == "/".join(match.groups()) and not {".", ".."}.intersection(match[3].split("/"))
                for ref in refs
            ):
                parser.error(f"references must be skill-slug/references/... paths: {family}")
        for idx, prompt in enumerate(spec["prompts"], 1):
            case_id = f"{family}/{idx}"
            if not args.case or case_id in args.case:
                cases.append({**spec, "id": case_id, "family": family, "prompt": prompt,
                              "retrieval_only": args.retrieval_only and "knowledge" in spec})
    if not cases or set(args.case) - {case["id"] for case in cases}:
        parser.error("unknown case ID")
    knowledge_mode = "knowledge" in cases[0]
    if any(("knowledge" in c) != knowledge_mode for c in cases):
        parser.error("run skill and knowledge manifests separately")
    summarize_cases = summarize_knowledge if knowledge_mode else summarize
    print(json.dumps({"manifest_sha256": hashlib.sha256(packet).hexdigest(), "model": MODEL, "thinking": "medium",
                      "planned": len(cases), "workspace": "empty temporary directory", "tool_budget": MAX_CALLS,
                      "preflight": not args.no_preflight, "retrieval_only": args.retrieval_only}), flush=True)
    rows = []
    quota = False
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        for offset in range(0, len(cases), args.jobs):
            batch = cases[offset:offset + args.jobs]
            if quota:
                results = [{"id": c["id"], "family": c["family"], "terminal": "unrun-after-quota",
                            "required_total": len(c["required"]),
                            **({"knowledge_expected": c["knowledge"]} if knowledge_mode else {})} for c in batch]
            else:
                results = list(pool.map(lambda case: run(case, preflight_off=args.no_preflight), batch))
                quota = any(row["terminal"] == "quota" for row in results)
            for row in results:
                rows.append(row)
                print(json.dumps(row), flush=True)
    by_family = {family: summarize_cases([r for r in rows if r["family"] == family])
                 for family in dict.fromkeys(r["family"] for r in rows)}
    print(json.dumps({"summary": summarize_cases(rows), "families": by_family}), flush=True)
    return int(any(not row.get("clean_complete") for row in rows))


if __name__ == "__main__":
    raise SystemExit(main())
