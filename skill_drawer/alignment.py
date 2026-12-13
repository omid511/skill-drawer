"""Conservative, local alignment hints for admitted report findings."""

from difflib import SequenceMatcher
import re

_LIST = re.compile(r'^(?:[-+*]|[0-9]{1,9}[.)])[ \t]+')
_HEADING = re.compile(r'^#{1,6}(?:\s|$)')
_FENCE = re.compile(r'^(`{3,}|~{3,})(.*)$')
_LITERAL = re.compile(r'''(?P<ticks>`+)(?!`)(?P<code>[^\r\n]*?)(?<!`)(?P=ticks)(?!`)|(?<!\w)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')''')
_EMPHASIS = re.compile(r'(?<![\w\\*_])(\*{1,3}|_{1,3})(?=\S)([^*_\r\n]+?)(?<=\S)\1(?![\w*_])')
_NUMBER = re.compile(r'(?<![\w-])(?:[<>]=?|[≤≥])?[-+]?\d+(?:\.\d+)*(?:[eE][-+]?\d+)?(?:%|ms\b|s\b|h\b)?')
_FLAG = re.compile(r'(?<![\w-])--?[A-Za-z][\w-]*(?:=(?:"[^"\n]*"|\'[^\'\n]*\'|[^\s,;`]+))?')
_POLARITY = re.compile(
    r"\b(?:no|not|never|avoid|without|with|enable|disable|allow|deny|include|exclude|"
    r"require|forbid|always|only|except|unless|increase|decrease)\b|\bn['’]t\b|(?<=\w)n['’]t\b",
    re.IGNORECASE,
)
_WORD = re.compile(r'[^\W\d_][\w-]*')
_GENERIC = frozenset('a an and are as at be by can do does for from has have in is it may must of on or should that the their then this to use using when which will you your'.split())
_POLITE_PREFIX = re.compile(r'^(?P<marker>(?:[-+*]|[0-9]{1,9}[.)]) +)?Please,? +')
_PROSE_IMPERATIVES = frozenset(
    'add check compare confirm inspect keep log measure record remove repeat '
    'retain review run save set use validate verify wait'.split()
)


def _normalize(text: str) -> str:
    text = _LIST.sub('', text.strip(' \t\r\n'), count=1)
    # Collapse prose spacing, but keep the bytes inside quotes and code spans.
    parts = []
    start = 0
    for literal in _LITERAL.finditer(text):
        prose = _EMPHASIS.sub(r'\2', text[start:literal.start()])
        parts.append(re.sub(r'[ \t\r\n]+', ' ', prose))
        parts.append(literal['code'] if literal['ticks'] else literal[0])
        start = literal.end()
    prose = _EMPHASIS.sub(r'\2', text[start:])
    parts.append(re.sub(r'[ \t\r\n]+', ' ', prose))
    return ''.join(parts)


def _guide_lines(body: str):
    lines = body.splitlines()
    fence = ''
    for index, raw in enumerate(lines):
        text = re.sub(r'^(?:>\s*)+', '', raw.lstrip())
        marker = _FENCE.match(_LIST.sub('', text, count=1))
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ''
            continue
        if marker and (marker[1][0] == '~' or '`' not in marker[2]):
            fence = marker[1]
            continue
        if not text.strip() or _HEADING.match(text) or re.fullmatch(r'[-=*_]{2,}\s*', text):
            continue
        if index + 1 < len(lines) and re.fullmatch(r' {0,3}(?:=+|-+)[ \t]*', lines[index + 1]):
            continue
        # Drawer-generated steps prefix the instruction with a display title.
        generated = re.fullmatch(r'\d+\. \*\*.+?\*\* — (.+)', text)
        if generated:
            text = generated[1]
        yield text, {'line': index + 1, 'text': raw}


def parameters(text: str):
    return (tuple(_NUMBER.findall(text)), tuple(_FLAG.findall(text)),
            tuple(word.lower() for word in _POLARITY.findall(text)))


def preserves_instruction(original: str, replacement: str) -> bool:
    """Accept identity or removal of a leading courtesy from a prose instruction."""
    if original == replacement:
        return True
    prefix = _POLITE_PREFIX.match(original)
    if prefix is None or parameters(original) != parameters(replacement):
        return False
    body = original[prefix.end():]
    verb, _, rest = body.partition(' ')
    # Only recase known sentence-opening verbs, not identifiers or commands.
    if verb.lower() not in _PROSE_IMPERATIVES or not rest:
        return False
    marker = prefix['marker'] or ''
    return replacement in (marker + body, marker + body[:1].upper() + body[1:])


def _profile(text: str):
    core = _POLARITY.sub(' ', _NUMBER.sub(' ', _FLAG.sub(' ', text)))
    words = tuple(word for word in _WORD.findall(core.lower()) if word not in _GENERIC)
    return words, parameters(text)


def align(body: str, findings: list[dict]) -> list[dict]:
    """Return advisory matches; only full, case-sensitive text can match exactly."""
    candidates = []
    for text, match in _guide_lines(body):
        normalized = _normalize(text)
        candidates.append((normalized, _profile(normalized), match))

    hints = []
    for finding in findings:
        if finding['kind'] == 'project':
            hints.append({'status': 'reference', 'matches': [], 'risks': []})
            continue

        text = finding['detail']
        normalized = _normalize(text)
        profile = _profile(normalized)
        words, parameters = profile
        ranked = []
        word_set = set(words)
        for previous, (other_words, other_parameters), match in candidates:
            if normalized and normalized == previous:
                ranked.append((2, 1.0, match, []))
                continue
            risks = [name for name, current, other in zip(
                ('changed numbers', 'changed flags', 'changed polarity'), parameters, other_parameters
            ) if current != other]
            # Require an ordered overlap, not just shared topic words.
            shared = word_set.intersection(other_words)
            if not (len(shared) >= 2 or (shared and words == other_words and risks)):
                continue
            score = SequenceMatcher(None, words, other_words, autojunk=False).ratio()
            if score >= 0.75:
                ranked.append((3 if risks else 1, score, match, risks))

        ranked.sort(key=lambda item: item[:2], reverse=True)
        best = ranked[:2]
        hints.append({
            'status': ('new', 'related', 'exact', 'review')[best[0][0] if best else 0],
            'matches': [item[2] for item in best],
            'risks': list(dict.fromkeys(risk for item in best for risk in item[3])),
        })
        candidates.append((normalized, profile, {
            'finding': f"{finding['source_id']}#{finding['finding_id']}", 'text': text,
        }))
    return hints
