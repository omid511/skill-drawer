"""Periodic Skill Graph optimization, drift detection, maintenance digests, and systemd timer setup."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from . import settings

from .drawer import (
    DOMAINS,
    _format_frontmatter,
    _jaccard,
    _parse_frontmatter,
    _publish_bundle,
    _terms,
    _validate_slug,
    discover_skills,
    drawer_root,
    export_router_skill,
    import_skills,
    optimize_skill,
    prune_drawer,
    rebuild_indexes,
)
from .graph import SkillGraph
from .reports import changes, snapshot, stored_snapshots
from ._platform import IS_LINUX, IS_MACOS, IS_WINDOWS
from .review_schedule import _systemd_arg

_UNIT_NAME = "skill-drawer-maintain"


def _scan_knowledge_inbox(state: Path, active_skills: list[dict]) -> dict:
    """Compare reviewed findings, not just post IDs, with the installed evidence."""
    posts_dir = state / "posts"
    new_candidates, drift_candidates, errors = [], [], []
    result = {"new_skill_candidates": new_candidates, "drift_candidates": drift_candidates, "errors": errors}
    covered = {}
    for sk in active_skills:
        guide = Path(sk["path"])
        stored = stored_snapshots(guide)
        original_sources = json.loads(sk["sources_json"])
        for src in original_sources:
            if src in stored or (src not in {"", ".."} and Path(src).name == src and (posts_dir / src / "report.json").is_file()):
                covered.setdefault(src, []).append((sk["slug"], stored.get(src)))
        try:
            synthesis = stored_snapshots(guide, filename="synthesis.md")
        except (OSError, ValueError) as exc:
            errors.append({
                "skill": sk["slug"],
                "path": str(guide.parent / "references" / "synthesis.md"),
                "reason": f"Repair or restore the synthesis ledger: {exc}",
            })
        else:
            for src, previous in synthesis.items():
                if src not in stored and src not in original_sources:
                    covered.setdefault(src, []).append((sk["slug"], previous))
    if not posts_dir.is_dir() and not covered:
        return result
    try:
        import ig_graph
    except ImportError:
        return {**result, "unavailable": "yt-cortex not installed"}

    skill_terms = [
        (sk["slug"], sk["domain"], sk["subcategory"], _terms(sk["slug"] + " " + sk["description"]))
        for sk in active_skills
    ]

    for report_path in sorted(posts_dir.glob("*/report.json")):
        post_id = report_path.parent.name
        if report_path.is_symlink() or report_path.parent.is_symlink() or not report_path.is_file():
            errors.append({"post_id": post_id, "reason": "not a regular local report"})
            continue
        try:
            raw = json.loads(report_path.read_text(encoding="utf-8"))
            if raw["id"] != post_id:
                raise ValueError("report ID does not match directory")
            if not raw.get("admissions") and post_id not in covered:
                continue
            current = snapshot(raw)
        except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
            errors.append({"post_id": post_id, "reason": type(exc).__name__})
            continue
        if owners := covered.pop(post_id, []):
            for slug, previous in owners:
                if reason := changes(previous, current):
                    drift_candidates.append({"post_id": post_id, "closest_skill": slug, "reason": reason})
                elif previous and previous.get("held"):
                    drift_candidates.append({"post_id": post_id, "closest_skill": slug,
                                             "reason": "unresolved findings: " + ", ".join(previous["held"])})
            continue
        techniques = [r for r in current["findings"] if r["kind"] == "technique"]
        if not techniques:
            continue
        titles = [r["title"] for r in techniques]
        b_terms = _terms(" ".join(titles + [r["detail"] for r in techniques]))

        best_overlap = (0.0, None, None)
        for slug, dom, sub, st in skill_terms:
            sim = _jaccard(b_terms, st)
            if sim > best_overlap[0]:
                best_overlap = (round(sim, 3), f"{dom}/{sub}/{slug}", slug)

        entry = {
            "post_id": post_id,
            "title": raw.get("title") or titles[0],
            "findings": titles[:4],
            "closest_skill": best_overlap[1],
            "similarity": best_overlap[0],
        }
        if not re.fullmatch(r"(?:[A-Za-z0-9_-]{1,64}|yt:[A-Za-z0-9_-]{11})", post_id):
            errors.append({"post_id": post_id, "reason": "Fix the invalid report ID before authoring"})
            continue
        argument = f"-- {post_id}" if post_id.startswith("-") else post_id
        if best_overlap[0] >= 0.22 and best_overlap[1]:
            entry["reason"] = "related procedure; review for extension"
            try:
                target_slug = _validate_slug(best_overlap[2])
            except ValueError:
                errors.append({"post_id": post_id, "reason": "Fix the related skill's invalid slug before synthesis"})
            else:
                entry["command"] = f"skill-drawer synthesize {target_slug} {argument}"
            drift_candidates.append(entry)
        else:
            entry["command"] = f"skill-drawer from-report --name <slug> {argument}"
            new_candidates.append(entry)

    for post_id, owners in covered.items():
        for slug, _ in owners:
            drift_candidates.append({"post_id": post_id, "closest_skill": slug, "reason": "source unavailable"})
    return result


def _bundle_digest(directory: Path, raw: str, domain: str, subcategory: str, slug: str) -> str:
    # Import adds placement fields; compare the effective guides, not YAML layout.
    meta, body = _parse_frontmatter(raw)
    meta.setdefault("name", slug)
    meta.update(domain=domain, subcategory=subcategory)
    digest = hashlib.sha256(json.dumps(meta, sort_keys=True).encode())
    digest.update(body.lstrip("\n").encode())
    for path in sorted(directory.rglob("*")):
        if path == directory / "SKILL.md" or "__pycache__" in path.parts or path.is_symlink():
            continue
        if path.is_file():
            digest.update(str(path.relative_to(directory)).encode() + b"\0")
            with path.open("rb") as stream:
                digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.hexdigest()


def _scan_watched_dirs(
    state: Path,
    watch_dirs: list[Path],
    active_by_slug: dict[str, dict],
    archived_slugs: set[str],
    seen_upstream: dict[str, str],
) -> tuple[list[dict], dict[str, str]]:
    """Check watched external skill directories (read-only) for genuinely new or upstream-modified skills."""
    valid = [p.expanduser().resolve() for p in watch_dirs if p.expanduser().exists()]
    if not valid:
        return [], {}
    root = drawer_root(state).resolve()
    discovered, _ = discover_skills(valid)
    arrivals = []
    current_upstream: dict[str, str] = {}
    for rec in discovered:
        real_parent = rec.path.parent.resolve()
        if rec.slug == "skill-drawer" or real_parent == root or root in real_parent.parents:
            continue
        current_upstream[rec.slug] = _bundle_digest(real_parent, rec.raw, rec.domain, rec.subcategory, rec.slug)
        if rec.slug in archived_slugs:
            continue
        existing = active_by_slug.get(rec.slug)
        if existing is None:
            arrivals.append({
                "slug": rec.slug,
                "status": "new",
                "tokens": rec.tokens,
                "suggested_location": f"{rec.domain}/{rec.subcategory}",
                "source": str(rec.path.parent),
            })
        elif seen_upstream.get(rec.slug) != current_upstream[rec.slug]:
            installed = Path(existing["path"])
            if current_upstream[rec.slug] == _bundle_digest(
                installed.parent, installed.read_text(encoding="utf-8"), existing["domain"], existing["subcategory"], rec.slug
            ):
                continue
            arrivals.append({
                "slug": rec.slug,
                "status": "modified",
                "tokens": rec.tokens,
                "source": str(rec.path.parent),
            })
    return arrivals, current_upstream


def _write_maintenance_digest(root: Path, report: dict) -> Path:
    lines = [
        "# Skill Graph Maintenance Digest",
        "",
        f"- **Ran at:** `{report['ran_at']}`",
        f"- **Mode:** `{report['mode']}`",
        f"- **Active skills:** {report['before']['active_skills']} → {report['after']['active_skills']}",
        f"- **Total tokens:** {report['before']['total_tokens']} → {report['after']['total_tokens']} (delta: {report['tokens_delta']:+d})",
        f"- **Avg health:** {report['before']['avg_health_score']} → {report['after']['avg_health_score']}",
        "",
    ]
    if report["actions_applied"]:
        lines.append("## Actions Applied")
        lines.append("")
        for act in report["actions_applied"]:
            lines.append(f"- **{act['action']}** `{act['target']}` — {act['detail']}")
        lines.append("")

    if report["pending_queue"]:
        lines.append("## Next Agent Tasks")
        lines.append("")
        for item in report["pending_queue"]:
            lines.append(f"- **[{item['priority']}] {item['kind']}** — {item['summary']}")
            if item.get("command"):
                lines.append(f"  - Command: `{item['command']}`")
        lines.append("")
    else:
        lines.append("## Next Agent Tasks")
        lines.append("")
        lines.append("_Clean — no pending merges, overflows, or knowledge drift items._")
        lines.append("")

    md_path = root / "MAINTENANCE.md"
    md_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    (root / "maintenance-queue.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return md_path


def _consolidate_sprawl_family(state: Path, prefix: str, slugs: list[str], active_by_slug: dict[str, dict]) -> dict | None:
    """Consolidate >=3 prefix-sprawl skills (e.g. caveman*) into 1 parent skill + references/."""
    members = [active_by_slug[s] for s in sorted(slugs) if s in active_by_slug]
    if len(members) < 3:
        return None
    root = drawer_root(state)
    parent = next((m for m in members if m["slug"] == prefix), members[0])
    dom, sub = parent["domain"], parent["subcategory"]
    if any((m["domain"], m["subcategory"]) != (dom, sub) or m["invocation"] == "user"
           or any(t.startswith("trigger:") for t in json.loads(m["tags_json"])) for m in members):
        return None
    sources = [json.loads(m["sources_json"]) for m in members]
    target_dir = root / "drawers" / dom / sub / prefix
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    arch = root / "archive" / f"sprawl-{prefix}-{stamp}"

    # Stage member contents before moving originals
    staged_refs: dict[str, str] = {}
    routes: list[str] = []
    procedures = set()
    for m in members:
        p = Path(m["path"])
        # Never strand scripts, references or other assets in the archive.
        if not p.is_file() or any(child != p for child in p.parent.iterdir()):
            return None
        raw = p.read_text(encoding="utf-8")
        meta, body = _parse_frontmatter(raw)
        procedures.add("\n".join(line for line in body.splitlines() if not line.startswith("# ")).strip())
        if set(meta) - {"name", "description", "domain", "subcategory", "invocation", "tags", "sources"}:
            return None
        sub_name = m["slug"].removeprefix(f"{prefix}-") if m["slug"] != prefix else "core"
        ref_file = f"{sub_name}.md"
        if ref_file in staged_refs:
            return None
        staged_refs[ref_file] = raw
        short_desc = " ".join(m["description"].split()) or sub_name
        routes.append(f"- **`{sub_name}`** (`references/{ref_file}`) — {short_desc}")

    # A shared prefix is not evidence that the procedures are interchangeable.
    if len(procedures) != 1 or not next(iter(procedures)):
        return None

    not_for = DOMAINS.get(dom, {}).get("not_for", "unrelated domains").rstrip(".")
    desc = f"Use when applying `{prefix}` workflows ({len(members)} sub-modes consolidated). Not for {not_for.split(',')[0].lower()}."[:260]
    fm = _format_frontmatter({
        "name": prefix,
        "description": desc,
        "domain": dom,
        "subcategory": sub,
        "invocation": "model",
        "tags": sorted({dom, sub, prefix}),
        "sources": sorted(set().union(*sources)) if all(sources) else [],
    })
    skill_md = "\n".join([
        fm,
        "",
        f"# {prefix.replace('-', ' ').title()} (Consolidated)",
        "",
        f"Consolidated from {len(members)} `{prefix}*` skills. Load **only** the single reference matching the active sub-task:",
        "",
        "## Sub-Modes",
        "",
        *routes,
        "",
        "## Completion Check",
        "",
        "- Verify the selected sub-mode's rule or command output before finishing.",
        "",
    ])
    with _publish_bundle(target_dir, force=prefix in slugs, removed=slugs) as draft:
        refs_dir = draft / "references"
        refs_dir.mkdir(mode=0o700)
        for name, text in staged_refs.items():
            (refs_dir / name).write_text(text, encoding="utf-8")
        (draft / "SKILL.md").write_text(skill_md, encoding="utf-8")
    arch.mkdir(parents=True, mode=0o700, exist_ok=True)
    for member in members:
        if member["slug"] != prefix:
            shutil.move(str(Path(member["path"]).parent), str(arch / member["slug"]))
    return {"prefix": prefix, "consolidated": len(members), "archived_to": str(arch), "target": str(target_dir / "SKILL.md")}


def run_maintenance(
    state: Path,
    *,
    apply: bool = False,
    aggressive: bool = False,
    consolidate_sprawl: bool = False,
    import_new: bool = False,
    watch_dirs: list[Path] | None = None,
    stale_days: int = 45,
    max_per_subcategory: int | None = None,
    min_score: int = 55,
) -> dict:
    """Run one periodic skill graph optimization and drift-detection cycle."""
    root = drawer_root(state)
    root.mkdir(parents=True, mode=0o700, exist_ok=True)

    # Persist or reuse watch_dirs in maintenance-config.json
    cfg_path = root / "maintenance-config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
    if watch_dirs is not None:
        effective_watch = [p.expanduser().resolve() for p in watch_dirs]
        if apply:
            cfg["watch_dirs"] = [str(p) for p in effective_watch]
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    else:
        effective_watch = [p.expanduser().resolve() for p in settings.watch_dirs(cfg.get("watch_dirs", []))]

    # Step 1: Sync graph & measure baseline
    rebuild_indexes(state)
    with SkillGraph(state) as graph:
        before = graph.sync()
        active_rows = [dict(r) for r in graph.db.execute("SELECT * FROM skills WHERE status='active'")]
        archived_slugs = {r[0] for r in graph.db.execute("SELECT slug FROM skills WHERE status='archived'")}
        active_by_slug = {r["slug"]: r for r in active_rows}
        pathologies = graph.pathologies(stale_days=stale_days, max_per_subcategory=max_per_subcategory or 5)
        protected = {slug for edge in graph.db.execute(
            "SELECT src, dst FROM edges WHERE origin != 'inferred'"
        ) for slug in edge}

    seen_upstream = dict(cfg.get("upstream_hashes", {}))
    watch_arrivals, current_upstream = _scan_watched_dirs(
        state, effective_watch, active_by_slug, archived_slugs, seen_upstream
    )
    # Observing an edit is not acceptance. Keep it pending until reviewed.
    if apply and current_upstream:
        pending = {a["slug"] for a in watch_arrivals}
        for slug, h in current_upstream.items():
            if slug not in pending and slug in active_by_slug:
                seen_upstream[slug] = h
        cfg["upstream_hashes"] = seen_upstream
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

    actions_applied: list[dict] = []
    pending_queue: list[dict] = []

    # Step 2: Safe auto-actions when apply=True
    if apply:
        from .packages import _index
        managed = _index(state)['packages'].keys()
        protected.update(managed)
        # Stage watched arrivals; only explicit review can make them active.
        if import_new and effective_watch:
            imp = import_skills(state, effective_watch, apply=True, archived=archived_slugs)
            for item in imp["plan"]:
                if "conflict" in item:
                    pending_queue.append({
                        "kind": "import_conflict", "priority": "medium",
                        "summary": f"Skipped `{item['slug']}`: {item['conflict']['reason']}. Review its placement.",
                    })
                elif "revision" in item:
                    pending_queue.append({
                        "kind": "staged_arrival", "priority": "medium", "revision": item["revision"],
                        "summary": f"Inspect the staged bundle for `{item['slug']}` before explicit approval.",
                        "command": f"skill-drawer review --inspect {item['revision']}",
                    })
            if imp["staged"]:
                actions_applied.append({
                    "action": "stage_watched",
                    "target": f"{imp['staged']} skill(s)",
                    "detail": f"staged from {len(effective_watch)} watched dir(s); not published",
                })

        # 2b. Archive explicitly superseded skills (reversible -> archive/)
        if pathologies["superseded"]:
            from .discovery import guard_change
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            arch = root / "archive" / f"superseded-{stamp}"
            for item in pathologies["superseded"]:
                older = active_by_slug.get(item["older"])
                if older and older['slug'] not in managed:
                    older_dir = Path(older["path"]).parent
                    if older_dir.exists():
                        guard_change(state, removed=[older["slug"]])
                        arch.mkdir(parents=True, mode=0o700, exist_ok=True)
                        shutil.move(str(older_dir), str(arch / older["slug"]))
                        actions_applied.append({
                            "action": "archive_superseded",
                            "target": older["slug"],
                            "detail": f"superseded by {item['newer']} (archived to {arch})",
                        })

        # 2c. Auto-optimize bloated skills (non-destructive offloading to references/ & scripts/)
        for item in pathologies["bloated"]:
            slug = item["slug"]
            if slug in managed:
                continue
            if any(a["action"] == "archive_superseded" and a["target"] == slug for a in actions_applied):
                continue
            try:
                opt = optimize_skill(state, slug, apply=True)
            except ValueError:
                continue
            if opt["tokens_saved"] > 0 or (opt["after_score"] or 0) > (opt["before_score"] or 0):
                actions_applied.append({
                    "action": "optimize",
                    "target": slug,
                    "detail": f"{opt['before_tokens']}→{opt['after_tokens']} tok, score {opt['before_score']}→{opt['after_score']}",
                })

        # 2c-bis. Optional safe prefix-sprawl consolidation (archives originals cleanly)
        if consolidate_sprawl and pathologies["sprawl_families"]:
            for fam in pathologies["sprawl_families"]:
                if protected.intersection(fam["skills"]):
                    continue
                done = _consolidate_sprawl_family(state, fam["prefix"], fam["skills"], active_by_slug)
                if done:
                    actions_applied.append({
                        "action": "consolidate_sprawl",
                        "target": fam["prefix"],
                        "detail": f"merged {done['consolidated']} '{fam['prefix']}*' skills into 1 + references/ (archived to {done['archived_to']})",
                    })

        # 2d. Aggressive pruning ONLY when explicitly requested
        if aggressive:
            pr = prune_drawer(state, max_per_subcategory=max_per_subcategory, min_score=min_score, apply=True)
            for slug in pr.get("archived", []):
                actions_applied.append({
                    "action": "prune_archived",
                    "target": slug,
                    "detail": f"moved to {pr.get('archive_dir')}",
                })

        export_router_skill(state)
        from . import integrations

        synced = integrations.sync_installed(state, adopt=True)
        if synced:
            if synced.get("changes"):
                actions_applied.append({
                    "action": "sync_integrations",
                    "target": ",".join(synced.get("agents", [])),
                    "detail": f"synced {len(synced['changes'])} harness file(s) across {len(synced.get('agy_roots', []))} AGY root(s)",
                })
            for conflict in synced.get("conflicts", []):
                pending_queue.append({
                    "priority": "medium",
                    "kind": "integration_conflict",
                    "summary": conflict,
                    "command": "skill-drawer integrate status --adopt",
                })

    # Step 3: Re-sync graph after actions and build concise human review queue
    with SkillGraph(state) as graph:
        after = graph.sync() if apply else before
        if apply:
            active_rows = [dict(r) for r in graph.db.execute("SELECT * FROM skills WHERE status='active'")]
        inbox = _scan_knowledge_inbox(state, active_rows)
        post_pathologies = graph.pathologies(stale_days=stale_days, max_per_subcategory=max_per_subcategory or 5)

        # Build prioritized review queue for remaining structural issues
        for item in post_pathologies.get("broken_links", []):
            counts = ", ".join(
                f"{len(item[k])} {k.replace('_', ' ')}"
                for k in ("escaping", "missing", "dangling_symlinks")
                if item.get(k)
            )
            pending_queue.append({
                "priority": "high",
                "kind": "broken_links",
                "summary": f"`{item['slug']}` has broken bundle links ({counts}).",
                "command": "skill-drawer audit",
            })
        for item in post_pathologies["superseded"]:
            pending_queue.append({
                "priority": "high",
                "kind": "superseded",
                "summary": f"`{item['older']}` is superseded by `{item['newer']}`.",
                "command": "skill-drawer maintain --apply",
            })
        for cluster in post_pathologies["overlap_clusters"]:
            pending_queue.append({
                "priority": "high" if cluster["max_similarity"] >= 0.45 else "medium",
                "kind": "overlap_cluster",
                "summary": f"Overlapping cluster ({cluster['max_similarity']}): {', '.join(cluster['skills'])} ({cluster['recommended_action']}).",
            })
        for fam in post_pathologies["sprawl_families"]:
            pending_queue.append({
                "priority": "medium",
                "kind": "prefix_sprawl",
                "summary": f"Review {fam['count']} `{fam['prefix']}*` skills for a common workflow. Preserve assets and invocation limits.",
            })
        for ov in post_pathologies["overflows"]:
            pending_queue.append({
                "priority": "medium",
                "kind": "subcategory_overflow",
                "summary": f"`{ov['domain']}/{ov['subcategory']}` has {ov['count']}/{ov['limit']} skills.",
                "command": f"skill-drawer prune --max-per-subcategory {ov['limit']}",
            })
        for item in post_pathologies["bloated"]:
            pending_queue.append({
                "priority": "medium",
                "kind": "bloated_skill",
                "summary": f"`{item['slug']}` is {item['lines']} lines / ~{item['tokens']} tok (score {item['health_score']}). Review required content.",
                "command": f"skill-drawer optimize {item['slug']}",
            })
        for item in post_pathologies["stale_unused"]:
            pending_queue.append({
                "priority": "low",
                "kind": "stale_unused",
                "summary": f"`{item['slug']}` unused for {item['age_days']}d (score {item['health_score']}).",
                "command": "skill-drawer prune",
            })
        if inbox.get("unavailable") or inbox["errors"]:
            pending_queue.append({"priority": "high", "kind": "inbox_incomplete",
                                  "summary": inbox.get("unavailable") or f"{len(inbox['errors'])} inbox error(s); see inbox.errors."})
        for drift in inbox["drift_candidates"]:
            task = {
                "priority": "high",
                "kind": "knowledge_drift",
                "summary": f"Review `{drift['closest_skill']}` against `{drift['post_id']}`: {drift['reason']}.",
            }
            if "command" in drift:
                task["command"] = drift["command"]
            pending_queue.append(task)
        for cand in inbox["new_skill_candidates"]:
            pending_queue.append({
                "priority": "low",
                "kind": "new_knowledge_inbox",
                "summary": f"Admitted report `{cand['post_id']}` ({cand['title']}) has no drawer skill yet.",
                "command": cand["command"],
            })
        for arrival in watch_arrivals:
            if arrival["status"] == "modified":
                pending_queue.append({"priority": "medium", "kind": "upstream_modified",
                                      "summary": f"Compare `{arrival['slug']}` with `{arrival['source']}`; local files were preserved."})
        new_count = sum(a["status"] == "new" for a in watch_arrivals)
        if new_count and not (apply and import_new):
            pending_queue.append({
                "priority": "low",
                "kind": "watched_dir_arrivals",
                "summary": f"{new_count} new skill(s) detected in watched directories.",
                "command": "skill-drawer maintain --apply --import-new",
            })

        if (root / "reviews" / "index.json").is_file():
            pending_queue.append({"priority": "medium", "kind": "semantic_review",
                                  "summary": "Check current proposals before creating, merging or rewriting guides.",
                                  "command": "skill-drawer review"})
        mode = "apply-aggressive" if (apply and aggressive) else ("apply" if apply else "preview")
        overlaps_found = len(post_pathologies["overlap_clusters"])
        run_id = graph.record_maintenance(
            mode=mode,
            before=before,
            after=after,
            overlaps_found=overlaps_found,
            actions_applied=actions_applied,
            pending_queue=pending_queue,
        )

    report = {
        "run_id": run_id,
        "ran_at": datetime.now(timezone.utc).isoformat(),
        "mode": mode,
        "before": before,
        "after": after,
        "tokens_delta": after["total_tokens"] - before["total_tokens"],
        "actions_applied": actions_applied,
        "agent_tasks": pending_queue,
        "pending_queue": pending_queue,
        "inbox": inbox,
        "watch_arrivals": watch_arrivals,
        "pathologies": post_pathologies,
    }
    digest_path = _write_maintenance_digest(root, report)
    report["digest"] = str(digest_path)
    return report


def maintenance_history(state: Path, *, limit: int = 10) -> dict:
    with SkillGraph(state, read_only=True) as graph:
        return {"runs": graph.history(limit=limit), "stats": graph.stats()}


def configure_schedule(
    state: Path,
    *,
    calendar: str = "Sun *-*-* 03:30:00",
    watch_dirs: list[Path] | None = None,
    install: bool = False,
    remove: bool = False,
) -> dict:
    """Preview, install, or remove a periodic maintenance schedule (systemd, launchd, or schtasks)."""
    if install and remove:
        raise ValueError("pass either --install or --remove, not both")
    if not calendar.isprintable() or not calendar.strip() or '%' in calendar:
        raise ValueError('invalid maintenance calendar')
    executable = shutil.which("skill-drawer") or str(Path.home() / ".local/bin/skill-drawer")
    argv = [executable, "--state", str(state.resolve()), "maintain", "--apply"]
    for p in (watch_dirs or []):
        argv.extend(["--watch-dir", str(p.expanduser().resolve())])

    if IS_MACOS:
        import plistlib

        label = "com.skill-drawer.maintain"
        plist_path = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
        plist_obj = {
            "Label": label,
            "ProgramArguments": argv,
            "StartCalendarInterval": {"Weekday": 0, "Hour": 3, "Minute": 30},
            "RunAtLoad": False,
        }
        plist_xml = plistlib.dumps(plist_obj).decode("utf-8")
        result = {
            "backend": "launchd",
            "unit": label,
            "calendar": calendar,
            "command": subprocess.list2cmdline(argv),
            "plist_path": str(plist_path),
            "plist_xml": plist_xml,
            "installed": False,
            "removed": False,
        }
        if remove:
            subprocess.run(["launchctl", "unload", "-w", str(plist_path)], check=False, capture_output=True)
            plist_path.unlink(missing_ok=True)
            result["removed"] = True
            return result
        if install:
            plist_path.parent.mkdir(parents=True, exist_ok=True)
            plist_path.write_text(plist_xml, encoding="utf-8")
            subprocess.run(["launchctl", "load", "-w", str(plist_path)], check=True, capture_output=True, text=True)
            result["installed"] = True
        return result

    if IS_WINDOWS:
        task_name = "SkillDrawerMaintain"
        cmd_str = subprocess.list2cmdline(argv)
        create_cmd = ["schtasks", "/Create", "/F", "/SC", "WEEKLY", "/D", "SUN", "/ST", "03:30", "/TN", task_name, "/TR", cmd_str]
        result = {
            "backend": "schtasks",
            "unit": task_name,
            "calendar": calendar,
            "command": cmd_str,
            "schtasks_command": subprocess.list2cmdline(create_cmd),
            "installed": False,
            "removed": False,
        }
        if remove:
            subprocess.run(["schtasks", "/Delete", "/F", "/TN", task_name], check=False, capture_output=True)
            result["removed"] = True
            return result
        if install:
            subprocess.run(create_cmd, check=True, capture_output=True, text=True)
            result["installed"] = True
        return result

    watch_args = " ".join(f"--watch-dir {_systemd_arg(str(p.expanduser().resolve()))}" for p in (watch_dirs or []))
    exec_cmd = f"{_systemd_arg(executable)} --state {_systemd_arg(str(state.resolve()))} maintain --apply"
    if watch_args:
        exec_cmd += f" {watch_args}"

    service_text = "\n".join([
        "[Unit]",
        "Description=Skill Drawer maintenance",
        "",
        "[Service]",
        "Type=oneshot",
        f"ExecStart={exec_cmd}",
        "",
    ])
    timer_text = "\n".join([
        "[Unit]",
        "Description=Run Skill Drawer maintenance periodically",
        "",
        "[Timer]",
        f"OnCalendar={calendar}",
        "Persistent=true",
        "RandomizedDelaySec=15m",
        "",
        "[Install]",
        "WantedBy=timers.target",
        "",
    ])

    unit_dir = Path.home() / ".config/systemd/user"
    svc_path = unit_dir / f"{_UNIT_NAME}.service"
    tmr_path = unit_dir / f"{_UNIT_NAME}.timer"

    result = {
        "backend": "systemd",
        "unit": _UNIT_NAME,
        "calendar": calendar,
        "command": exec_cmd,
        "service_path": str(svc_path),
        "timer_path": str(tmr_path),
        "installed": False,
        "removed": False,
        "service_unit": service_text,
        "timer_unit": timer_text,
    }

    if remove:
        if shutil.which("systemctl"):
            subprocess.run(["systemctl", "--user", "disable", "--now", f"{_UNIT_NAME}.timer"], check=False, capture_output=True)
        for p in (tmr_path, svc_path):
            if p.exists():
                p.unlink()
        if shutil.which("systemctl"):
            subprocess.run(["systemctl", "--user", "daemon-reload"], check=False, capture_output=True)
        result["removed"] = True
        return result

    if install:
        if not IS_LINUX or not shutil.which("systemctl"):
            raise RuntimeError(f"systemctl not available; run `{exec_cmd}` via cron or your OS scheduler")
        unit_dir.mkdir(parents=True, exist_ok=True)
        svc_path.write_text(service_text, encoding="utf-8")
        tmr_path.write_text(timer_text, encoding="utf-8")
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True, capture_output=True, text=True)
        subprocess.run(["systemctl", "--user", "enable", "--now", f"{_UNIT_NAME}.timer"], check=True, capture_output=True, text=True)
        result["installed"] = True
    return result
