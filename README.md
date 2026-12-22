<div align="center">
  <img alt="Skill Drawer: Give your agent hundreds of skills without filling its context window." src="assets/hero-banner.png" width="100%" />
  <br />
  <br />
  <p>
    <a href="https://pypi.org/project/skill-drawer/"><img alt="PyPI" src="https://img.shields.io/pypi/v/skill-drawer.svg" /></a>
    <a href="https://github.com/omid511/skill-drawer/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/omid511/skill-drawer/actions/workflows/ci.yml/badge.svg" /></a>
    <a href="https://pypi.org/project/skill-drawer/"><img alt="Python" src="https://img.shields.io/pypi/pyversions/skill-drawer.svg" /></a>
    <a href="pyproject.toml"><img alt="Dependencies: zero required" src="https://img.shields.io/badge/deps-zero%20required-brightgreen.svg" /></a>
    <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-green.svg" /></a>
  </p>
  <p>
    <a href="#demo">Demo</a> &middot;
    <a href="#install">Install</a> &middot;
    <a href="#benchmarks">Benchmarks</a> &middot;
    <a href="#how-it-works">How It Works</a> &middot;
    <a href="#selective-upstream-updates">Package Updates</a> &middot;
    <a href="#supported-agents">Supported Agents</a> &middot;
    <a href="docs/reference.md">Full Reference</a>
  </p>
</div>

---

If you only have 5 skills, a flat `~/.claude/skills` folder works fine. Once your library grows to **50, 100, or 200+ skills**, listing every skill in every system prompt burns thousands of always-loaded tokens before the task even starts, degrades routing accuracy, and overwrites your local edits whenever you re-copy upstream guides.

**Skill Drawer** (`skdr`) stores your full library in a local SQLite Skill Graph outside the prompt, exposes a compact domain-level Tier-0 index, hydrates only the **1 or 2 guides** a task needs within a strict token budget, and tracks upstream sections without clobbering your own rules.

## Demo

<div align="center">
  <a href="https://github.com/omid511/skill-drawer/releases/download/v0.2.0/skill-drawer-demo.mp4">
    <img alt="Watch the 30-second Skill Drawer demo video" src="assets/demo-poster-v2.png" width="100%" />
  </a>
  <p><sub>Click to watch the 30-second demo (<a href="https://github.com/omid511/skill-drawer/releases/download/v0.2.0/skill-drawer-demo.mp4">MP4, 8.9 MB</a>)</sub></p>
</div>

## Install

Requires Python 3.11+ on **Linux** (Debian/Ubuntu, RHEL/Rocky/Fedora, Arch), **macOS**, or **Windows**. Pure Python stdlib with zero required dependencies.

```sh
# 1. Install from PyPI (recommended):
uv tool install skill-drawer
# Alternatives:
# pipx install skill-drawer
# pip install skill-drawer

# 2. Import existing SKILL.md folders (staged for review before activation):
skill-drawer import ~/.claude/skills --apply
skill-drawer review --inspect REVISION
skill-drawer review --approve REVISION --reason 'Verified procedure and scope'

# 3. Connect your coding agents in one command:
skill-drawer integrate install --adopt

# 4. Measure savings or test routing anytime:
skdr audit
skdr explain 'Diagnose PostgreSQL replication lag'
```

## Benchmarks

Measured offline with `skdr audit` and `skdr explain` on an isolated synthetic engineering library scaling from 25 to 100 skills across 7 domains (reproducible on your own library with `skdr audit`):

<div align="center">
  <img alt="Measured index scaling across 25, 50, and 100 skills" src="assets/benchmark-100-skills.png" width="100%" />
</div>

| Library size | Flat always-loaded index | Skill Drawer Tier-0 index | Index savings | Loaded on prompt (`skdr explain`) |
| ---: | ---: | ---: | ---: | --- |
| **25 skills** | 1,000 tok | 348 tok | **65.2%** | 1 guide (`218` of `4,038` body tok) |
| **50 skills** | 1,992 tok | 348 tok | **82.5%** | 1 guide (`218` of `8,013` body tok) |
| **100 skills** | 4,031 tok | 348 tok | **91.4%** | 1 guide (`218` of `16,062` body tok) |

- **Index tokens vs. body tokens:** The Tier-0 index scales with *domains*, not total skill count (`348` tokens across 25, 50, or 100 skills). On-demand retrieval then hydrates only the matching guide (`postgresql-replication-lag`, `218` tokens) while the other 99 guides stay closed.
- **Bounded context usage:** Automatic preflight defaults to `max_skills = 2` and `budget = 1,800` estimated tokens for hydrated guide bodies (configurable in `~/.config/skill-drawer/config.toml`).

## How It Works

<div align="center">
  <img alt="How Skill Drawer routes tasks through a local SQLite Skill Graph" src="assets/how-it-works.png" width="100%" />
</div>

- **Zero-dependency local graph:** Pure Python 3.11+ stdlib (`sqlite3`) indexes skills, typed edges (`requires`, `supersedes`, `conflicts_with`, workflow `branches`), and conditional references with zero network or LLM calls at routing time.
- **Progressive disclosure:** Multi-step workflows load only the root guide first; specialists stay one-line pointers until a sub-step needs them.
- **Staged human-in-the-loop intake:** Every import, external distillation (`skdr synthesize --source`), or upstream merge stages in `skill-proposals/` with diffs, risk scans, and routing/budget checks before explicit approval.
- **Optional semantic ranking:** Add `[semantic]` for local MiniLM embeddings (`python -m skill_drawer.encoder`) without giving up offline execution.

## Selective Upstream Updates

Keep borrowed sections current without replacing your team's own rules. Map a specific heading from an upstream skill or public web page into your local guide once:

```sh
skdr track export-checklist ./skills/csv-check --section Verify --into Rules
```

When upstream later edits both `## Verify` and `## Archiving`:

```sh
skdr outdated --diff            # shows only the mapped Verify -> Rules diff
skdr update csv-check           # stages the clean merge in skill-proposals/
skdr review --inspect REVISION  # inspect exact diff, risks, and routing probe
skdr review --approve REVISION --reason 'Verified updated verification rule'
```

Your local `## Archiving` policy stays untouched, conflicting edits never overwrite the installed guide, and `skdr lock` / `skdr restore` capture both local edits and upstream snapshots for offline recovery (with optional OpenSSH publisher signature verification).

### How Skill Drawer Compares

| Tool | Best for | What Skill Drawer adds |
| --- | --- | --- |
| [Vercel Skills](https://github.com/vercel-labs/skills/blob/main/docs/commands.md) | Searching skills.sh and updating installed skills | Track individual headings from multiple sources inside your own guide; `skdr why` traces dependencies |
| [Skillshare](https://github.com/runkids/skillshare) | Syncing skills, rules, hooks, and MCP configs | Map sections from several sources into one guide, ignore unrelated sections, stage merges for review |
| [OpenSkills](https://github.com/numman-ali/openskills) | Publishing a flat skill list in `AGENTS.md` | Local preflight matching with a Tier-0 domain index and strict per-turn token budget |
| [skilld](https://github.com/skilld-dev/skilld/blob/main/docs/cli.md) | Verifying hosted artifacts and frozen lockfiles | Offline lock/restore of locally edited guides plus upstream snapshots and optional OpenSSH signatures |

## Supported Agents

Connect all detected harnesses in one command with SHA-256 ownership tracking and zero symlinks into `~/.local/state/`:

```sh
skill-drawer integrate install --adopt
skill-drawer integrate status
```

| Harness | Installed components | Automatic turn-start preflight |
| --- | --- | --- |
| **Claude Code** | Router skill + navigation rule | Manual `skdr resolve` + Tier-0 router |
| **Codex** | Router skill + navigation rule | Manual `skdr resolve` + Tier-0 router |
| **Antigravity / T3 Code** | Local skill copies across `~/.gemini/config` + all T3 profiles, rule, `hooks.json` | Native `PreInvocation` hook (`--format agy-hook`) |
| **OMP** | Router skill, rule, `extensions/skill-drawer-preflight.ts` | Native extension (`--format omp-json`) with workflow batch scoping |
| **`.agents`** | Portable router skill | Manual `skdr resolve` + Tier-0 router |

## Core Commands

| Command | Purpose |
| --- | --- |
| `skdr add SOURCE` / `skdr import DIR --apply` | Stage skills from GitHub, skills.sh, HTTPS pages, ZIPs, or local folders |
| `skdr track NAME SOURCE --section H --into T` | Track one upstream heading inside a customized local guide |
| `skdr outdated --diff` / `skdr update` | Diff mapped upstream changes and stage clean merges for review |
| `skdr review --inspect REV` / `--approve REV` | Inspect diffs, risk hints, and routing/budget checks before publishing |
| `skdr resolve -- '<task>'` / `skdr explain '<task>'` | Hydrate bounded guides or inspect exact routing decisions and token costs |
| `skdr audit` / `skdr doctor` | Score library health/index savings and verify workflow prerequisites |
| `skdr integrate install --adopt` | Install and sync router, rules, and preflight hooks across agents |
| `skdr schedule --install` | Configure periodic maintenance (`systemd`, `launchd`, or `schtasks`) |

## Documentation

- **[Full CLI, Trust, Workflow, and Evaluation Reference](docs/reference.md):** complete `skdr` package commands, `trust.toml` + OpenSSH manifest signing, `synthesize --source` distillation, `merge --in-place`, conditional specialists (`branches`, `handoffs`, `handoff-mode: action`), optional MiniLM + `saved-sync` integration, and test/eval commands.
- **[Section Update & Recovery Tests](tests/test_packages.py)** and **[Routing & Preflight Tests](tests/test_routing.py)**.
