"""Read-only dependency checks for flat skill frontmatter."""

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

from ._platform import IS_MACOS, IS_WINDOWS, is_trusted_system_owner
from .staging import _open_regular


_FIELDS = {
    "commands": "command", "runtimes": "runtime", "env": "env",
    "files": "file", "mcp": "mcp",
}
_NAME = r"[A-Za-z0-9_][A-Za-z0-9_.+-]*"
_VERSION = r"[0-9]{1,6}(?:\.[0-9]{1,6}){1,2}"
_RUNTIME = re.compile(rf"({_NAME})(?:>=({_VERSION}))?")
_ENV = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_FILE = re.compile(r"(?:~/)?[A-Za-z0-9_./+ -]+")
_MCP_LIMIT = 1024 * 1024
_SYSTEM_RUNTIMES = {
    "python": rf"Python ({_VERSION})\b",
    "python3": rf"Python ({_VERSION})\b",
    "node": rf"v({_VERSION})\b",
    "go": rf"go version go({_VERSION})\b",
    "ruby": rf"ruby ({_VERSION})\b",
}


def _version(name: str, selected: str) -> tuple[int, ...] | None:
    try:
        target = Path(selected).resolve(strict=True)
        if re.fullmatch(r"python(?:3(?:\.[0-9]+)?)?", name):
            if sys.executable and target == Path(sys.executable).resolve(strict=True):
                return tuple(sys.version_info[:3])
        if name not in _SYSTEM_RUNTIMES:
            return None
        if IS_WINDOWS:
            trusted_roots = [
                Path(os.environ[k]).resolve()
                for k in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)")
                if os.environ.get(k)
            ]
            if not any(target.is_relative_to(root) for root in trusted_roots):
                return None
            output = subprocess.run(
                [str(target), "version" if name == "go" else "--version"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=2, check=True,
            ).stdout.decode("ascii", errors="replace")
            match = re.match(_SYSTEM_RUNTIMES[name], output)
            return tuple(map(int, match[1].split("."))) if match else None
        trusted_dirs = ("/usr/bin", "/bin", "/usr/local/bin", "/opt/homebrew/bin") if IS_MACOS else ("/usr/bin", "/bin", "/usr/local/bin")
        for directory in trusted_dirs:
            system = Path(directory) / name
            if not system.is_file() or system.resolve(strict=True) != target:
                continue
            # A fixed name is not trusted if it resolves into a writable tree.
            for path in (target, *target.parents):
                if not is_trusted_system_owner(path.stat()):
                    return None
            output = subprocess.run(
                [str(target), "version" if name == "go" else "--version"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env={"PATH": ":".join(trusted_dirs), "LC_ALL": "C", "GOENV": "off", "GOTOOLCHAIN": "local"},
                cwd="/", timeout=2,
                check=True,
            ).stdout.decode("ascii", errors="replace")
            match = re.match(_SYSTEM_RUNTIMES[name], output)
            if match:
                return tuple(map(int, match[1].split(".")))
    except (OSError, RuntimeError, subprocess.SubprocessError):
        pass
    return None


def _read_config(path: Path) -> dict:
    stream, _ = _open_regular(path)
    with stream as handle:
        data = handle.read(_MCP_LIMIT + 1)
    if len(data) > _MCP_LIMIT:
        raise ValueError("config exceeds limit")
    text = data.decode("utf-8")
    config = tomllib.loads(text) if path.suffix == ".toml" else json.loads(text)
    if not isinstance(config, dict):
        raise ValueError("not a config object")
    return config


def _mcp_config() -> tuple[set[str], set[str], bool]:
    ready: set[str] = set()
    disabled: set[str] = set()
    incomplete = False
    try:
        home, cwd = Path.home(), Path.cwd()
    except (OSError, RuntimeError):
        return ready, disabled, True

    def collect(config: dict, key: str, blocked: set[str]) -> None:
        nonlocal incomplete
        servers = config.get(key, {})
        if not isinstance(servers, dict):
            incomplete = True
            return
        disabled.update(blocked)
        for name, server in servers.items():
            if not isinstance(server, dict):
                incomplete = True
            elif name in blocked or server.get("enabled") is False or server.get("disabled") is True:
                disabled.add(name)
            elif any(isinstance(server.get(field), str) and server[field] for field in ("command", "url")):
                ready.add(name)
            else:
                incomplete = True

    def load(path: Path) -> dict:
        nonlocal incomplete
        try:
            return _read_config(path)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, RecursionError):
            incomplete = True
            return {}

    claude = load(home / ".claude.json")
    projects = claude.get("projects", {})
    if isinstance(projects, dict):
        project = projects.get(str(cwd))
        if project is None:
            resolved_cwd = str(cwd.resolve())
            project = projects.get(resolved_cwd)
            if project is None:
                for key, value in projects.items():
                    try:
                        if isinstance(key, str) and str(Path(key).resolve()) == resolved_cwd:
                            project = value
                            break
                    except OSError:
                        continue
            if project is None:
                project = {}
    else:
        project = None
    if not isinstance(project, dict):
        incomplete = True
        project = {}
    blocked = {
        name for config in (claude, project)
        for key in ("disabledMcpServers", "disabledMcpjsonServers")
        if isinstance(names := config.get(key), list)
        for name in names if isinstance(name, str)
    }
    collect(claude, "mcpServers", blocked)
    collect(project, "mcpServers", blocked)
    collect(load(cwd / ".mcp.json"), "mcpServers", blocked)
    collect(load(home / ".codex" / "config.toml"), "mcp_servers", set())
    return ready, disabled, incomplete


def check(frontmatter: dict) -> list[dict]:
    """Return dependency statuses; MCP readiness means configured, not connected."""
    results = []
    mcp = None
    for field, kind in _FIELDS.items():
        values = frontmatter.get(f"requires-{field}", [])
        if values == "":  # Empty bare key in the flat frontmatter parser.
            continue
        if not isinstance(values, list):
            results.append({"kind": kind, "name": "", "status": "invalid", "reason": "expected-list"})
            continue
        for value in values:
            row = {"kind": kind, "name": "", "status": "invalid"}
            results.append(row)
            if not isinstance(value, str) or not 1 <= len(value) <= 4096:
                continue
            pattern = {"runtime": _RUNTIME, "env": _ENV, "file": _FILE}.get(kind, _NAME)
            match = re.fullmatch(pattern, value)
            if not match or value != value.strip():
                continue
            row.update(name=value, status="missing")
            if kind in ("command", "runtime"):
                name = match[1] if kind == "runtime" else value
                selected = shutil.which(name)
                if selected:
                    if kind == "runtime" and (minimum := match[2]):
                        actual = _version(name, selected)
                        if actual is None:
                            row.update(status="unverified", reason="version-unavailable")
                        else:
                            expected = tuple(map(int, minimum.split(".")))
                            if (actual + (0,) * len(expected))[:len(expected)] >= expected:
                                row["status"] = "ready"
                            else:
                                row["reason"] = "version-mismatch"
                    else:
                        row["status"] = "ready"
            elif kind == "env":
                if os.environ.get(value):
                    row["status"] = "ready"
            elif kind == "file":
                try:
                    if stat.S_ISREG(Path(value).expanduser().stat().st_mode):
                        row["status"] = "ready"
                except (FileNotFoundError, NotADirectoryError):
                    pass
                except (OSError, RuntimeError):
                    row["status"] = "unverified"
            else:
                if mcp is None:
                    mcp = _mcp_config()
                ready, disabled, incomplete = mcp
                if value in ready:
                    row["status"] = "ready"
                elif value in disabled:
                    row["reason"] = "disabled"
                elif incomplete:
                    row["status"] = "unverified"
    return results
