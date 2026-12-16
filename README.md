# skill-drawer

[![PyPI](https://img.shields.io/pypi/v/skill-drawer.svg)](https://pypi.org/project/skill-drawer/)
[![CI](https://github.com/omid511/skill-drawer/actions/workflows/ci.yml/badge.svg)](https://github.com/omid511/skill-drawer/actions/workflows/ci.yml)
[![Python](https://img.shields.io/pypi/pyversions/skill-drawer.svg)](https://pypi.org/project/skill-drawer/)
[![Dependencies: zero required](https://img.shields.io/badge/deps-zero%20required-brightgreen.svg)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

Local, bounded skill discovery and progressive disclosure for coding agents. Keep hundreds of reusable procedures outside permanent prompt context: one tiny Tier-0 router handles explicit lookups, optional turn-start hooks attach only relevant guides within a strict token budget, and long branches stay on disk until needed.

> **Optional companion:** [saved-sync](https://github.com/omid511/ig-sync) (`uv tool install 'saved-sync[instagram]'`) feeds curated Instagram Reels and YouTube knowledge into the same local state. `skill-drawer` works completely standalone with zero required dependencies.

```mermaid
flowchart LR
    A[User Prompt] --> B[Preflight Hook / Router]
    B --> C[SQLite Skill Graph + Optional MiniLM]
    C --> D[Token-Bounded Hydrated Guide]
    D --> E[Conditional Branches & References on Demand]
    F[Scripts / Folders / saved-sync Reports] --> G[Staged Intake & Human Approval]
    G --> C
```

### Key Properties
- **Zero-dependency core:** Pure Python 3.11+ stdlib (`sqlite3`) for catalog indexing, graph traversal, routing, preflight hooks, and harness management.
- **Bounded progressive disclosure:** Strict token budgets (`--budget 1800`), 1-hop typed skill graph (`depends_on`, `extends`, `supersedes`, `conflicts_with`), and conditional `<!-- when: ... -->` blocks keep prompt overhead tiny.
- **One-command harness sync:** Installs and tracks local copies of the router, navigation rules, and preflight hooks across **OMP**, **Antigravity + all T3 Code profiles**, **Claude Code**, **Codex**, and **`.agents`** without symlinks into `~/.local/state/`.
- **Staged human-in-the-loop intake:** New imports, script-derived guides, and report syntheses stage into `skill-proposals/` with diffs, risk hints, and neighbor overlap checks before explicit approval.
- **Optional semantic neighborhood review:** Local MiniLM ranking (`[semantic]`) + quota-aware model failover across `omp`, `agy`, `openai`, `google`, `openrouter`, and OpenAI-compatible `api` endpoints.

---

## Quickstart & Install

Requires Linux, Python 3.11+, and [uv](https://docs.astral.sh/uv/).

```sh
# 1. Install standalone from PyPI (zero extra deps):
uv tool install skill-drawer

#    Or with local MiniLM semantic ranking + saved-sync knowledge graph (recommended):
uv tool install 'skill-drawer[semantic]' --with saved-sync

#    Or from local checkouts (editable for development):
uv tool install --editable '.[semantic]' --with-editable ../saved-sync

# 2. Connect your coding agent(s) in one command:
skill-drawer integrate install --adopt
skill-drawer integrate status
```

### Import or test skills

```sh
skill-drawer import ./skills                 # preview placement and conflicts
skill-drawer import ./skills --apply         # stage guides; note each revision ID
skill-drawer review --inspect REVISION       # inspect local paths, diff, and neighbors
skill-drawer review --approve REVISION --reason 'Verified procedure, scope and supporting files'

skill-drawer resolve --no-mark-used -- research-engine
printf '%s' 'Plan a literature review on forecast instability' | skill-drawer preflight --format json
```

### Quick Command Reference

| Command | What it does |
| --- | --- |
| `skill-drawer integrate install --adopt` | Install/sync router, rules, and preflight hooks across detected harnesses + T3 AGY profiles |
| `skill-drawer integrate status` | Check detected harnesses, AGY/T3 roots, drift, and conflicts |
| `skill-drawer resolve -- '<task>'` | Single-call bounded graph walk + hydrated guide output |
| `skill-drawer preflight --format json` | Read prompt from stdin and preview automatic retrieval output |
| `skill-drawer drawers` / `find QUERY` | Inspect domain drawers or search active guides |
| `skill-drawer import DIR [--apply]` | Classify and stage existing skill folders for review |
| `skill-drawer from-script FILE ...` | Compile a reviewed GitHub checkout/script into a staged guide |
| `skill-drawer from-report POST_ID ...` | Turn curated `saved-sync` skill admissions into a staged guide |
| `skill-drawer review [--run]` | Inspect review queue, approve staged revisions, or run semantic neighborhood checks |
| `skill-drawer maintain [--apply]` | Detect drift/overlap/bloat, rebuild graph, and auto-resync managed harness integrations |

The default parent state is `$XDG_STATE_HOME/ig-sync` (normally `~/.local/state/ig-sync`), preserving existing installations. Active guides live under `skill-drawer/`; staged bundles, approval receipts, and retained sources live under `skill-proposals/`, `skill-approvals/`, and `skill-sources/`. Pass `--state DIR` before any subcommand to use an isolated directory. Never commit state.

**Optional `saved-sync` integration:** installing with `--with saved-sync` enables the reviewed knowledge index, admission-checked `from-report`, maintenance inbox, and model-backed `review --run` / `--refine`. `saved-sync graph find` is the separate CLI. No media or account access is needed for local skills.

---

## Connect an Agent

Run `skill-drawer integrate install --adopt` (or `skill-drawer export-router --install-harnesses`) to install and SHA-256-track managed files across detected harnesses (`omp`, `agy`, `claude`, `codex`, `generic`) without symlinks into `~/.local/state/`:

- **Antigravity + T3 Code:** writes local copies of `skills/skill-drawer/`, `rules/skill-drawer-navigation.md`, and the `skill-drawer-preflight` entry in `hooks.json` across `~/.gemini/config` **and** every T3 profile under `~/.t3/userdata/providers/antigravity/*/config`, preserving unrelated hook entries. With `--adopt`, legacy `saved-sync skill preflight` hooks and symlinks pointing into `~/.local/state/...` (which Antigravity's read boundary blocks) are safely migrated to local copies.
- **OMP:** installs `skills/skill-drawer/`, `rules/skill-drawer-navigation.md`, and `extensions/skill-drawer-preflight.ts` (`--format omp-hook`). Bare continuations reuse the current note without another lookup; a new request starts clean.
- **Streamlined updates:** `skill-drawer integrate status` checks for drift or newly added T3 profiles, `skill-drawer integrate uninstall` cleanly removes owned files/hook entries, and `skill-drawer maintain --apply` automatically re-syncs managed integrations for the configured state directory.

If configuring Antigravity manually, merge this entry into `hooks.json` (use the absolute executable path):

```json
{"skill-drawer-preflight":{"PreInvocation":[{"type":"command","command":"skill-drawer preflight --format agy-hook","timeout":2}]}}
```

Restart the harness after hook changes. Hooks read prompts locally and never execute bundled scripts. `invocation: user` or `disable-model-invocation: true` requires exact manual lookup. Use `tags: ["trigger:literature review", "trigger:research gap"]` for broad skills to require a coherent group of terms. Names must be unique; a subcategory holds five skills and a domain six subcategories. After editing managed files directly, run `skill-drawer drawers --rebuild` and `skill-drawer graph build`.

---

## Create and Maintain Guides

- **From scripts / repositories:** select relevant README, scripts, or notes:
  ```sh
  skill-drawer from-script README.md tools/check.py --name audit-exports \
    --use-when 'checking exported row counts' --not-for 'modifying production records'
  ```
  No scripts run; static cues are excerpts, and the bundle retains original files. Use `import` for an existing skill folder.
- **From Instagram / YouTube (`saved-sync`):** review findings in `saved-sync` first, then run `skill-drawer from-report POST_ID ... --name SLUG --use-when 'specific task'`. Only current `--for-skill` admissions qualify; citations, decisions, and gaps stay in `references/sources.md`.
- **Synthesize into an existing guide:** `skill-drawer synthesize SLUG POST_ID ...` outputs a `review` object for side-by-side comparison. For each finding set `reason` and `action` (`add`, `covered`, `hold`, or `reference`), preview with `--review FILE`, then append `--apply`. Original bundles are archived and `references/synthesis.md` preserves provenance.
- **Refine or replace:** `--refine` returns proposed prose for review rather than replacing source instructions. `--force` stages a replacement while keeping the active copy unchanged until approval.
- **Periodic maintenance:** preview `skill-drawer maintain --watch-dir DIR`, or run `--apply` to remember watch dirs, archive superseded guides, compress eligible material, and sync managed harness files. Add `--import-new` to stage newly arrived bundles and `--consolidate-sprawl` to merge unlinked same-prefix duplicates with matching procedures.

### Staged Intake and Manual Approval

Staged bundles live in `skill-proposals/` and are not searchable or visible to preflight until approved:

1. `skill-drawer review --inspect REVISION` — lists exact local paths, guide diff, supporting file changes, nearby active guides, and risk hints, writing a private inspection receipt.
2. `skill-drawer review --approve REVISION --reason TEXT` — publishes only if the receipt is current and inputs, target, and relevant neighbors are unchanged.
3. `skill-drawer review --discard REVISION` — withdraws an unpublished stage without affecting active guides.

Script proposals and imports containing scripts are marked `manual` (offline inspection required). Unsafe candidates (stale inputs, declared conflicts) are marked `blocked`; blocked, held, adverse, or failed reviews cannot be bypassed.

### Incremental Semantic Review

With `saved-sync` installed, plain `skill-drawer review` inspects pending jobs locally (no model calls). `skill-drawer review --run` checks up to three pending neighborhoods by default (up to `--limit 8`) and writes advisory JSON proposals under `skill-drawer/reviews/`.

For optional local MiniLM semantic ranking, provision the encoder assets once:

```sh
uv tool install 'skill-drawer[semantic]' --with saved-sync
"$(uv tool dir)/skill-drawer/bin/python" -m skill_drawer.encoder
```

- **Multi-backend support (no harness required):** `--model-backend` accepts `auto`, `omp`, `agy`, `openai`, `google`, `openrouter`, or `api` (any OpenAI-compatible endpoint via `OPENAI_BASE_URL` / `CORTEX_API_BASE_URL`). In `auto` mode, review tries `omp` → `agy` (cycling T3 profiles) → any configured direct API key (`OPENAI_API_KEY`, `GEMINI_API_KEY` / `GOOGLE_API_KEY`, `OPENROUTER_API_KEY`, or `CORTEX_API_BASE_URL`).
- **Scheduled review:** `skill-drawer schedule --review --install` sets up a systemd user watcher and weekly timer (use `--remove` to stop). The schedule saves proposals only — it never publishes or prunes automatically.
- **Publishing proposals:** inspect the saved proposal JSON and target guide, then run `skill-drawer review --publish FILENAME` (basename only) to apply unchanged `create`, `extend`, or `keep` proposals.

### Conditional Specialists

Keep general guides lean by linking optional specialists via frontmatter branches:

```yaml
branches: ["button-design: CTA styling or interaction states"]
```

Give each child specific triggers (e.g., `trigger:button animate|animation|transition`). Up to four optional pointers appear on lookup; missing, unsourced, and user-only targets are omitted. Wrap optional example blocks between `<!-- when: scroll gallery -->` and `<!-- end -->` so automatic preflight only loads them when relevant while manual `resolve` returns the whole guide.

---

## Verify & Develop

```sh
python -I -m unittest discover -s . -p 'test_*.py'   # standalone unit tests
python -m unittest cortex_integration                 # with optional saved-sync installed
bun test ./test_skill_preflight_context.ts            # OMP preflight extension tests
python -m eval_skill_editorial --run                  # isolated editorial benchmark
python -m eval_skill_preflight --split research       # preflight precision check
python -m eval_skill_navigation --manifest retrieval_scenarios.json --retrieval-only
```

`--retrieval-only` restricts evaluation sessions to local guide reads and read-only drawer/graph queries (`--arm none` for baseline, `--arm oracle` for upper bound; never install `integrations/retrieval-only.ts` as a live hook).
