"""Select bounded, untrusted reference excerpts for review packets."""

from __future__ import annotations

import codecs
import os
import re
import stat
from pathlib import Path

from .drawer import SkillRecord, _terms

_REFERENCE = re.compile(
    r"(?:^|(?<=[\s`\"'])|(?<=]\()|(?<=\(<))(?:\./)?"
    r"(references/(?:[\w-][\w.-]*/)*[\w-][\w.-]*\.(?i:md))"
    r"(?=$|[\s`)>\]\"'#]|[.,;!](?=$|\s))"
)
_PRIVATE = {"sources.md", "synthesis.md", "projects.md"}
_SCAN_BYTES = 64 * 1024
_SCAN_FILES = 32
_TOTAL_BYTES = 2400
_WINDOW = _TOTAL_BYTES // 2
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _open_dir(parts: tuple[str, ...], parent: int | None = None) -> int:
    fd = os.open(parts[0], _DIR_FLAGS, dir_fd=parent)
    try:
        for part in parts[1:]:
            child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
    except OSError:
        os.close(fd)
        raise
    return fd


def _read_reference(bundle: int, path: str) -> tuple[bytes, bool]:
    *dirs, name = path.split("/")
    directory = _open_dir(tuple(dirs), bundle)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return b"", False
            data = source.read(_SCAN_BYTES + 1)
    finally:
        os.close(directory)
    capped = len(data) > _SCAN_BYTES
    data = data[:_SCAN_BYTES]
    if b"\x00" in data:
        return b"", False
    # Validate UTF-8 but allow an incomplete final character at the scan boundary.
    _, length = codecs.utf_8_decode(data, "strict", not capped)
    return data[:length], capped


def _best_start(data: bytes, words: set[str]) -> tuple[int, int]:
    if not words:
        return 0, 0
    best = (0, 0)
    start = 0
    for separator in re.finditer(rb"\n[\t \r]*\n|\Z", data):
        end = separator.start()
        for offset in range(start, end, _WINDOW // 2):
            # Score a paragraph, or overlapping windows within a long paragraph.
            passage = data[offset:min(end, offset + _WINDOW)].decode("utf-8", "ignore")
            score = len(words & _terms(passage))
            if score > best[0]:
                best = (score, offset)
            if offset + _WINDOW >= end:
                break
        start = separator.end()
    return best


def excerpts(rec: SkillRecord, words: set[str]) -> list[dict]:
    """Return up to two explicitly named local references, within 2400 UTF-8 bytes."""
    paths = {
        path for match in _REFERENCE.finditer(rec.body)
        if len(path := match[1]) <= 1024 and path.rsplit("/", 1)[1].lower() not in _PRIVATE
    }
    if not paths:
        return []
    ranked_paths = sorted((-len(words & _terms(path)), path) for path in paths)
    candidates = []
    try:
        bundle = _open_dir(rec.path.parent.absolute().parts)
    except OSError:
        return []
    try:
        # shortcut: score only the first 32 candidate files and 64 KiB per file; expand if real guides exceed this budget.
        for path_score, path in ranked_paths[:_SCAN_FILES]:
            try:
                data, capped = _read_reference(bundle, path)
            except (OSError, UnicodeError):
                continue
            data = data.strip()
            if data:
                score, start = _best_start(data, words)
                candidates.append((-score, path_score, path, start, data, capped))
    finally:
        os.close(bundle)

    selected = sorted(candidates)[:2]
    result = []
    remaining = _TOTAL_BYTES
    for i, (_, _, path, start, data, capped) in enumerate(selected):
        budget = remaining // (len(selected) - i)
        if len(data) <= budget:
            start = 0
        text = data[start:start + budget].decode("utf-8", "ignore").strip()
        if text:
            result.append({"path": path, "text": text, "truncated": capped or start > 0 or len(data) > budget})
            remaining -= len(text.encode("utf-8"))
    return result
