"""Command-line interface for the Skill Drawer."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path

from ._platform import file_lock, safe_umask

from .drawer import (
    audit_skills,
    create_skill_from_reports,
    create_skill_from_scripts,
    drawer_root,
    export_router_skill,
    find_overlaps,
    find_skills,
    import_skills,
    list_drawers,
    merge_skills,
    optimize_skill,
    prune_drawer,
    rebuild_indexes,
)
from .graph import RELATIONS as SKILL_RELATIONS, SkillGraph, format_resolved_markdown
from .preflight import ENVELOPE_LIMIT, render_preflight


@contextmanager
def locked_state(path: Path, *, read_only: bool):
    state = path.resolve()
    if read_only:
        yield state
        return
    state.mkdir(parents=True, mode=0o700, exist_ok=True)
    try:
        with file_lock(state / ".lock", nonblocking=True, mode="a"):
            yield state
    except BlockingIOError as exc:
        raise RuntimeError(f"another pipeline command is using {state}") from exc


def _state() -> Path:
    from .settings import default_state_dir

    return default_state_dir()


def _source_id(value: str) -> str:
    try:
        from ig_sync import source_id
        return source_id(value)
    except ImportError as exc:
        raise argparse.ArgumentTypeError(f"report commands require a working Cortex installation ({exc})") from exc


def _usage_run(state: Path, args: argparse.Namespace):
    try:
        from ig_sync import _usage_run as cortex_usage_run
    except ImportError as exc:
        raise RuntimeError(f"--refine requires a working Cortex installation ({exc})") from exc
    return cortex_usage_run(state, args)


def _reports(state: Path, ids: list[str]) -> list[dict]:
    try:
        from ig_sync import _reports as cortex_reports
    except ImportError as exc:
        raise RuntimeError(f"report commands require a working Cortex installation ({exc})") from exc
    reports = cortex_reports(state, ids)
    for key, report in zip(dict.fromkeys(ids), reports, strict=True):
        if report["id"] != key:
            raise ValueError(f"{key}: expected a matching local report")
    return reports


def main(argv: list[str] | None = None) -> int:
    safe_umask(0o077)
    parser = argparse.ArgumentParser(
        prog="skdr" if Path(sys.argv[0]).stem == "skdr" else "skill-drawer",
        description="Build, categorize, audit, optimize, merge, and prune skills in the Skill Drawer.",
        epilog="Search existing knowledge with saved-sync graph find QUERY.",
    )
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--state", type=Path, default=_state(), metavar="DIR",
                       help="private state directory (default: $XDG_STATE_HOME/skill-drawer, or ig-sync if already present)")
    scope.add_argument("--project", action="store_true", help="use this directory's isolated .skdr state")
    scope.add_argument("--global", dest="global_scope", action="store_true", help="use the default user drawer")
    commands = parser.add_subparsers(dest="command", required=True)
    from .packages import add_commands, run_package
    add_commands(commands)

    sk_drawers = commands.add_parser("drawers", help="browse Tier 0 drawers or open one domain/subcategory index")
    sk_drawers.add_argument("--domain", help="open only this domain drawer (e.g. ai-research, frontend, agent-ops)")
    sk_drawers.add_argument("--subcategory", help="filter to one subcategory inside --domain")
    sk_drawers.add_argument("--rebuild", action="store_true", help="rebuild DRAWERS.md, INDEX.md, and catalog.json")

    sk_find = commands.add_parser("find", aliases=["search"], help="search installed skill metadata")
    sk_find.add_argument("query")
    sk_find.add_argument("--domain", help="restrict search to one domain drawer")
    sk_find.add_argument("--subcategory", help="restrict search to one subcategory")
    sk_find.add_argument("--limit", type=int, default=5, help="max matches to return (default: 5)")
    sk_find.add_argument("--remote", action="store_true", help="search skills.sh rather than the local drawer")
    sk_find.add_argument("--catalog", choices=("skills.sh", "github"), help="remote catalog (GitHub searches repositories)")

    sk_from_script = commands.add_parser("from-script", help="turn raw script(s) or notes into a lean categorized skill")
    sk_from_script.add_argument("paths", nargs="+", type=Path, metavar="SCRIPT_PATH")
    sk_from_script.add_argument("--name", required=True, metavar="SLUG", help="kebab-case skill slug")
    sk_from_script.add_argument("--use-when", help="concrete trigger condition")
    sk_from_script.add_argument("--not-for", help="explicit negative scope boundary")
    sk_from_script.add_argument("--domain", help="override auto-classified domain drawer")
    sk_from_script.add_argument("--subcategory", help="override auto-classified subcategory")
    sk_from_script.add_argument("--invocation", choices=("model", "user"), default="model")
    sk_from_script.add_argument("--existing-skill-dir", action="append", type=Path, default=[], metavar="DIR")
    sk_from_script.add_argument("--refine", action="store_true", help="suggest tags and return a workflow for review")
    sk_from_script.add_argument("--force", action="store_true", help="allow staging a replacement or bypass the overlap guard")

    sk_from_report = commands.add_parser("from-report", help="turn curated saved-sync report(s) into a categorized skill")
    sk_from_report.add_argument("ids", nargs="+", type=_source_id, metavar="POST_ID")
    sk_from_report.add_argument("--name", required=True, metavar="SLUG", help="kebab-case skill slug")
    sk_from_report.add_argument("--use-when", help="concrete trigger condition")
    sk_from_report.add_argument("--not-for", help="explicit negative scope boundary")
    sk_from_report.add_argument("--domain", help="override auto-classified domain drawer")
    sk_from_report.add_argument("--subcategory", help="override auto-classified subcategory")
    sk_from_report.add_argument("--existing-skill-dir", action="append", type=Path, default=[], metavar="DIR")
    sk_from_report.add_argument("--refine", action="store_true", help="return a model proposal without replacing reviewed instructions")
    sk_from_report.add_argument("--force", action="store_true", help="allow staging a replacement or bypass the overlap guard")

    synth = commands.add_parser("synthesize", help="review report findings or an external skill source against an existing guide")
    synth.add_argument("slug", metavar="SLUG")
    synth.add_argument("ids", nargs="*", type=_source_id, metavar="POST_ID")
    synth.add_argument("--source", help="external skill source (owner/repo, GitHub/skills.sh URL, ZIP, or local dir)")
    synth.add_argument("--skill", help="choose a skill inside a multi-skill external source")
    synth.add_argument("--ref", help="pin upstream branch, tag, commit, or digest for --source")
    synth.add_argument("--heading", help="extract/append under a specific Markdown heading")
    synth.add_argument("--into-ref", metavar="FILE.md", help="offload distilled additions into references/FILE.md with a 1-line pointer")
    synth.add_argument("--review", type=Path, help="completed review JSON from the preview")
    synth.add_argument("--apply", action="store_true", help="apply/stage the reviewed additions; requires --review")

    sk_import = commands.add_parser("import", help="classify existing flat skill directories into drawers (preview unless --apply)")
    sk_import.add_argument("dirs", nargs="+", type=Path, metavar="SKILL_DIR")
    sk_import.add_argument("--apply", action="store_true", help="stage classified bundles for explicit review")

    sk_audit = commands.add_parser("audit", help="score skills on token budget, triggers, boundaries, links, boilerplate, and drawer caps")
    sk_audit.add_argument("dirs", nargs="*", type=Path, metavar="SKILL_DIR")
    sk_audit.add_argument("--harnesses", action="store_true", help="also audit detected harness skill directories (AGY, OMP, Claude, Codex, generic)")

    sk_overlaps = commands.add_parser("overlaps", help="detect overlapping/duplicate skills and prefix-family sprawl")
    sk_overlaps.add_argument("dirs", nargs="*", type=Path, metavar="SKILL_DIR")
    sk_overlaps.add_argument("--threshold", type=float, default=0.25, help="similarity threshold 0..1 (default: 0.25)")

    sk_opt = commands.add_parser("optimize", help="compress a drawer skill by offloading long blocks/sections to references/ and scripts/")
    sk_opt.add_argument("name", metavar="SLUG")
    sk_opt.add_argument("--apply", action="store_true", help="write optimized SKILL.md and extracted files")
    sk_opt.add_argument("--refine", action="store_true", help="return model suggestions for review, never rewrite from them")

    sk_merge = commands.add_parser("merge", help="consolidate two overlapping drawer skills into one canonical skill")
    sk_merge.add_argument("first", metavar="SLUG_A")
    sk_merge.add_argument("second", metavar="SLUG_B")
    sk_merge.add_argument("--into", required=True, metavar="NEW_SLUG")
    sk_merge.add_argument("--domain", help="target domain drawer")
    sk_merge.add_argument("--subcategory", help="target subcategory")
    sk_merge.add_argument("--in-place", action="store_true", help="fold the second skill into an existing --into target")
    sk_merge.add_argument("--apply", action="store_true", help="write merged skill and archive originals")

    sk_prune = commands.add_parser("prune", help="preview or archive low-scoring or overflowing drawer skills")
    sk_prune.add_argument("--max-per-subcategory", type=int, help="optionally impose a manual pruning cap")
    sk_prune.add_argument("--min-score", type=int, default=55)
    sk_prune.add_argument("--apply", action="store_true", help="move pruned skills into archive/")

    sk_router = commands.add_parser("export-router", help="generate a single tiny Tier-0 router SKILL.md for agent harnesses")
    sk_router.add_argument("--out", type=Path, metavar="DIR", help="output directory for skill-drawer/SKILL.md")
    sk_router.add_argument("--install-harnesses", action="store_true",
                           help="install/sync managed router, rules, and preflight hooks for detected harnesses (including T3 Antigravity profiles)")

    sk_integrate = commands.add_parser("integrate", help="inspect, install, sync, or remove harness integrations (OMP, AGY + T3 profiles, Claude, Codex, generic)")
    sk_int_cmds = sk_integrate.add_subparsers(dest="integrate_command", required=True)
    for sub_name, sub_help in (
        ("status", "show detected harnesses, T3 Antigravity profiles, pending updates, and conflicts"),
        ("install", "install or update managed router files, rules, and preflight hooks across detected harnesses"),
    ):
        sub = sk_int_cmds.add_parser(sub_name, help=sub_help)
        sub.add_argument("--agent", dest="agents", action="append", choices=("omp", "agy", "claude", "codex", "generic"),
                         help="target harness (repeatable; default: auto-detect)")
        sub.add_argument("--no-preflight", action="store_true", help="disable automatic preflight hook/extension")
        sub.add_argument("--adopt", action="store_true", help="safely migrate legacy skill-drawer symlinks, rules, and hooks")
        if sub_name == "install":
            sub.add_argument("--dry-run", action="store_true", help="preview changes without writing")
    sk_int_rm = sk_int_cmds.add_parser("uninstall", help="remove owned skill-drawer integration files and hook entries")
    sk_int_rm.add_argument("--dry-run", action="store_true", help="preview removals without writing")

    sk_resolve = commands.add_parser("resolve", help="single-call agent entrypoint: bounded 1-hop graph walk + hydrate only load_full skills")
    sk_resolve.add_argument("task", metavar="TASK_OR_SLUG", help="use '-' to read the query from stdin")
    sk_resolve.add_argument("--domain", help="scope entry to one domain (includes cross-domain bridges)")
    sk_resolve.add_argument("--hops", type=int, default=1, help="neighbor hops 0..2 (default: 1)")
    sk_resolve.add_argument("--max-nodes", type=int, default=4, help="max nodes returned 1..8 (default: 4)")
    sk_resolve.add_argument("--budget", type=int, default=1_800, help="token cap for hydrated skills (default: 1800)")
    sk_resolve.add_argument("--format", choices=("md", "json"), default="md", help="output format (default: md)")
    sk_resolve.add_argument("--no-mark-used", action="store_true", help="do not increment use_count telemetry")

    sk_preflight = commands.add_parser("preflight", help="read a prompt from stdin and attach only relevant saved work")
    sk_preflight.add_argument("--format", choices=("md", "json", "agy-hook", "omp-hook", "omp-json"), default="md")
    explain = commands.add_parser("explain", help="explain automatic routing without loading notes into chat")
    explain.add_argument("task", help="prompt, or - for stdin")
    explain.add_argument("--skill", help="explain a specific selection or exclusion")
    for sub in (sk_preflight, explain):
        sub.add_argument("--workflow", metavar="SLUG", help="use authored handoff cues for this request only")
    feedback = commands.add_parser("feedback", help="save a local routing test, or replay tests with --check")
    feedback.add_argument("task", nargs="?", help="non-sensitive test prompt, or - for stdin")
    feedback.add_argument("--missing", action="append", default=[], metavar="SLUG")
    feedback.add_argument("--irrelevant", action="append", default=[], metavar="SLUG")
    feedback.add_argument("--workflow", metavar="SLUG", help="scope this sanitized regression case to one workflow")
    feedback.add_argument("--recovered", action="append", default=[], metavar="SLUG",
                          help="guide found manually after automatic retrieval missed it")
    feedback.add_argument("--check", action="store_true", help="replay all saved tests without changing them")
    workflow = commands.add_parser("workflow", help="check installed workflow coverage and routing corrections")
    workflow.add_argument("--install", type=Path, metavar="FILE", help="validate and register a reviewed local contract")

    sk_graph = commands.add_parser("graph", help="build, inspect, link, or walk the typed Skill Graph with bounded progressive disclosure")
    sk_graphs = sk_graph.add_subparsers(dest="skill_graph_command", required=True)
    sk_graphs.add_parser("build", help="sync skills, infer typed edges & cross-domain bridges into skill-graph.sqlite3")
    sk_graphs.add_parser("stats", help="show Skill Graph node, bridge, and typed edge counts")
    sk_walk = sk_graphs.add_parser("walk", help="bounded 1-hop progressive-disclosure traversal with token budget & conflict suppression")
    sk_walk.add_argument("target", metavar="QUERY_OR_SLUG")
    sk_walk.add_argument("--domain", help="scope entry to one domain (includes also_in cross-domain bridges)")
    sk_walk.add_argument("--hops", type=int, default=1, help="neighbor hops 0..2 (default: 1)")
    sk_walk.add_argument("--max-nodes", type=int, default=4, help="maximum nodes returned 1..8 (default: 4)")
    sk_walk.add_argument("--token-budget", type=int, default=1_800, help="token cap for load_full skills (default: 1800)")
    sk_walk.add_argument("--mark-used", action="store_true", help="increment use_count on returned full-load skills")
    sk_link = sk_graphs.add_parser("link", help="add an explicit typed edge between two skills")
    sk_link.add_argument("src", metavar="SRC_SLUG")
    sk_link.add_argument("relation", choices=sorted(SKILL_RELATIONS))
    sk_link.add_argument("dst", metavar="DST_SLUG")
    sk_link.add_argument("--reason", default="", help="why this edge exists")
    sk_unlink = sk_graphs.add_parser("unlink", help="remove an edge between two skills")
    sk_unlink.add_argument("src", metavar="SRC_SLUG")
    sk_unlink.add_argument("relation", choices=sorted(SKILL_RELATIONS))
    sk_unlink.add_argument("dst", metavar="DST_SLUG")

    sk_maintain = commands.add_parser("maintain", help="run periodic optimization, drift detection, and emit agent_tasks")
    sk_maintain.add_argument("--apply", action="store_true", help="apply safe optimizations (rebuild graph, optimize bloat, archive superseded)")
    sk_maintain.add_argument("--consolidate-sprawl", action="store_true", help="with --apply, consolidate unlinked same-prefix variants with matching procedures")
    sk_maintain.add_argument("--aggressive", action="store_true", help="with --apply, also archive overflowing/low-score skills")
    sk_maintain.add_argument("--import-new", action="store_true", help="with --apply, stage newly arrived skills from --watch-dir")
    sk_maintain.add_argument("--watch-dir", action="append", type=Path, default=[], metavar="DIR",
                             help="external skill directory to watch for new arrivals (saved on --apply)")
    sk_maintain.add_argument("--stale-days", type=int, default=45, help="unused age threshold in days (default: 45)")
    sk_maintain.add_argument("--max-per-subcategory", type=int, help="optionally impose a manual pruning cap")
    sk_maintain.add_argument("--min-score", type=int, default=55)
    sk_maintain.add_argument("--next-tasks", action="store_true", help="return only the compact agent_tasks array")
    sk_maintain.add_argument("--history", action="store_true", help="show past maintenance run trend ledger")

    review_cmd = commands.add_parser("review", help="inspect incremental semantic review jobs (local by default)")
    action = review_cmd.add_mutually_exclusive_group()
    action.add_argument("--run", action="store_true", help="send changed neighborhoods to the reviewer; save proposals only")
    action.add_argument("--publish", metavar="FILENAME", help="approve one current model-assisted proposal")
    action.add_argument("--policy", action="store_true", help="show the opt-in local agent review directory")
    action.add_argument("--inspect", metavar="REVISION", help="inspect and record an exact local staged revision")
    action.add_argument("--approve", metavar="REVISION", help="approve an inspected staged revision without a model")
    action.add_argument("--discard", metavar="REVISION", help="withdraw an unpublished staged revision")
    review_cmd.add_argument("--by-agent", action="store_true", help="apply the restricted agent policy to --approve")
    review_cmd.add_argument("--reason", help="required rationale for --approve")
    review_cmd.add_argument("--limit", type=int, default=3, choices=range(1, 9), help="maximum jobs per pass")
    review_cmd.add_argument("--model-backend",
                            choices=("auto", "omp", "agy", "openai", "google", "openrouter", "api"), default="auto",
                            help="auto (omp -> agy -> configured API keys), omp, agy, openai, google, openrouter, or api")

    sk_sched = commands.add_parser("schedule", help="preview, install, or remove a periodic systemd user timer for skill-drawer maintain")
    sk_sched.add_argument("--calendar", default="Sun *-*-* 03:30:00", help="systemd OnCalendar schedule (default: weekly Sunday 03:30)")
    sk_sched.add_argument("--review", action="store_true", help="separate review-only ingestion watcher and weekly timer")
    sk_sched.add_argument("--watch-dir", action="append", type=Path, default=[], metavar="DIR")
    sk_sched_act = sk_sched.add_mutually_exclusive_group()
    sk_sched_act.add_argument("--install", action="store_true", help="write and enable ~/.config/systemd/user/skill-drawer-maintain.timer")
    sk_sched_act.add_argument("--remove", action="store_true", help="disable and remove the user timer")

    for sk_model_cmd in (sk_from_script, sk_from_report, sk_opt):
        sk_model_cmd.add_argument("--model-backend",
                                  choices=("auto", "omp", "agy", "openai", "google", "openrouter", "api"), default="auto",
                                  help="auto (omp -> agy -> configured API keys), omp, agy, openai, google, openrouter, or api (default: auto)")
        sk_model_cmd.add_argument("--usage-run", help="reuse one budget and usage ledger across CLI invocations")
        sk_model_cmd.add_argument("--max-launches", type=int, default=8, help="model launches per run (default: 8)")
        sk_model_cmd.add_argument("--max-tokens", type=int, default=80_000, help="metered tokens per run (default: 80000)")
        sk_model_cmd.add_argument("--max-cost", type=float, default=0.5, help="estimated USD per run (default: 0.5)")
    args = parser.parse_args(argv)
    cmd = args.command
    if args.project:
        args.state = Path.cwd() / ".skdr"
        if args.state.is_symlink():
            parser.error("project state must not be linked")
        if cmd in {"integrate", "schedule"} or getattr(args, "install_harnesses", False):
            parser.error("global harnesses and schedules cannot be configured in project scope")
    if cmd == "review" and (args.reason is not None) != (args.approve is not None):
        review_cmd.error("--reason is required with --approve and is not accepted otherwise")
    if cmd == "review" and args.by_agent and args.approve is None:
        review_cmd.error("--by-agent requires --approve")
    write = (
        cmd in {"from-script", "from-report", "export-router"}
        or (cmd == "feedback" and not args.check)
        or (cmd == "workflow" and args.install is not None)
        or getattr(args, "package_write", False) and not getattr(args, "dry_run", False)
        or (cmd == "drawers" and args.rebuild)
        or (cmd == "resolve" and not args.no_mark_used)
        or (cmd == "graph" and (
            args.skill_graph_command in {"build", "link", "unlink"}
            or (args.skill_graph_command == "walk" and args.mark_used)
        ))
        or (cmd == "maintain" and not args.history)
        or (cmd == "review" and any(value is not None for value in (args.publish, args.inspect, args.approve, args.discard)))
        or (cmd == "schedule" and (args.install or args.remove))
        or getattr(args, "apply", False)
    )
    try:
        with locked_state(args.state, read_only=not write) as state:
            if hasattr(args, "package_write"):
                report = run_package(state, args)
            elif cmd == "drawers":
                if args.rebuild:
                    rebuild_indexes(state)
                report = list_drawers(state, domain=args.domain, subcategory=args.subcategory)
            elif cmd in {"find", "search"}:
                if args.remote or args.catalog:
                    from .catalog import search
                    from .packages import _active
                    if args.domain or args.subcategory:
                        raise ValueError("domain and subcategory filters are local only")
                    catalog = args.catalog or "skills.sh"
                    report = dict(catalog=catalog, matches=search(args.query, args.limit, _active(state), catalog))
                else:
                    report = find_skills(state, args.query, domain=args.domain, subcategory=args.subcategory, limit=args.limit)
            elif cmd == "from-script":
                run = _usage_run(state, args) if args.refine else None
                report = create_skill_from_scripts(
                    state, args.name, args.paths,
                    use_when=args.use_when, not_for=args.not_for,
                    domain=args.domain, subcategory=args.subcategory,
                    invocation=args.invocation, refine=args.refine, force=args.force,
                    existing_dirs=args.existing_skill_dir, run=run,
                )
                if run:
                    report["usage"] = run.summary()
            elif cmd == "from-report":
                run = _usage_run(state, args) if args.refine else None
                report = create_skill_from_reports(
                    state, args.name, _reports(state, args.ids),
                    use_when=args.use_when, not_for=args.not_for,
                    domain=args.domain, subcategory=args.subcategory,
                    refine=args.refine, force=args.force,
                    existing_dirs=args.existing_skill_dir, run=run,
                )
                if run:
                    report["usage"] = run.summary()
            elif cmd == "synthesize":
                from .synthesis import synthesize, synthesize_from_source

                review = json.loads(args.review.read_text(encoding="utf-8")) if args.review else None
                if args.source and args.ids:
                    raise ValueError("pass either POST_IDs or --source, not both")
                if args.source:
                    report = synthesize_from_source(
                        state,
                        args.slug,
                        args.source,
                        skill=args.skill,
                        ref=args.ref,
                        heading=args.heading,
                        into_ref=args.into_ref,
                        review=review,
                        apply=args.apply,
                    )
                else:
                    if not args.ids:
                        raise ValueError("pass at least one POST_ID or --source")
                    report = synthesize(state, args.slug, _reports(state, args.ids), review=review, apply=args.apply)
                    if report["applied"]:
                        with SkillGraph(state) as sg:
                            sg.sync()
            elif cmd == "import":
                report = import_skills(state, args.dirs, apply=args.apply)
            elif cmd == "audit":
                roots = list(args.dirs) if args.dirs else [drawer_root(state)]
                if args.harnesses:
                    from .integrations import _agy_roots, _roots as _harness_roots

                    home = Path.home().resolve()
                    candidates = [*(r / "skills" for r in _harness_roots().values()), *(r / "skills" for r in _agy_roots(home))]
                    seen = {r.expanduser().resolve() for r in roots if r.expanduser().exists()}
                    for cand in candidates:
                        if cand.exists():
                            real = cand.resolve()
                            if real not in seen:
                                seen.add(real)
                                roots.append(cand)
                report = audit_skills(roots)
            elif cmd == "overlaps":
                roots = args.dirs or [drawer_root(state)]
                report = find_overlaps(roots, threshold=args.threshold)
            elif cmd == "optimize":
                run = _usage_run(state, args) if args.refine else None
                report = optimize_skill(state, args.name, apply=args.apply, refine=args.refine, run=run)
                if args.apply:
                    with SkillGraph(state) as sg:
                        sg.sync()
                if run:
                    report["usage"] = run.summary()
            elif cmd == "merge":
                report = merge_skills(
                    state, args.first, args.second, into=args.into,
                    domain=args.domain, subcategory=args.subcategory, in_place=args.in_place, apply=args.apply,
                )
                if args.apply:
                    with SkillGraph(state) as sg:
                        sg.sync()
            elif cmd == "prune":
                report = prune_drawer(
                    state, max_per_subcategory=args.max_per_subcategory,
                    min_score=args.min_score, apply=args.apply,
                )
                if args.apply:
                    with SkillGraph(state) as sg:
                        sg.sync()
            elif cmd == "graph":
                gcmd = args.skill_graph_command
                if gcmd == "build":
                    rebuild_indexes(state)
                    with SkillGraph(state) as sg:
                        report = sg.sync()
                elif gcmd == "stats":
                    with SkillGraph(state, read_only=True) as sg:
                        report = sg.stats()
                elif gcmd == "walk":
                    with SkillGraph(state, read_only=not args.mark_used) as sg:
                        report = sg.walk(
                            args.target, domain=args.domain, hops=args.hops,
                            max_nodes=args.max_nodes, token_budget=args.token_budget,
                            mark_used=args.mark_used,
                        )
                elif gcmd == "link":
                    with SkillGraph(state) as sg:
                        report = sg.add_link(args.src, args.relation, args.dst, reason=args.reason)
                else:
                    with SkillGraph(state) as sg:
                        report = sg.remove_link(args.src, args.relation, args.dst)
            elif cmd == "workflow":
                from .discovery import check_workflows
                report = check_workflows(state, args.install)
            elif cmd == "preflight":
                prompt = sys.stdin.read(ENVELOPE_LIMIT + 1)
                print(render_preflight(state, prompt if len(prompt) <= ENVELOPE_LIMIT else "", args.format,
                                       workflow=args.workflow))
                return 0
            elif cmd in {"explain", "feedback"}:
                from .routing import run
                if args.task == "-":
                    args.task = sys.stdin.read(ENVELOPE_LIMIT + 1)
                report = run(state, args)
            elif cmd == "resolve":
                task = args.task
                if task == "-":
                    task = sys.stdin.read(1001)
                    if len(task) > 1000:
                        raise ValueError("stdin skill query must be at most 1000 characters")
                    task = task.strip()
                with SkillGraph(state, read_only=args.no_mark_used) as sg:
                    resolved = sg.resolve(
                        task, domain=args.domain, hops=args.hops,
                        max_nodes=args.max_nodes, token_budget=args.budget,
                        mark_used=not args.no_mark_used,
                    )
                if args.format == "md":
                    print(format_resolved_markdown(resolved))
                    return 0
                report = resolved
            elif cmd == "maintain":
                from .maintain import maintenance_history, run_maintenance

                if args.history:
                    report = maintenance_history(state)
                else:
                    full = run_maintenance(
                        state, apply=args.apply, aggressive=args.aggressive,
                        consolidate_sprawl=args.consolidate_sprawl,
                        import_new=args.import_new, watch_dirs=args.watch_dir,
                        stale_days=args.stale_days, max_per_subcategory=args.max_per_subcategory,
                        min_score=args.min_score,
                    )
                    report = {"agent_tasks": full["agent_tasks"], "actions_applied": full["actions_applied"]} if args.next_tasks else full
            elif cmd == "review":
                if args.policy:
                    from . import settings

                    report = {"agent_review_dir": settings.load()["agent_review_dir"] or None}
                elif args.inspect is not None or args.approve is not None:
                    from . import approval

                    report = (approval.inspect(state, args.inspect) if args.inspect is not None else
                              approval.approve(state, args.approve, args.reason, by_agent=args.by_agent))
                elif args.discard is not None:
                    from .staging import discard

                    if not discard(state, args.discard):
                        raise ValueError("no pending proposal for that revision")
                    report = {"discarded": True, "revision": args.discard}
                else:
                    try:
                        from .review import publish, review

                        report = publish(state, args.publish) if args.publish is not None else review(
                            state, run=args.run, limit=args.limit, backend=args.model_backend)
                    except ImportError as exc:
                        raise RuntimeError("assisted review requires Cortex installed alongside skill-drawer") from exc
            elif cmd == "schedule" and args.review:
                from .review_schedule import schedule

                if args.watch_dir:
                    raise ValueError("use maintain --apply --watch-dir DIR to register upstream directories")
                report = schedule(state, args.calendar, install=args.install, remove=args.remove)
            elif cmd == "schedule":
                from .maintain import configure_schedule

                report = configure_schedule(
                    state, calendar=args.calendar, watch_dirs=args.watch_dir,
                    install=args.install, remove=args.remove,
                )
            elif cmd == "integrate":
                from . import integrations, settings

                sub = args.integrate_command
                if sub == "uninstall":
                    report = integrations.uninstall(dry_run=args.dry_run)
                else:
                    agents = args.agents or settings.load()["agents"] or integrations.detect()
                    auto_preflight = not args.no_preflight
                    exe = integrations.default_executable()
                    if sub == "status":
                        report = integrations.status(agents, exe, state, auto_preflight, adopt=args.adopt)
                        report["detected"] = integrations.detect()
                    else:
                        report = integrations.install(
                            agents, exe, state, auto_preflight,
                            dry_run=args.dry_run, adopt=args.adopt,
                        )
                        if not args.dry_run and not report["conflicts"]:
                            settings.save({
                                "agents": list(dict.fromkeys(agents)),
                                "auto_preflight": auto_preflight,
                                "state": str(state.absolute()),
                            })
            else:
                report = export_router_skill(state, out_dir=args.out, install_harnesses=args.install_harnesses)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(report, ensure_ascii=False))
    return int(bool(report.get("failed") or report.get("conflicts") or report.get("usage", {}).get("stopped")))
