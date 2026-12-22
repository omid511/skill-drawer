"""Pin intake evidence and revalidate it before either approval path publishes."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from ._platform import is_linked
from .drawer import SkillRecord
from .evidence import _Evidence, staged_current
from .staging import _bundle, _json, _open_regular


def _report_digest(entry: dict) -> str:
    return hashlib.sha256(_json(entry)).hexdigest()


def _file_digest(path: Path) -> str:
    path.resolve(strict=True)  # missing sources still raise FileNotFoundError
    if not path.is_absolute() or is_linked(path):
        raise ValueError("intake source is linked")
    stream, _ = _open_regular(path)
    with stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _check_sources(state: Path, kind: str, inputs: dict) -> None:
    if kind == "package":
        from .packages import check_package

        check_package(state, inputs)
        return
    try:
        if kind == "import":
            valid = _bundle(Path(inputs["path"])) == inputs["digest"]
        elif kind == "script":
            files = inputs["files"]
            valid = bool(files) and all(_file_digest(Path(path)) == digest for path, digest in files.items())
        elif kind == "report":
            reports = inputs["reports"]
            evidence = _Evidence(state)
            valid = bool(reports) and all(
                re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_:-]{0,127}", post_id) is not None
                and (entry := evidence._report(post_id)) is not None and _report_digest(entry) == digest
                for post_id, digest in reports.items()
            )
        elif kind == "synthesize":
            valid = (
                isinstance(inputs.get("source"), str) and bool(inputs["source"])
                and isinstance(inputs.get("version"), str) and bool(inputs["version"])
                and isinstance(inputs.get("review_digest"), str)
                and re.fullmatch(r"[0-9a-f]{64}", inputs["review_digest"]) is not None
            )
        else:
            raise ValueError("unknown intake kind")
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError) as exc:
        raise ValueError("stale or invalid intake sources; discard the proposal and stage it again") from exc
    if not valid:
        raise ValueError("stale intake sources; discard the proposal and stage it again")


def check_inputs(state: Path, ticket: dict, rec: SkillRecord) -> None:
    """Revalidate originals and staged evidence for a ticket verified by staging.pending."""
    if (rec.slug, rec.domain, rec.subcategory) != (ticket.get("slug"), ticket.get("domain"), ticket.get("subcategory")):
        raise ValueError("proposal guide does not match the ticket")
    path = rec.path.absolute()
    root = state.absolute()
    if path not in (
        root / "skill-proposals" / rec.slug / rec.slug / "SKILL.md",
        root / "skill-sources" / ticket["revision"] / rec.slug / "SKILL.md",
    ):
        raise ValueError("guide is not the staged revision")
    _check_sources(state, ticket["kind"], ticket["inputs"])
    if not staged_current(state, path):
        raise ValueError("staged guide evidence is stale or invalid")
