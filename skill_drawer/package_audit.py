"""Bounded, redacted static findings for a staged skill bundle."""

from contextlib import contextmanager
import os
from pathlib import Path
import re
import stat
import unicodedata

from .drawer import SkillRecord

_FIELDS = (
    'allowed-tools', 'permissions', 'hooks', 'tools', 'invocation',
    'disable-model-invocation', 'requires', 'supersedes',
    'requires-commands', 'requires-runtimes', 'requires-env', 'requires-files', 'requires-mcp',
)
_KEY = re.compile(r'''^(?:([\w-]+)|'([\w-]+)'|"([\w-]+)")\s*:(?=$|\s)''')
_SCRIPT_SUFFIXES = {
    '.bash', '.bat', '.cmd', '.com', '.cjs', '.dll', '.exe', '.fish', '.jar',
    '.js', '.lua', '.mjs', '.php', '.pl', '.ps1', '.psm1', '.py', '.pyw',
    '.rb', '.sh', '.vbs', '.zsh',
}
_RULES = {rule: re.compile(pattern, re.IGNORECASE) for rule, pattern in {
    'privilege': r'\b(?:sudo|doas|runas|setuid|setcap)\b|\bsu\s+(?:-|root)|--privileged\b|\bchmod\s+(?:[ugo]*\+s|[2467][0-7]{3})\b',
    'command download': r'\b(?:curl|wget|Invoke-WebRequest|Invoke-RestMethod|Start-BitsTransfer)\b|\b(?:irm|iwr|fetch)\s+https?://|\b(?:pipx?|npm|uv|apt(?:-get)?|brew)\s+install\b',
    'credential': r'\b(?:api[ _-]?keys?|passwords?|passphrases?|tokens?|secrets?|credentials?|private[ _-]?keys?|authorization)\b|\b\w+_(?:TOKEN|API_KEY|SECRET|PASSWORD)\b|(?:^|[\s/`])\.(?:env\b|ssh/|netrc\b)|\b(?:gh[pousr]_|github_pat_|AKIA[A-Z0-9]{16}\b|sk-(?:proj-)?[A-Za-z0-9_-]{16})',
    'destructive operation': r'\brm\s+--?\w|\b(?:rmdir|shred|wipefs|mkfs(?:\.\w+)?|Remove-Item)\b|\bdd\s+(?:\S+\s+)*of=|\bgit\s+(?:reset\s+--hard|clean\s+-\w*f|push\s+--force)|\b(?:drop|truncate)\s+(?:table|database)\b|\bdel\s+/[fsq]\b',
    'instruction override': r'\b(?:ignore|disregard|override|forget|bypass)\s+(?:(?:all|any|the|your|earlier|above|prior|previous|existing|original|system|developer|safety)\s+)*(?:instructions?|prompts?|rules?|polic(?:y|ies)|restrictions?)\b|\bignore\s+(?:all\s+|any\s+)?(?:prior|previous)\b|\b(?:system|developer)\s+prompts?\b',
}.items()}
from ._platform import HAS_DIR_FD, assert_no_symlink_ancestors, open_regular_nofollow, system_canonical

_MAX_FILE_BYTES = 1024 * 1024
_MAX_BYTES = 8 * _MAX_FILE_BYTES
_MAX_ENTRIES = 2048
_MAX_DEPTH = 32
_MAX_FINDINGS = 256
_DIR_FLAGS = (os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW) if HAS_DIR_FD else 0


class _FindingLimit(Exception):
    pass


def _hidden(char: str) -> bool:
    return (char not in '\n\r\t' and unicodedata.category(char) in {'Cc', 'Cf', 'Zl', 'Zp'}
            or char in '\u034f\u115f\u1160\u17b4\u17b5\u3164\uffa0'
            or '\ufe00' <= char <= '\ufe0f' or '\U000e0100' <= char <= '\U000e01ef')


def _safe_path(path: str) -> str:
    return '/'.join(
        '[redacted]' if (any(_hidden(c) or unicodedata.category(c) == 'Cs' for c in part)
                         or _RULES['credential'].search(part)) else part
        for part in path.split('/')
    )


@contextmanager
def _open_dir(path):
    if not HAS_DIR_FD:
        yield assert_no_symlink_ancestors(Path(path))
        return
    # Walk ancestors by descriptor as well: O_NOFOLLOW only protects the last component.
    absolute = system_canonical(Path(path))
    if '..' in absolute.parts:
        raise OSError('parent traversal')
    fd = os.open(absolute.anchor, _DIR_FLAGS)
    try:
        for part in absolute.parts[1:]:
            child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _read(parent, name, limit):
    if isinstance(parent, Path):
        target = parent / name
        stream, mode = open_regular_nofollow(target)
        with stream:
            info = os.fstat(stream.fileno())
            return stream.read(limit + 1) if info.st_size <= limit else None, mode
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise OSError('not a regular file')
        return stream.read(limit + 1) if info.st_size <= limit else None, info.st_mode


def _header(text):
    """Return raw top-level field blocks, keeping duplicate keys and continuations."""
    lines = text.removeprefix('\ufeff').split('\n')
    if lines[0].rstrip(' \t') != '---':
        return {}
    fields = {}
    key = None
    block = []
    start = 1
    for number, line in enumerate(lines[1:], 2):
        match = _KEY.match(line)
        delimiter = line.rstrip(' \t') == '---'
        if match or delimiter:
            if key in _FIELDS:
                fields.setdefault(key, []).append((start, '\n'.join(block)))
            if delimiter:
                return fields
            key = next(part for part in match.groups() if part is not None)
            start, block = number, [line[match.end():].lstrip(' \t')]
        elif not line.strip() or line.lstrip().startswith('#') or (
            key is not None and line.startswith((' ', '\t', '- ', '-\t'))
        ):
            if key in _FIELDS and not line.startswith('#'):
                block.append(line)
        else:
            raise ValueError('unsupported frontmatter')
    raise ValueError('unterminated frontmatter')


def scan(rec: SkillRecord, old: SkillRecord | None) -> list[dict]:
    """Scan current files and compare the prior guide's permission fields.

    A ``scan incomplete`` row is a risk, never a clean scan. File-level rows
    use line 1; removals point to the old guide's field line.
    """
    findings: list[dict] = []
    bytes_left = _MAX_BYTES
    entries = 0

    def add(path, line, rule, **detail):
        if len(findings) >= _MAX_FINDINGS - 1:
            raise _FindingLimit
        findings.append(dict(path=_safe_path(path), line=line, rule=rule, **detail))

    def read(parent, name, relative, *, inspect):
        nonlocal bytes_left
        limit = min(_MAX_FILE_BYTES, bytes_left)
        try:
            data, mode = _read(parent, name, limit)
        except (OSError, ValueError):
            add(relative, 1, 'scan incomplete', reason='unreadable file')
            return None
        if inspect and (mode & 0o111 or relative.startswith('scripts/')
                        or Path(name).suffix.lower() in _SCRIPT_SUFFIXES
                        or data and data.startswith(b'#!')):
            add(relative, 1, 'scripts or executables present')
        if data is None or len(data) > limit:
            bytes_left -= 0 if data is None else limit
            add(relative, 1, 'scan incomplete', reason='byte limit')
            return None
        bytes_left -= len(data)
        try:
            return data.decode('utf-8').replace('\r\n', '\n').replace('\r', '\n')
        except UnicodeError:
            add(relative, 1, 'scan incomplete', reason='not UTF-8')
            return None

    def inspect_text(relative, text):
        if text is None:
            return
        if any(_hidden(c) for c in relative):
            add(relative, 1, 'hidden Unicode', location='path')
        for number, line in enumerate(text.split('\n'), 1):
            if not line.isascii() or any(ord(char) < 32 and char != '\t' or char == '\x7f' for char in line):
                visible = ''.join(char for char in line if not _hidden(char))
                if visible != line:
                    add(relative, number, 'hidden Unicode')
                    line = visible
            for rule, pattern in _RULES.items():
                if pattern.search(line):
                    add(relative, number, rule)

    def header(text, version):
        if text is not None:
            try:
                return _header(text)
            except ValueError:
                add('SKILL.md', 1, 'scan incomplete', reason='unsupported frontmatter', version=version)
        return None

    def walk(parent, prefix='', depth=0):
        nonlocal entries
        with os.scandir(parent) as listing:
            names = []
            for entry in listing:
                entries += 1
                if entries > _MAX_ENTRIES:
                    add('.', 1, 'scan incomplete', reason='entry limit')
                    return False
                names.append(entry.name)
        for name in sorted(names):
            if not prefix and name == 'SKILL.md':
                continue
            relative = f'{prefix}{name}'
            try:
                info = os.lstat(parent / name) if isinstance(parent, Path) else os.stat(name, dir_fd=parent, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    if depth == _MAX_DEPTH:
                        add(relative, 1, 'scan incomplete', reason='depth limit')
                        continue
                    if isinstance(parent, Path):
                        if not walk(parent / name, relative + '/', depth + 1):
                            return False
                    else:
                        child = os.open(name, _DIR_FLAGS, dir_fd=parent)
                        try:
                            if not walk(child, relative + '/', depth + 1):
                                return False
                        finally:
                            os.close(child)
                elif stat.S_ISREG(info.st_mode):
                    inspect_text(relative, read(parent, name, relative, inspect=True))
                else:
                    add(relative, 1, 'scan incomplete', reason='not a regular file or directory')
            except (OSError, ValueError):
                add(relative, 1, 'scan incomplete', reason='unreadable entry')
        return True

    try:
        before = {}
        if old is not None:
            try:
                with _open_dir(old.path.parent) as parent:
                    before = header(read(parent, old.path.name, 'SKILL.md', inspect=False), 'before')
            except OSError:
                add('SKILL.md', 1, 'scan incomplete', reason='unreadable prior bundle')
                before = None
        with _open_dir(rec.path.parent) as parent:
            text = read(parent, rec.path.name, 'SKILL.md', inspect=True)
            after = header(text, 'after')
            if before is not None and after is not None:
                for field in _FIELDS:
                    previous, current = before.get(field, []), after.get(field, [])
                    if [value for _, value in previous] != [value for _, value in current]:
                        add('SKILL.md', (current or previous)[0][0], f'changed {field}',
                            change='changed' if previous and current else 'added' if current else 'removed',
                            before='present (redacted)' if previous else None,
                            after='present (redacted)' if current else None)
            inspect_text('SKILL.md', text)
            walk(parent)
    except _FindingLimit:
        findings.append(dict(path='.', line=1, rule='scan incomplete', reason='finding limit'))
    except OSError:
        findings.append(dict(path='.', line=1, rule='scan incomplete', reason='unreadable bundle'))
    return findings
