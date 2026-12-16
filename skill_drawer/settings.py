"""User preferences with explicit, process-local overrides."""

import fcntl
import json
from math import isfinite
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import tomllib


_DEFAULTS = {
    'profile': 'semantic',
    'state': '',
    'agents': [],
    'auto_preflight': True,
    'budget': 1_800,
    'max_skills': 2,
    'review_backend': 'auto',
    'review_model': '',
    'review_tokens': 40_000,
    'review_usd': 0.5,
    'calendar': 'Sun *-*-* 03:30:00',
    'watch_dirs': [],
}
_AGENTS = {'omp', 'agy', 'claude', 'codex', 'generic'}
_OVERRIDES: dict = {}


def path() -> Path:
    home = os.environ.get('XDG_CONFIG_HOME')
    root = Path(home) if home and Path(home).is_absolute() else Path.home() / '.config'
    return root / 'skill-drawer' / 'config.toml'


def default_state_dir() -> Path:
    """Use ~/.local/state/skill-drawer for new standalone installs; preserve existing ig-sync state if present."""
    state_home = os.environ.get('XDG_STATE_HOME')
    base = Path(state_home) if state_home and Path(state_home).is_absolute() else Path.home() / '.local' / 'state'
    legacy = base / 'ig-sync'
    if legacy.exists():
        return legacy
    return base / 'skill-drawer'


def _text(value):
    return isinstance(value, str) and (not value or value.isprintable())


def _validate(values):
    for key, value in values.items():
        if key not in _DEFAULTS:
            raise ValueError(f'unknown setting: {key}')
        match key:
            case 'profile':
                valid = value in ('core', 'semantic', 'full')
            case 'state':
                valid = _text(value) and (not value or Path(value).is_absolute())
            case 'agents':
                valid = (isinstance(value, list) and all(isinstance(a, str) and a in _AGENTS for a in value)
                         and len(set(value)) == len(value))
            case 'auto_preflight':
                valid = type(value) is bool
            case 'budget' | 'review_tokens':
                valid = type(value) is int and 0 < value <= 2**63 - 1
            case 'max_skills':
                valid = type(value) is int and 1 <= value <= 8
            case 'review_backend':
                valid = value in ('auto', 'omp', 'agy', 'openai', 'google', 'openrouter', 'api')
            case 'review_model':
                valid = _text(value) and (not value or (value.strip() == value and not value.startswith('-')))
            case 'review_usd':
                valid = (type(value) in (float, int) and 0 <= value and
                         (isfinite(value) if type(value) is float else value <= 2**63 - 1))
            case 'calendar':
                valid = _text(value) and bool(value.strip()) and '%' not in value
            case 'watch_dirs':
                valid = isinstance(value, list) and all(_text(p) and p.strip() for p in value)
        if not valid:
            raise ValueError(f'invalid setting: {key}')
    return {key: value.copy() if isinstance(value, list) else float(value) if key == 'review_usd' else value
            for key, value in values.items()}


def _read(config: Path) -> dict:
    try:
        with config.open('rb') as source:
            return _validate(tomllib.load(source))
    except FileNotFoundError:
        return {}
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        raise ValueError(f'invalid TOML in {config}') from None


def load() -> dict:
    """Return defaults, the user's saved settings, and process overrides in precedence order."""
    return _validate(_DEFAULTS | _read(path()) | _OVERRIDES)


def configure(**overrides) -> None:
    """Set process-local overrides; no arguments clear them."""
    if overrides:
        _OVERRIDES.update(_validate(overrides))
    else:
        _OVERRIDES.clear()


def watch_dirs(fallback=()) -> list[Path]:
    """Use legacy watch directories only until a watch list is explicitly configured."""
    values = _read(path()) | _OVERRIDES
    return [Path(p) for p in values.get('watch_dirs', fallback)]


def save(changes: dict) -> None:
    """Update only the named settings, atomically, without persisting process overrides."""
    changes = _validate(changes)
    config = path()
    config.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    lock = os.open(config.with_suffix('.lock'), os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock, 'w') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        if config.is_symlink():
            raise ValueError(f'linked config file: {config}')
        values = _read(config) | changes
        content = ''.join(f'{key} = {json.dumps(value, ensure_ascii=False)}\n' for key, value in values.items())
        # JSON scalars/arrays are TOML literals for the validated setting types.
        temp = None
        try:
            with NamedTemporaryFile(mode='w', encoding='utf-8', dir=config.parent, prefix='.config-', delete=False) as out:
                temp = Path(out.name)
                out.write(content)
                out.flush()
                os.fsync(out.fileno())
            temp.replace(config)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
