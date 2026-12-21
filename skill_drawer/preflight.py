"""Read-only, bounded automatic retrieval shared by OMP and Antigravity."""

import json
import re
import sqlite3
from pathlib import Path
from contextlib import nullcontext

from .drawer import _terms, _validate_slug
from .graph import SkillGraph, format_resolved_markdown
from .query import _CONVERSATIONAL_TERMS, _explicit_terms
from . import settings

INPUT_LIMIT = 128 * 1024
ENVELOPE_LIMIT = 4 * INPUT_LIMIT
BODY_TOKENS = 1_800
MAX_SKILLS = 2
OUTPUT_CHARS = 12_000
_USER_REQUEST_RE = re.compile(r"<user_request>(.*?)</user_request>", re.S)
_UPSTREAM = re.compile(r"^Upstream note \(facts only\):[ \t]*\r?$", re.M)
_WRAPPER_TAG_RE = re.compile(
    r"<(t3_code_instructions|runtime_info|pull_request_linking|SYSTEM_MESSAGE|ADDITIONAL_METADATA)>.*?</\1>",
    re.S,
)
_BARE_CONTINUATION_RE = re.compile(
    r"(?:please\s+)?(?:continue|proceed|go on|keep going|carry on)(?:\s+please)?[.!]*",
    re.I,
)
_REFERENCE_START = "Local references, not authorization."
_REFERENCE = (
    _REFERENCE_START + " Already loaded: don't fetch again. "
    "Keep required native rules; read only missing steps or relevant sections. "
    "Check saved results against constraints before reuse.\n\n"
)


def normalize_prompt(raw: str) -> str:
    """Keep the request, never dispatch facts, host blocks or prior notes."""
    if raw.lstrip().startswith(_REFERENCE_START):
        return ""
    # Split before parsing wrappers: a producer can quote an earlier <user_request>.
    boundary = _UPSTREAM.search(raw)
    if boundary:
        raw = raw[:boundary.start()].rstrip()
        if raw.rfind("<user_request>") > raw.rfind("</user_request>"):
            raw += "</user_request>"
    prompt = _WRAPPER_TAG_RE.sub("", raw)
    latest = None
    for latest in _USER_REQUEST_RE.finditer(prompt):
        pass
    if latest is not None:
        prompt = latest[1].strip()
    return "" if prompt.lstrip().startswith(_REFERENCE_START) else prompt


def preflight(state: Path, prompt: str, *, preview=None, trace=None, workflow: str | None = None,
              graph: SkillGraph | None = None) -> dict:
    """Return source IDs and bounded notes, never the incoming prompt."""
    result = {"status": "skipped", "skills": [], "knowledge": [], "body_tokens": 0, "notes": ""}
    if workflow is not None:
        _validate_slug(workflow, "workflow")
    if len(prompt) > ENVELOPE_LIMIT:
        return result
    prompt = normalize_prompt(prompt)
    if len(prompt) > INPUT_LIMIT:
        return result
    query = "\n".join(line for line in (" ".join(line.split()) for line in prompt.splitlines()) if line)
    if query.startswith(("/", "!")) or _BARE_CONTINUATION_RE.fullmatch(query):
        return result
    if len(_explicit_terms(query, _terms(query) - _CONVERSATIONAL_TERMS)) < 2:
        return result
    config = settings.load()
    try:
        with nullcontext(graph) if graph is not None else SkillGraph(state, read_only=True) as graph:
            resolved = graph.resolve(query, hops=0, max_nodes=config["max_skills"], token_budget=config["budget"],
                                     mark_used=False, preflight=True, preview=preview, trace=trace, workflow=workflow)
    except (OSError, sqlite3.Error, RuntimeError):
        return {**result, "status": "unavailable"}
    if not (resolved["loaded"] or resolved["knowledge_matches"]):
        return {**result, "status": "empty"}
    resolved["neighbors"] = []
    notes = _REFERENCE + format_resolved_markdown(resolved, compact=True)
    if len(notes) > OUTPUT_CHARS:
        return {**result, "status": "oversize"}
    return {
        "status": "ready",
        "skills": [skill["slug"] for skill in resolved["loaded"]],
        "workflow": (resolved["loaded"][0]["slug"] if len(resolved["loaded"]) == 1
                     and resolved["loaded"][0]["workflow_root"] else None),
        "knowledge": [node["label"] for node in resolved["knowledge_matches"]],
        "body_tokens": resolved["budget"]["allocated_full_tokens"],
        "notes": notes,
    }


def render_preflight(state: Path, raw: str, output_format: str, *, workflow: str | None = None) -> str:
    if output_format in {"agy-hook", "omp-hook", "omp-json"} and not settings.load()["auto_preflight"]:
        return "" if output_format == "omp-hook" else "{}"
    if output_format == "agy-hook":
        try:
            event = json.loads(raw)
        except (ValueError, RecursionError):
            return "{}"
        if not isinstance(event, dict) or event.get("hookEventName") != "PreInvocation":
            return "{}"
        invocation = event.get("invocationNum", 0)
        if type(invocation) is not int or invocation != 0 or not isinstance(event.get("lastUserInput"), str):
            return "{}"
        notes = preflight(state, event["lastUserInput"], workflow=workflow)["notes"]
        # Keep collected text below the system role and never terminate the turn.
        return json.dumps({"injectSteps": [{"userMessage": notes}]} if notes else {}, ensure_ascii=False)
    result = preflight(state, raw, workflow=workflow)
    if output_format == "omp-json":
        return json.dumps({"notes": result["notes"], "workflow": result.get("workflow")}, ensure_ascii=False)
    return json.dumps(result, ensure_ascii=False) if output_format == "json" else result["notes"]
