"""Three-way text merges and byte-preserving Markdown section splices."""

import re
from difflib import SequenceMatcher


_EOL = re.compile(r"\r\n|\n|\r")
_ATX = re.compile(r"^ {0,3}(#{1,6})(?=[ \t]|$)(.*)$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def _lines(text: str) -> list[str]:
    start = 0
    lines = []
    for match in _EOL.finditer(text):
        lines.append(text[start:match.end()])
        start = match.end()
    if start < len(text):
        lines.append(text[start:])
    return lines


def merge_text(base: str, local: str, upstream: str) -> str:
    """Merge disjoint line edits, rejecting overlapping nonidentical changes."""
    if local == upstream or upstream == base:
        return local
    if local == base:
        return upstream

    original = _lines(base)
    edits = []
    for text in (local, upstream):
        lines = _lines(text)
        for op, start, end, first, last in SequenceMatcher(
            None, original, lines, autojunk=False
        ).get_opcodes():
            if op != "equal":
                edits.append((start, end, "".join(lines[first:last])))

    merged = []
    cursor = 0
    previous = None
    for edit in sorted(edits):
        if edit == previous:
            continue
        start, end, replacement = edit
        if start < cursor or (previous and previous[0] == previous[1] == start == end):
            raise ValueError(f"conflicting edits at base line {start + 1}")
        merged.extend(original[cursor:start])
        if replacement:
            merged.append(replacement)
        cursor = end
        previous = edit
    merged.extend(original[cursor:])
    if any(not merged[i].endswith(("\r", "\n")) for i in range(len(merged) - 1)):
        raise ValueError("conflicting edits join two lines")
    return "".join(merged)


def _section_span(text: str, heading: str | None) -> tuple[int, int]:
    lines = _lines(text)
    body = 0
    if lines and lines[0].rstrip(" \t\r\n") == "---":
        for i in range(1, len(lines)):
            if lines[i].rstrip(" \t\r\n") in {"---", "..."}:
                body = i + 1
                break
        else:
            raise ValueError("unclosed YAML frontmatter")

    position = sum(map(len, lines[:body]))
    if heading is None:
        return position, len(text)

    headings = []
    fence = ""
    for i in range(body, len(lines)):
        line = lines[i].rstrip("\r\n")
        match = _FENCE.match(line)
        if match:
            marker, tail = match.groups()
            if fence:
                if marker[0] == fence[0] and len(marker) >= len(fence) and not tail.strip(" \t"):
                    fence = ""
                continue
            if marker[0] == "~" or "`" not in tail:
                fence = marker
                continue
        if not fence and (match := _ATX.match(line)):
            hashes, title = match.groups()
            title = re.sub(r"[ \t]+#+[ \t]*$", "", title).strip(" \t")
            headings.append((i, len(hashes), title))
    if fence:
        raise ValueError("unclosed Markdown fence")

    matches = [j for j, (_, _, title) in enumerate(headings) if title == heading]
    if not matches:
        raise ValueError(f"missing heading: {heading!r}")
    if len(matches) > 1:
        raise ValueError(f"ambiguous heading: {heading!r}")
    j = matches[0]
    index, level, _ = headings[j]
    start = index + 1
    end = next((i for i, depth, _ in headings[j + 1:] if depth <= level), len(lines))
    while end > start and not lines[end - 1].strip(" \t\r\n"):
        end -= 1
    while start < end and not lines[start].strip(" \t\r\n"):
        start += 1
    position += sum(map(len, lines[body:start]))
    return position, position + sum(map(len, lines[start:end]))


def section(text: str, heading: str | None) -> str:
    """Return a heading's contents without surrounding blank lines, or the document body."""
    start, end = _section_span(text, heading)
    return text[start:end]


def replace_section(text: str, heading: str | None, replacement: str) -> str:
    """Splice in replacement text, retaining the original section boundaries."""
    start, end = _section_span(text, heading)
    if replacement:
        eol = _EOL.search(text)
        newline = eol[0] if eol else "\n"
        if start and text[start - 1] not in "\r\n":
            replacement = newline + replacement
        if end < len(text) and not replacement.endswith(("\r", "\n")):
            replacement += newline
    return text[:start] + replacement + text[end:]
