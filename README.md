# skill-drawer

[![PyPI](https://img.shields.io/pypi/v/skill-drawer.svg)](https://pypi.org/project/skill-drawer/)
[![CI](https://github.com/omid511/skill-drawer/actions/workflows/ci.yml/badge.svg)](https://github.com/omid511/skill-drawer/actions/workflows/ci.yml)
[![Python](https://img.shields.io/pypi/pyversions/skill-drawer.svg)](https://pypi.org/project/skill-drawer/)
[![Dependencies: zero required](https://img.shields.io/badge/deps-zero%20required-brightgreen.svg)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

Local, bounded skill discovery and progressive disclosure for coding agents (**Claude Code**, **Codex**, **Antigravity**, **OMP**, and **`.agents`**). Keep dozens or hundreds of `SKILL.md` guides outside permanent prompt context: one tiny Tier-0 router handles explicit lookups, optional turn-start preflight hooks attach only relevant guides within a strict token budget, and long branches stay on disk until needed.

```mermaid
flowchart LR
    A[User Prompt] --> B[Preflight Hook / Tier-0 Router]
    B --> C[SQLite Typed Skill Graph]
    C --> D[Token-Bounded Hydrated Guide]
    D --> E[Conditional Branches & References on Demand]
    F[Existing Skills / Scripts / Optional saved-sync] --> G[Staged Intake & Human Approval]
    G --> C
```

### Key Properties
- **Zero-dependency core:** Pure Python 3.11+ stdlib (`sqlite3`) for catalog indexing, graph traversal, routing, auditing, preflight hooks, and harness management.
- **Bounded progressive disclosure:** Strict token budgets (`--budget 1800`), 1-hop typed skill graph (`depends_on`, `extends`, `supersedes`, `conflicts_with`), and conditional `<!-- when: ... -->` blocks keep prompt overhead tiny.
- **One-command harness sync:** Installs and SHA-256-tracks local copies of the router, navigation rules, and preflight hooks across **Claude Code**, **Codex**, **Antigravity**, **OMP**, and **`.agents`** without symlinks into `~/.local/state/`.
- **Staged human-in-the-loop intake:** New imports and script-derived guides stage into `skill-proposals/` with diffs, risk hints, and neighbor overlap checks before explicit approval.
- **Optional semantic ranking & review:** Local MiniLM ranking (`[semantic]`) + quota-aware model failover across `openai`, `google`, `openrouter`, OpenAI-compatible `api`, `omp`, and `agy`.

---

## Quickstart & Install

Requires Linux, Python 3.11+, and [uv](https://docs.astral.sh/uv/).

```sh
# 1. Install standalone from PyPI (zero dependencies):
uv tool install skill-drawer

# 2. Import your existing SKILL.md folders (staged for review, then approve):
skill-drawer import ~/.claude/skills --apply
skill-drawer review --inspect REVISION
skill-drawer review --approve REVISION --reason 'Verified procedure and scope'

# 3. Connect your coding agent(s) in one command:
skill-drawer integrate install --adopt
skill-drawer integrate status

# 4. Resolve or audit skills anytime:
skill-drawer resolve --no-mark-used -- 'audit API latency'
skill-drawer audit
```

### Core Commands

| Command | What it does |
| --- | --- |
| `skill-drawer import DIR [--apply]` | Classify and stage existing `SKILL.md` folders into domain drawers |
| `skill-drawer integrate install --adopt` | Install/sync router, rules, and preflight hooks across detected harnesses |
| `skill-drawer resolve -- '<task>'` | Single-call bounded graph walk + token-budgeted guide hydration |
| `skill-drawer audit` | Score skills on token budget, triggers, boundaries, boilerplate, and drawer caps |
| `skill-drawer preflight --format json` | Preview what automatic turn-start retrieval injects for a prompt |
| `skill-drawer drawers` / `find QUERY` | Browse domain drawers or search active guides |
| `skill-drawer from-script FILE ...` | Compile a reviewed repo README/script into a staged guide |
| `skill-drawer review [--run]` | Inspect/approve staged revisions or run optional semantic neighborhood checks |
| `skill-drawer maintain [--apply]` | Detect drift/overlap/bloat, rebuild graph, and re-sync managed harness configs |

### State Directory

New standalone installs store private state under `$XDG_STATE_HOME/skill-drawer` (`~/.local/state/skill-drawer`). If an existing `~/.local/state/ig-sync` state directory is already present, `skill-drawer` automatically preserves and uses it. Pass `--state DIR` before any subcommand to use a custom directory. Never commit state.

Active guides live under `skill-drawer/`; staged bundles, approval receipts, and retained sources live under `skill-proposals/`, `skill-approvals/`, and `skill-sources/`.

---

## Optional Integrations (`saved-sync` & Local MiniLM)

`skill-drawer` works completely standalone. To add optional local MiniLM semantic ranking and/or integrate with [saved-sync](https://github.com/omid511/ig-sync) (for curated Instagram Reels and YouTube knowledge graph lookups and report-to-skill synthesis):

```sh
uv tool install 'skill-drawer[semantic]' --with saved-sync
"$(uv tool dir)/skill-drawer/bin/python" -m skill_drawer.encoder
```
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
python -I -m unittest discover -s tests -t . -p 'test_*.py'   # standalone unit tests
python -m unittest discover -s tests -t . -p 'cortex_*.py'    # with optional saved-sync installed
bun test ./tests/test_skill_preflight_context.ts              # OMP preflight extension tests
python -m evals.eval_skill_editorial --run                    # isolated editorial benchmark
python -m evals.eval_skill_preflight --split research         # preflight precision check
python -m evals.eval_skill_navigation --manifest evals/retrieval_scenarios.json --retrieval-only
```

`--retrieval-only` restricts evaluation sessions to local guide reads and read-only drawer/graph queries (`--arm none` for baseline, `--arm oracle` for upper bound; never install `integrations/retrieval-only.ts` as a live hook).
