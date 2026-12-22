"""Install the router and optional prompt hooks without adopting existing files."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import stat
import tempfile
from importlib.resources import files
from pathlib import Path

from ._platform import config_home, is_trusted_system_link, safe_chmod
from .drawer import _render_router

_HOOK = "skill-drawer-preflight"
_RULE = "skill-drawer-navigation.md"


def _t3_agy_roots(home: Path) -> list[Path]:
    base = home / ".t3/userdata/providers/antigravity"
    if not base.is_dir() or base.is_symlink():
        return []
    roots = []
    for entry in sorted(base.iterdir(), key=lambda p: p.name):
        if not entry.is_dir() or entry.is_symlink():
            continue
        cfg = entry / "config"
        if cfg.is_dir() and not cfg.is_symlink():
            roots.append(cfg)
    return roots


def _agy_roots(home: Path) -> list[Path]:
    return [home / ".gemini/config", *_t3_agy_roots(home)]


def _roots() -> dict[str, Path]:
    home = Path.home().resolve()
    return {
        "omp": home / ".omp/agent",
        "agy": home / ".gemini/config",
        "claude": home / ".claude",
        "codex": home / ".codex",
        "generic": home / ".agents",
    }


def detect() -> list[str]:
    """Detect existing harness directories or executables, without creating anything."""
    home = Path.home().resolve()
    commands = {"omp": "omp", "agy": "agy", "claude": "claude", "codex": "codex"}
    detected = []
    for agent, root in _roots().items():
        if root.is_dir() or (agent in commands and shutil.which(commands[agent])):
            detected.append(agent)
        elif agent == "agy" and _t3_agy_roots(home):
            detected.append(agent)
    return detected


def _shares_target(path: Path, seen_targets: set[Path]) -> bool:
    if not path.is_symlink():
        return False
    try:
        return path.resolve() in seen_targets
    except OSError:
        return False


def _is_legacy_router_symlink(path: Path) -> bool:
    if not path.is_symlink() or path.name != "skill-drawer":
        return False
    try:
        parts = path.readlink().parts
    except OSError:
        return False
    return parts[-2:] == ("router-skill", "skill-drawer")


def _is_legacy_rule_symlink(path: Path, home: Path) -> bool:
    if not path.is_symlink() or path.name != _RULE:
        return False
    try:
        return path.resolve() == (home / ".gemini/config/rules" / _RULE).resolve()
    except OSError:
        return False


def _is_known_rule_file(raw: bytes) -> bool:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return (
        "skill-drawer" in text
        and " resolve" in text
        and ("Use preflight first" in text or "trigger: always_on" in text or "alwaysApply: true" in text)
    )


def _is_known_omp_extension(raw: bytes) -> bool:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return "skill-drawer-preflight" in text and "skillDrawerPreflight" in text


def _is_legacy_hook_entry(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    pre = entry.get("PreInvocation")
    if not isinstance(pre, list) or not pre:
        return False
    for item in pre:
        if not isinstance(item, dict):
            return False
        cmd = item.get("command")
        if not isinstance(cmd, str):
            return False
        if not ("preflight" in cmd and ("skill-drawer" in cmd or "saved-sync skill" in cmd)):
            return False
    return True


def _agy_targets(home: Path) -> tuple[list[tuple[Path, Path]], list[Path], list[Path]]:
    """Return deduplicated (skill_md, ref_md), rule paths, and hooks.json paths across AGY + T3 profiles."""
    skill_pairs: list[tuple[Path, Path]] = []
    rule_paths: list[Path] = []
    hook_paths: list[Path] = []
    seen_skills: set[Path] = set()
    seen_rules: set[Path] = set()
    seen_hooks: set[Path] = set()
    for root in _agy_roots(home):
        skills_dir = root / "skills"
        if not _shares_target(skills_dir, seen_skills):
            router = skills_dir / "skill-drawer"
            skill_pairs.append((router / "SKILL.md", router / "references/authoring-and-maintenance.md"))
            try:
                seen_skills.add(skills_dir.resolve())
            except OSError:
                pass
        rules_dir = root / "rules"
        if not _shares_target(rules_dir, seen_rules):
            rule_paths.append(rules_dir / _RULE)
            try:
                seen_rules.add(rules_dir.resolve())
            except OSError:
                pass
        hook_file = root / "hooks.json"
        if not _shares_target(hook_file, seen_hooks):
            hook_paths.append(hook_file)
            try:
                seen_hooks.add(hook_file.resolve())
            except OSError:
                pass
    return skill_pairs, rule_paths, hook_paths


def _legacy_symlink_parent(path: Path) -> Path | None:
    for parent in reversed(path.parents):
        if _is_legacy_router_symlink(parent):
            return parent
    return None


def _agy_drawer_symlinks(agy_skill_pairs: list[tuple[Path, Path]], state: Path) -> list[tuple[Path, Path]]:
    """Find symlinks inside AGY skills dirs pointing into state/skill-drawer/drawers (blocked by AGY read_file)."""
    drawers_root = (state / "skill-drawer/drawers").resolve()
    found: list[tuple[Path, Path]] = []
    seen: set[Path] = set()
    for skill_md, _ in agy_skill_pairs:
        skills_dir = skill_md.parent.parent
        if not skills_dir.is_dir() or skills_dir in seen:
            continue
        seen.add(skills_dir)
        for entry in sorted(skills_dir.iterdir(), key=lambda p: p.name):
            if not entry.is_symlink() or entry.name == "skill-drawer":
                continue
            try:
                target = entry.resolve(strict=True)
            except OSError:
                continue
            if target.is_dir() and target.is_relative_to(drawers_root):
                found.append((entry, target))
    return found

def _asset(name: str) -> str:
    asset = files("skill_drawer") / "integrations" / name
    if not asset.is_file():  # Source checkouts keep wheel resources at the repository root.
        asset = Path(__file__).parent.parent / "integrations" / name
    return asset.read_text(encoding="utf-8")


def _ledger_path() -> Path:
    return config_home().absolute() / "skill-drawer/integrations.json"


def _guard(path: Path) -> None:
    for parent in reversed(path.parents):
        try:
            mode = parent.lstat().st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(mode) and not is_trusted_system_link(parent):
            raise ValueError(f"foreign directory or symlink: {parent}")


def _read(path: Path) -> bytes | None:
    _guard(path)
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise ValueError(f"foreign file or symlink: {path}")
    return path.read_bytes()


def _object(raw: bytes | None, path: Path) -> dict:
    def pairs(items):
        result = dict(items)
        if len(result) != len(items):
            raise ValueError("duplicate keys")
        return result

    def invalid_constant(value):
        raise ValueError(f"invalid JSON constant {value}")

    if raw is None:
        return {}
    try:
        value = json.loads(raw, object_pairs_hook=pairs, parse_constant=invalid_constant)
        if isinstance(value, dict):
            return value
    except ValueError:
        pass
    raise ValueError(f"expected an unambiguous JSON object: {path}")


def _json(value: dict) -> bytes:
    return (json.dumps(value, indent=2) + "\n").encode()


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _apply(path: Path, before: bytes | None, after: bytes | None) -> None:
    if _read(path) != before:
        raise ValueError(f"changed during integration operation: {path}")
    if after is None:
        path.unlink()
        return
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(after)
            stream.close()
            if before is None:
                os.link(temporary, path)  # Do not replace a path created after planning.
            else:
                safe_chmod(temporary, stat.S_IMODE(path.stat().st_mode))
                temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _plan(agents, executable, state, auto_preflight, *, dry_run, remove=False, adopt=False) -> dict:
    home = Path.home().resolve()
    roots = _roots()
    agy_roots = _agy_roots(home)
    result = {
        "conflicts": [],
        "changes": [],
        "agents": list(agents),
        "agy_roots": [str(r) for r in agy_roots],
    }
    conflicts = result["conflicts"]
    for agent in agents:
        if agent not in roots:
            conflicts.append(f"unknown agent: {agent}")
    if conflicts:
        return result

    ledger = _ledger_path()
    try:
        original = _read(ledger)
        records = _object(original, ledger)
    except (OSError, ValueError) as error:
        conflicts.append(str(error))
        return result

    pending = []
    unlink_symlinks: list[Path] = []
    all_files: dict[str, list[Path]] = {}
    for agent, root in roots.items():
        if agent == "agy":
            continue
        router = root / "skills/skill-drawer"
        all_files[agent] = [router / "SKILL.md", router / "references/authoring-and-maintenance.md"]
    all_files["omp"] += [roots["omp"] / "rules" / _RULE, roots["omp"] / "extensions" / f"{_HOOK}.ts"]

    agy_skill_pairs, agy_rule_paths, agy_hook_paths = _agy_targets(home)
    all_files["agy"] = [p for pair in agy_skill_pairs for p in pair] + list(agy_rule_paths)

    def _is_agy_hook_key(key: str) -> bool:
        p = Path(key)
        if p.name != "hooks.json":
            return False
        if p in agy_hook_paths:
            return True
        # Also recognize previously recorded T3 Antigravity profile hooks.json paths.
        try:
            rel = p.relative_to(home / ".t3/userdata/providers/antigravity")
            return len(rel.parts) == 3 and rel.parts[1:] == ("config", "hooks.json")
        except ValueError:
            return False

    def _is_t3_agy_file_key(key: str) -> bool:
        p = Path(key)
        try:
            rel = p.relative_to(home / ".t3/userdata/providers/antigravity")
        except ValueError:
            return False
        return len(rel.parts) >= 4 and rel.parts[1] == "config" and (
            rel.parts[2:] == ("rules", _RULE)
            or rel.parts[2:] == ("skills", "skill-drawer", "SKILL.md")
            or rel.parts[2:] == ("skills", "skill-drawer", "references", "authoring-and-maintenance.md")
        )

    allowed = {str(path) for paths in all_files.values() for path in paths}
    for key, value in records.items():
        if _is_agy_hook_key(key):
            continue
        if (key not in allowed and not _is_t3_agy_file_key(key)) or not isinstance(value, str):
            conflicts.append(f"unexpected ownership record: {ledger}")
            return result

    def stage(path, before, after):
        if before != after:
            pending.append((path, before, after))
            verb = "remove" if after is None else "install" if before is None else "update"
            result["changes"].append(f"{verb} {path}")

    desired: dict[Path, bytes | None] = {}
    command = ""
    if not remove and agents:
        argv = [str(executable.absolute()), "--state", str(state.absolute())]
        command = shlex.join(argv)
        router_md, reference = _render_router(command)
        for agent in dict.fromkeys(agents):
            if agent == "agy":
                for skill, ref in agy_skill_pairs:
                    desired[skill] = router_md.encode()
                    desired[ref] = reference.encode()
                rule = _asset("agy-rule.md")
                if not auto_preflight:
                    rule = rule.replace("Use preflight first, but verify any auto-loaded guide matches the primary deliverable (not just a side platform, file format, or sub-step). ", "", 1)
                    rule = rule.replace("Use preflight first. ", "", 1)
                rule_bytes = (
                    rule.replace("`skill-drawer resolve", f"`{command} resolve")
                    .replace("`skill-drawer find", f"`{command} find")
                    .encode()
                )
                for rule_path in agy_rule_paths:
                    desired[rule_path] = rule_bytes
                continue
            skill, ref, *extra = all_files[agent]
            desired[skill] = router_md.encode()
            desired[ref] = reference.encode()
            if extra:
                rule = _asset(f"{agent}-rule.md")
                if not auto_preflight:
                    rule = rule.replace("Use preflight first, but verify any auto-loaded guide matches the primary deliverable (not just a side platform, file format, or sub-step). ", "", 1)
                    rule = rule.replace("Use preflight first. ", "", 1)
                desired[extra[0]] = (
                    rule.replace("`skill-drawer resolve", f"`{command} resolve")
                    .replace("`skill-drawer find", f"`{command} find")
                    .encode()
                )
            if agent == "omp":
                extension = _asset(f"{_HOOK}.ts") if auto_preflight else None
                desired[extra[1]] = (extension.replace(
                    '[join(home, ".local/bin/skill-drawer"), "preflight", "--format", "omp-json"]',
                    json.dumps([*argv, "preflight", "--format", "omp-json"]), 1,
                ).encode() if extension is not None else None)
    elif remove:
        desired = {Path(key): None for key in records if not _is_agy_hook_key(key)}

    for path, after in desired.items():
        key = str(path)
        if after is None and key not in records:
            continue
        try:
            legacy_dir_link = _legacy_symlink_parent(path) if (adopt and after is not None) else None
            if legacy_dir_link is not None:
                if legacy_dir_link not in unlink_symlinks:
                    unlink_symlinks.append(legacy_dir_link)
                    result["changes"].append(f"replace-symlink {legacy_dir_link}")
                before = None
            elif adopt and after is not None and _is_legacy_rule_symlink(path, home):
                if path not in unlink_symlinks:
                    unlink_symlinks.append(path)
                    result["changes"].append(f"replace-symlink {path}")
                before = None
            else:
                before = _read(path)
                if before is not None and records.get(key) != _digest(before):
                    can_adopt = (
                        adopt
                        and after is not None
                        and (
                            before == after
                            or (path.name == _RULE and _is_known_rule_file(before))
                            or (path.name == f"{_HOOK}.ts" and _is_known_omp_extension(before))
                        )
                    )
                    if not can_adopt:
                        raise ValueError(f"unowned or modified file: {path}")
            stage(path, before, after)
            if after is None:
                records.pop(key, None)
            else:
                records[key] = _digest(after)
        except (OSError, ValueError) as error:
            conflicts.append(str(error))

    enable_hook = not remove and "agy" in agents and auto_preflight
    managed_hook_paths: list[Path] = []
    seen_hp: set[str] = set()
    for hp in agy_hook_paths:
        if str(hp) not in seen_hp:
            managed_hook_paths.append(hp)
            seen_hp.add(str(hp))
    for key in list(records):
        if _is_agy_hook_key(key) and key not in seen_hp:
            managed_hook_paths.append(Path(key))
            seen_hp.add(key)

    for hook_path in managed_hook_paths:
        hook_key = str(hook_path)
        if not (enable_hook or ((remove or "agy" in agents) and hook_key in records)):
            continue
        try:
            before = _read(hook_path)
            config = _object(before, hook_path)
            owned = records.get(hook_key)
            if hook_key in records and (not isinstance(owned, dict)
                                        or not isinstance(owned.get("created"), bool)
                                        or not isinstance(owned.get("entry"), dict)):
                raise ValueError(f"invalid hook ownership record: {ledger}")
            if _HOOK in config and (owned is None or config[_HOOK] != owned["entry"]):
                if not (adopt and enable_hook and _is_legacy_hook_entry(config[_HOOK])):
                    raise ValueError(f"unowned or modified {_HOOK} entry: {hook_path}")
            if enable_hook:
                hook = {"PreInvocation": [{"type": "command", "timeout": 2,
                                           "command": command + " preflight --format agy-hook"}]}
                if config.get(_HOOK) != hook:
                    config[_HOOK] = hook
                    stage(hook_path, before, _json(config))
                records[hook_key] = {"entry": hook, "created": owned["created"] if owned else before is None}
            else:
                if _HOOK in config:
                    del config[_HOOK]
                    stage(hook_path, before, None if owned and owned["created"] and not config else _json(config))
                records.pop(hook_key, None)
        except (OSError, ValueError) as error:
            conflicts.append(str(error))

    materialize_links: list[tuple[Path, Path]] = []
    if not remove and adopt and "agy" in agents and state is not None:
        materialize_links = _agy_drawer_symlinks(agy_skill_pairs, state)
        for link_path, _ in materialize_links:
            result["changes"].append(f"materialize-skill {link_path}")

    if not dry_run and (remove or not conflicts):
        updated = _json(records) if records else None
        if updated != original or pending or unlink_symlinks or materialize_links:
            try:
                if _read(ledger) != original:
                    raise ValueError(f"changed during integration operation: {ledger}")
                for link in unlink_symlinks:
                    if link.is_symlink():
                        link.unlink()
                for path, before, after in pending:
                    _apply(path, before, after)
                for link_path, target_dir in materialize_links:
                    if link_path.is_symlink():
                        tmp_dir = link_path.parent / f".{link_path.name}.materialize"
                        if tmp_dir.exists():
                            shutil.rmtree(tmp_dir)
                        shutil.copytree(target_dir, tmp_dir, symlinks=False)
                        link_path.unlink()
                        tmp_dir.rename(link_path)
                if updated != original:
                    _apply(ledger, original, updated)
            except (OSError, ValueError) as error:
                conflicts.append(str(error))
    return result


def default_executable() -> Path:
    found = shutil.which("skill-drawer")
    if found:
        return Path(found)
    return Path.home() / ".local/bin/skill-drawer"


def install(
    agents: list[str],
    executable: Path,
    state: Path,
    auto_preflight: bool,
    *,
    dry_run: bool = False,
    adopt: bool = False,
) -> dict:
    """Install selected integrations only if their full write plan has no collisions."""
    return _plan(agents, executable, state, auto_preflight, dry_run=dry_run, adopt=adopt)


def status(
    agents: list[str],
    executable: Path,
    state: Path,
    auto_preflight: bool,
    *,
    adopt: bool = False,
) -> dict:
    """Report conflicts and changes needed for the requested configuration, without writing."""
    return _plan(agents, executable, state, auto_preflight, dry_run=True, adopt=adopt)


def uninstall(*, dry_run: bool = False) -> dict:
    """Remove unchanged owned integrations, preserving foreign files and hook entries."""
    return _plan([], None, None, False, dry_run=dry_run, remove=True)


def sync_installed(state: Path, *, executable: Path | None = None, adopt: bool = False) -> dict | None:
    """Re-sync managed integrations if an ownership ledger already exists for this state."""
    if not _ledger_path().exists():
        return None
    from . import settings

    cfg = settings.load()
    configured_state = Path(cfg["state"]) if cfg["state"] else settings.default_state_dir()
    if state.resolve() != configured_state.resolve():
        return None
    agents = cfg["agents"] or detect()
    if not agents:
        return None
    return install(
        agents,
        executable or default_executable(),
        state,
        cfg["auto_preflight"],
        dry_run=False,
        adopt=adopt,
    )
