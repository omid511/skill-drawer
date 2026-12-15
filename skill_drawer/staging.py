"""Local proposal snapshots. Callers hold the Drawer lock and approve exact revisions."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

from .drawer import (
    _MAX_SKILLS_PER_SUBCATEGORY,
    _MAX_SUBCATEGORIES_PER_DOMAIN,
    SkillRecord,
    _publish_bundle,
    _validate_slug,
    drawer_root,
    load_skill_file,
    rebuild_indexes,
)


def _json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _directory(path: Path) -> bool:
    if path.resolve() != path.absolute():
        raise ValueError(f"linked directory path: {path}")
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(mode):
        raise ValueError(f"not a directory: {path}")
    return True


def _open_regular(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        mode = os.fstat(fd).st_mode
        if not stat.S_ISREG(mode):
            raise ValueError(f"not a regular file: {path}")
        return os.fdopen(fd, "rb"), mode
    except BaseException:
        os.close(fd)
        raise


def _bundle(source: Path, destination: Path | None = None) -> str:
    """Hash framed paths, types, executable bits and file digests; optionally snapshot."""
    if not _directory(source):
        raise ValueError(f"missing bundle: {source}")
    digest = hashlib.sha256()
    has_guide = False

    def visit(directory: Path) -> None:
        nonlocal has_guide
        for path in sorted(directory.iterdir()):
            relative = path.relative_to(source)
            dest = destination / relative if destination is not None else None
            mode = path.lstat().st_mode
            if stat.S_ISDIR(mode):
                digest.update(_json(["directory", relative.as_posix()]))
                if dest is not None:
                    dest.mkdir(mode=0o700)
                visit(path)
                continue
            if not stat.S_ISREG(mode):
                raise ValueError(f"not a regular bundle file: {path}")
            stream, mode = _open_regular(path)
            executable = mode & 0o111
            with stream:
                file_digest = hashlib.sha256()
                if dest is None:
                    file_digest = hashlib.file_digest(stream, "sha256")
                else:
                    with dest.open("xb") as output:
                        while chunk := stream.read(1024 * 1024):
                            file_digest.update(chunk)
                            output.write(chunk)
                        os.fchmod(output.fileno(), 0o600 | executable)
            digest.update(_json(["file", relative.as_posix(), executable, file_digest.hexdigest()]))
            has_guide |= relative.parts == ("SKILL.md",)

    visit(source)
    if not has_guide:
        raise ValueError(f"missing SKILL.md: {source}")
    return digest.hexdigest()


def _target(state: Path, ticket: dict) -> Path:
    return drawer_root(state) / "drawers" / _validate_slug(ticket["domain"], "domain") / _validate_slug(
        ticket["subcategory"], "subcategory"
    ) / _validate_slug(ticket["slug"])


def _base(target: Path) -> str | None:
    return _bundle(target) if _directory(target) else None


def _record(directory: Path, ticket: dict) -> SkillRecord:
    record = load_skill_file(
        directory / "SKILL.md", root=directory.parent,
        inferred_domain=ticket["domain"], inferred_subcategory=ticket["subcategory"],
    )
    if (record.slug, record.domain, record.subcategory) != (
        ticket["slug"], ticket["domain"], ticket["subcategory"],
    ):
        raise ValueError("proposal guide identity does not match the ticket")
    return record


def _result(ticket: dict, guide: Path) -> dict:
    return {
        "revision": ticket["revision"], "slug": ticket["slug"],
        "location": "/".join(ticket[key] for key in ("domain", "subcategory", "slug")),
        "skill": str(guide),
    }


def stage(state: Path, rec: SkillRecord, *, kind: str, force: bool = False,
          inputs: dict | None = None) -> dict:
    """Snapshot a built bundle without making it discoverable as an active guide."""
    if not isinstance(kind, str) or not kind or type(force) is not bool:
        raise ValueError("invalid proposal kind or force flag")
    if inputs is not None and not isinstance(inputs, dict):
        raise ValueError("proposal inputs must be a JSON object")
    if rec.path.name != "SKILL.md":
        raise ValueError("proposal source must be a SKILL.md bundle")
    ticket = {"slug": rec.slug, "domain": rec.domain, "subcategory": rec.subcategory,
              "kind": kind, "force": force, "inputs": inputs if inputs is not None else {},
              "generation": uuid4().hex}
    target = _target(state, ticket)
    proposals = state / "skill-proposals"
    _directory(proposals)
    directory = proposals / rec.slug
    if _directory(directory):
        raise FileExistsError(f"pending proposal for {rec.slug}; discard its revision first")
    ticket["base_digest"] = _base(target)
    if ticket["base_digest"] is not None and not force:
        raise FileExistsError(f"active guide already exists: {target}")

    proposals.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=proposals, prefix=".stage-") as temp:
        draft = Path(temp) / "proposal"
        bundle = draft / rec.slug
        bundle.mkdir(parents=True, mode=0o700)
        ticket["bundle_digest"] = _bundle(rec.path.parent, bundle)
        _record(bundle, ticket)
        ticket["revision"] = hashlib.sha256(_json(ticket)).hexdigest()
        (draft / "ticket.json").write_bytes(_json(ticket))
        draft.rename(directory)
    return {"staged": True, **_result(ticket, directory / rec.slug / "SKILL.md")}


def _read_ticket(directory: Path) -> dict:
    if not _directory(directory):
        raise ValueError(f"no pending proposal for {directory.name}")
    path = directory / "ticket.json"
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"not a regular proposal ticket: {path}")
    stream, _ = _open_regular(path)
    with stream:
        ticket = json.load(stream)
    if not isinstance(ticket, dict) or ticket.get("slug") != directory.name:
        raise ValueError("proposal ticket slug mismatch")
    revision = ticket.pop("revision", None)
    if revision != hashlib.sha256(_json(ticket)).hexdigest():
        raise ValueError("proposal ticket revision mismatch")
    ticket["revision"] = revision
    return ticket


def _proposals(state: Path) -> Iterator[Path]:
    root = state / "skill-proposals"
    if _directory(root):
        for path in sorted(root.iterdir()):
            if not path.name.startswith(".stage-"):
                _validate_slug(path.name)
                yield path


def _evidence(state: Path, revision: str) -> Path:
    directory = state / "skill-sources" / revision
    _directory(directory)
    return directory


def _pending_bundle(state: Path, directory: Path, ticket: dict) -> Path:
    bundle = directory / ticket["slug"]
    return bundle if _directory(bundle) else _evidence(state, ticket["revision"]) / ticket["slug"]


def _identity(directory: Path) -> list[int] | None:
    if not _directory(directory):
        return None
    info = directory.stat()
    return [info.st_dev, info.st_ino, info.st_mtime_ns]


def _activation_identity(marker: Path) -> list[int] | None:
    try:
        stream, _ = _open_regular(marker)
    except FileNotFoundError:
        return None
    with stream:
        identity = json.load(stream)
    if not isinstance(identity, list) or len(identity) != 3 or any(type(value) is not int for value in identity):
        raise ValueError("invalid proposal activation marker")
    return identity


def pending(state: Path) -> Iterator[tuple[dict, SkillRecord]]:
    """Yield the verified ticket and guide for each pending proposal."""
    for directory in _proposals(state):
        ticket = _read_ticket(directory)
        bundle = _pending_bundle(state, directory, ticket)
        if _bundle(bundle) != ticket["bundle_digest"]:
            raise ValueError(f"proposal bundle changed: {ticket['slug']}")
        yield ticket, _record(bundle, ticket)


def discard(state: Path, revision: str) -> bool:
    """Cancel exactly this pending revision, even if its bundle was edited."""
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision):
        raise ValueError("invalid proposal revision")
    for directory in _proposals(state):
        if _read_ticket(directory)["revision"] == revision:
            evidence = _evidence(state, revision)
            if _activation_identity(evidence / "activation.json") is not None:
                raise ValueError("publication already started; retry approval to finish it")
            shutil.rmtree(directory)
            return True
    return False


def _check_publication(target: Path, slug: str) -> None:
    drawers = target.parents[2]
    has_drawers = _directory(drawers)
    records = []
    index_dirs = {target.parent.parent}
    for domain in drawers.iterdir() if has_drawers else ():
        if not domain.is_symlink() and not domain.is_dir():
            continue
        _directory(domain)
        index_dirs.add(domain)
        for sub in domain.iterdir():
            if not sub.is_symlink() and not sub.is_dir():
                continue
            _directory(sub)
            for bundle in sub.iterdir():
                if not bundle.is_symlink() and not bundle.is_dir():
                    continue
                _directory(bundle)
                guide = bundle / "SKILL.md"
                try:
                    mode = guide.lstat().st_mode
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(mode):
                    raise ValueError(f"not a regular guide: {guide}")
                rec = load_skill_file(guide, inferred_domain=domain.name, inferred_subcategory=sub.name)
                if bundle != target and (bundle.name == slug or rec.slug == slug):
                    raise FileExistsError(f"active guide with this slug already exists: {bundle}")
                index_dirs.add(drawers / rec.domain)
                records.append((bundle, rec.domain, rec.subcategory))
    domain, subcategory = target.parent.parent.name, target.parent.name
    subcategories = {sub for bundle, dom, sub in records if bundle != target and dom == domain}
    if subcategory not in subcategories and len(subcategories) >= _MAX_SUBCATEGORIES_PER_DOMAIN:
        raise ValueError(f"{domain} is full; reuse or consolidate a subcategory")
    if sum(bundle != target and (dom, sub) == (domain, subcategory)
           for bundle, dom, sub in records) >= _MAX_SKILLS_PER_SUBCATEGORY:
        raise ValueError(f"{domain}/{subcategory} is full; archive or consolidate a guide")
    for directory in index_dirs:
        _directory(directory)
    for index in [drawers.parent / "DRAWERS.md", drawers.parent / "catalog.json",
                  *(directory / "INDEX.md" for directory in index_dirs)]:
        try:
            info = index.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"not an unlinked regular index: {index}")


def publish_stage(state: Path, ticket: dict) -> dict:
    """Publish the exact approved ticket after the caller revalidates external inputs."""
    target = _target(state, ticket)
    directory = state / "skill-proposals" / target.name
    stored = _read_ticket(directory)
    if _json(stored) != _json(ticket):
        raise ValueError("approval does not match the pending proposal ticket")
    evidence = _evidence(state, stored["revision"])
    marker = evidence / "activation.json"
    activation = _activation_identity(marker)
    base = _base(target)
    if activation is not None:
        # A retry may finish indexes and retire the queue entry, but must never republish.
        if _identity(target) != activation or base != stored["bundle_digest"]:
            raise ValueError("activated proposal target changed; cannot finish publication")
        if _bundle(evidence / target.name) != stored["bundle_digest"]:
            raise ValueError("retained proposal bundle changed")
        _check_publication(target, stored["slug"])
    else:
        if base != stored["base_digest"]:
            raise ValueError("proposal target changed since staging")
        _check_publication(target, stored["slug"])
        bundle = _pending_bundle(state, directory, stored)
        if _bundle(bundle) != stored["bundle_digest"]:
            raise ValueError("proposal bundle changed since staging")
        if not _directory(evidence):
            evidence.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=evidence.parent, prefix=".retain-") as temp:
                retained = Path(temp) / "evidence"
                retained.mkdir(mode=0o700)
                (retained / "ticket.json").write_bytes(_json(stored))
                retained.rename(evidence)
        retained_bundle = evidence / target.name
        if bundle != retained_bundle:
            bundle.rename(retained_bundle)
        activation = None
        try:
            with _publish_bundle(target, force=stored["force"]) as draft:
                if _bundle(retained_bundle, draft) != stored["bundle_digest"]:
                    raise ValueError("proposal bundle changed since staging")
                _record(draft, stored)
                identity = _identity(draft)
                with marker.open("xb") as stream:
                    activation = identity
                    stream.write(_json(identity))
        except Exception:
            if activation is not None and _identity(target) != activation:
                marker.unlink()
            raise
    catalog = rebuild_indexes(state)
    directory.rename(evidence / "completed")
    return {"published": True, "total_drawer_skills": catalog["total_skills"],
            **_result(stored, target / "SKILL.md")}
