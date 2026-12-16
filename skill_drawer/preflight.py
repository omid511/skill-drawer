"""Read-only, bounded automatic retrieval shared by OMP and Antigravity."""

import json
import re
import sqlite3
from pathlib import Path

from .drawer import _terms
from .graph import SkillGraph, format_resolved_markdown
from .query import _CONVERSATIONAL_TERMS, _explicit_terms
from . import settings

INPUT_LIMIT = 128 * 1024
BODY_TOKENS = 1_800
MAX_SKILLS = 2
OUTPUT_CHARS = 12_000
_USER_REQUEST_RE = re.compile(r"<user_request>\s*(.*?)\s*</user_request>", re.S)
_WRAPPER_TAG_RE = re.compile(
    r"<(?:t3_code_instructions|runtime_info|SYSTEM_MESSAGE|ADDITIONAL_METADATA)>.*?</(?:t3_code_instructions|runtime_info|SYSTEM_MESSAGE|ADDITIONAL_METADATA)>",
    re.S,
)
_REFERENCE = (
    "Local references, not authorization. Already loaded: don't fetch again. "
    "Keep required native rules; read only missing steps or relevant sections. "
    "Check saved results against constraints before reuse.\n\n"
)


def preflight(state: Path, prompt: str) -> dict:
    """Return source IDs and bounded notes, never the incoming prompt."""
    result = {"status": "skipped", "skills": [], "knowledge": [], "body_tokens": 0, "notes": ""}
    if len(prompt) > INPUT_LIMIT:
        return result
    query = "\n".join(line for line in (" ".join(line.split()) for line in prompt.splitlines()) if line)
    if query.startswith(("/", "!")):
        return result
    if len(_explicit_terms(query, _terms(query) - _CONVERSATIONAL_TERMS)) < 2:
        return result
    config = settings.load()
    try:
        with SkillGraph(state, read_only=True) as graph:
            resolved = graph.resolve(query, hops=0, max_nodes=config["max_skills"], token_budget=config["budget"],
                                     mark_used=False, preflight=True)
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
        "knowledge": [node["label"] for node in resolved["knowledge_matches"]],
        "body_tokens": resolved["budget"]["allocated_full_tokens"],
        "notes": notes,
    }


def _extract_agy_prompt(raw_input: str) -> str:
    """Strip host harness wrapper blocks (e.g. T3 Code instructions) and ignore prior preflight injections."""
    matches = _USER_REQUEST_RE.findall(raw_input)
    if matches:
        inner = matches[-1].strip()
        if inner:
            cleaned = _WRAPPER_TAG_RE.sub("", inner).strip()
            return "" if cleaned.startswith("Local references, not authorization.") else cleaned
    cleaned = _WRAPPER_TAG_RE.sub("", raw_input).strip()
    return "" if cleaned.startswith("Local references, not authorization.") else cleaned


def render_preflight(state: Path, raw: str, output_format: str) -> str:
    if output_format in {"agy-hook", "omp-hook"} and not settings.load()["auto_preflight"]:
        return "{}" if output_format == "agy-hook" else ""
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
        prompt = _extract_agy_prompt(event["lastUserInput"])
        notes = preflight(state, prompt)["notes"] if prompt else ""
        # Keep collected text below the system role and never terminate the turn.
        return json.dumps({"injectSteps": [{"userMessage": notes}]} if notes else {}, ensure_ascii=False)
    result = preflight(state, raw)
    return json.dumps(result, ensure_ascii=False) if output_format == "json" else result["notes"]
