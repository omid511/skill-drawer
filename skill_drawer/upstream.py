"""Advisory lineage and local impact. Similarity never authorizes a replacement."""
from collections import Counter
import re

from .drawer import _parse_frontmatter, _terms
from .package_merge import _section_span


def _lines(text):
    for number, line in enumerate(text.splitlines(), 1):
        value = ' '.join(re.sub(r'^\s*(?:[-*+] |\d+[.)] )', '', line).casefold().split())
        if value and not value.startswith(('#', '```', '~~~', '<!--')):
            yield number, value


def lineage(edge, prior, candidates, *, incomplete=False):
    """Find complementary surviving instructions, not just similar names or headings."""
    original = {line for _, line in _lines(_parse_frontmatter(prior)[1])}
    matches = []
    for name, path, raw in candidates:
        body = _parse_frontmatter(raw)[1]
        kept = original.intersection(line for _, line in _lines(body))
        if kept or name == edge['skill']:
            matches.append((dict(skill=name, path=path, retained=len(kept)), kept))
    counts = Counter(line for _, kept in matches for line in kept)
    parts = [row for row, kept in matches if any(counts[line] == 1 for line in kept)]
    strong = [row for row, kept in matches if row['skill'] == edge['skill'] or
              (kept and 2 * len(kept) >= len(original))]
    if incomplete:
        kind, choices = 'unresolved', [row for row, _ in matches]
    elif len(parts) >= 2 and 2 * len(counts) >= len(original):
        kind, choices = 'split', parts
    elif len(strong) == 1:
        kind = 'moved' if strong[0]['skill'] == edge['skill'] else 'renamed'
        choices = strong
    elif matches:
        kind, choices = 'ambiguous', [row for row, _ in matches]
    else:
        kind, choices = 'removed', []
    return dict(event=kind, previous_path=edge.get('path'), candidates=choices[:20],
                candidate_count=len(choices), instructions=len(original), incomplete=incomplete)


def impact(edge, local, before, after=None):
    """Report line numbers only: never copy local instructions into upstream reports."""
    heading = edge['into'] if edge['mode'] == 'section' else None
    try:
        start, end = _section_span(local, heading)
    except ValueError as exc:
        return dict(heading=heading, error=str(exc), lines=[])
    offset = local.count('\n', 0, start)
    target = local[start:end]
    result = dict(heading=heading, lines=[])
    if heading and target:
        result['range'] = [offset + 1, offset + len(target.splitlines())]
    if edge['mode'] != 'section':
        before = _parse_frontmatter(before)[1]
        after = _parse_frontmatter(after or '')[1]
    removed = {line for _, line in _lines(before)}.difference(line for _, line in _lines(after or ''))
    if not removed:
        return result
    # Bound paraphrase matching; exact evidence remains available on large guides.
    fuzzy = len(removed) <= 128 and len(target) <= 64000
    terms = [_terms(line) for line in removed if len(line) <= 1200] if fuzzy else []
    for n, line in _lines(target):
        if line in removed:
            match = 'exact'
        elif terms and len(line) <= 1200:
            words = _terms(line)
            if not any(len(words & old) >= max(2, len(words | old) * .5) for old in terms):
                continue
            match = 'possible'
        else:
            continue
        result['lines'].append(dict(line=offset + n, match=match))
        if len(result['lines']) == 100:
            result['truncated'] = True
            break
    return result
