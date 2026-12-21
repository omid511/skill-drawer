<div align="center">
  <img alt="Skill Drawer logo" src="assets/logo.svg" width="72" height="72" />
  <h1>skill-drawer</h1>
  <p>
    <a href="https://pypi.org/project/skill-drawer/"><img alt="PyPI" src="https://img.shields.io/pypi/v/skill-drawer.svg" /></a>
    <a href="https://github.com/omid511/skill-drawer/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/omid511/skill-drawer/actions/workflows/ci.yml/badge.svg" /></a>
    <a href="https://pypi.org/project/skill-drawer/"><img alt="Python" src="https://img.shields.io/pypi/pyversions/skill-drawer.svg" /></a>
    <a href="pyproject.toml"><img alt="Dependencies: zero required" src="https://img.shields.io/badge/deps-zero%20required-brightgreen.svg" /></a>
    <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-green.svg" /></a>
  </p>
  <p><strong>The package manager and context-bounded router for large agent skill libraries.</strong><br />
  Scale to dozens or hundreds of skills without stuffing your agent's context window on every turn, and keep borrowed sections up to date without clobbering your own rules.</p>
</div>

Skill Drawer supports **Claude Code**, **Codex**, **Antigravity**, **OMP**, and **`.agents`** through a compact Tier-0 router and optional local preflight hooks.

### Why Skill Drawer (scaling past a handful of skills)

If you only have 5 or 6 skills, a flat `~/.claude/skills` folder or `AGENTS.md` list works fine. Once a library grows to **50, 100, or 200+ skills**, flat setups hit two walls:

- **Context bloat grows with every skill you add:** Listing every skill name and description in every system prompt costs thousands of always-loaded tokens before your task even starts, and dumping full skill bodies burns the context window fast.
- **Routing degrades and edits drift:** Long flat lists make agents pick noisy or overlapping guides, while re-copying upstream skills overwrites your local team rules.

Skill Drawer keeps your full library organized outside the prompt in a local SQLite Skill Graph. Your agent sees only a compact Tier-0 drawer index (scaling with domains rather than total skill count; run `skdr audit` to see exact flat-index vs. Tier-0 token savings on your own library), and preflight hydrates only the 1 or 2 guides relevant to the current task within a configurable token budget (default `1,800` tokens for guide bodies).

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
- **Built for large libraries (constant per-turn footprint):** Whether your drawer holds 30 or 300 skills, the Tier-0 index stays tiny and automatic preflight caps hydrated bodies to `max_skills` (default 2) and `budget` (default 1,800 tokens, configurable in `~/.config/skill-drawer/config.toml`).
- **Zero-dependency core:** Pure Python 3.11+ stdlib (`sqlite3`) for catalog indexing, graph traversal, routing, auditing, preflight hooks, and harness management.
- **Bounded progressive disclosure:** The router follows relationships such as `requires`, `supersedes`, `conflicts_with`, and workflow `branches` so secondary specialists stay one-line pointers until a sub-step needs them.
- **Selective section tracking & staged review:** Map upstream sections into your own guides (`skdr track`), isolate only mapped diffs (`skdr outdated --diff`), and stage updates in `skill-proposals/` with risk hints and overlap checks before explicit approval.
- **One-command harness sync:** Installs and SHA-256-tracks local copies of the router, navigation rules, and preflight hooks across **Claude Code**, **Codex**, **Antigravity**, **OMP**, and **`.agents`** without symlinks into `~/.local/state/`.
- **Optional semantic ranking & review:** Local MiniLM ranking (`[semantic]`) + quota-aware model failover across `openai`, `google`, `openrouter`, OpenAI-compatible `api`, `omp`, and `agy`.

## How Skill Drawer compares

Choose Skill Drawer when you **build your own guides from several sources** or **want a large library without listing every skill in the prompt**.

| Tool | When to choose it | What Skill Drawer does differently |
| --- | --- | --- |
| [Vercel Skills](https://github.com/vercel-labs/skills/blob/main/docs/commands.md) | Search skills.sh, check for local changes, and update selected skills. | Track one heading from a skill or a public web page inside your own guide. `skdr why` shows which guides depend on a source skill. |
| [Skillshare](https://github.com/runkids/skillshare) | Sync skills, rules, hooks, and MCP configuration across tools. Its [update command](https://skillshare.runkids.cc/docs/reference/commands/update) can also merge local edits. | Map sections from several sources into one guide. Ignore unrelated sections and stage the merged result for review by default. |
| [OpenSkills](https://github.com/numman-ali/openskills) | Publish a skill list in `AGENTS.md` and let the agent read skills by name. | With OMP or Antigravity preflight, match the task locally and include relevant instructions within a budget. A specialist can stay a one-line pointer until needed. |
| [skilld](https://github.com/skilld-dev/skilld/blob/main/docs/cli.md) | Verify hosted artifacts and attestations, or enforce a frozen lockfile. | Take edited guides **and** upstream snapshots offline. Optionally require a publisher's detached OpenSSH signature on each source manifest. That signature does not certify local edits. |

**Example: a team export checklist.** You copied the `Verify` section of `csv-check` into `Rules` in your own `export-checklist`. Both headings already exist. Record the baseline once:

```sh
skdr track export-checklist ./skills/csv-check --section Verify --into Rules
```

Later, upstream changes both the row-count check and its archiving policy. `skdr outdated --diff` shows only the row-count change for that mapping. `skdr update csv-check` stages it for review, leaving your archiving policy alone. If both sides changed the same line differently, the update reports a conflict and leaves the installed guide untouched. For a complete rewrite, omit the mapping to get change notices without automatic edits.

See the [section update and recovery tests](tests/test_packages.py) and [preflight examples](tests/test_graph.py). The comparison describes documented workflows, not a speed or accuracy benchmark.

## Quickstart & Install

Requires Python 3.11+ on **Linux** (Debian/Ubuntu, RHEL/Rocky/Fedora, Arch), **macOS**, or **Windows**. Zero required dependencies, so `pip`, `pipx`, and `uv tool` all work out of the box:

```sh
# 1. Install from PyPI (pick whichever tool you already use):
pipx install skill-drawer        # recommended isolated CLI install (Debian/Ubuntu, RHEL/Fedora, Arch, macOS, Windows)
# or: pip install skill-drawer   # inside any virtualenv
# or: uv tool install skill-drawer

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

## Manage packages with `skdr`

`skdr` and `skill-drawer` are the same CLI. The user drawer is the default (`--global`). Put `--project` **before** each command to use a private `.skdr/` in the current directory, including for `resolve` and `preflight`. Use only trusted state directories. Project mode doesn't switch your global agent hooks. Ignore `.skdr/` in version control.

```sh
skdr discover                               # existing agent installations; does not move them
skdr add ./skills/csv-check                 # a bundle or collection
skdr add vercel-labs/skills --list
skdr add https://skills.sh/vercel-labs/skills/find-skills
skdr add https://docs.python.org/3/library/csv.html --name csv-reading --section 'Examples'
skdr list                                   # active packages and pending revisions
skdr review --inspect REVISION
skdr review --approve REVISION --reason 'Checked the instructions, files and permissions'
skdr search csv
skdr search --remote 'video editing'         # skills.sh; compare results with local guides
skdr search --catalog github 'video editing' # repositories tagged agent-skills
skdr info hyperframe                         # installed guide first, otherwise inspect a catalog match
skdr why csv-reading
skdr outdated --diff
skdr update csv-reading --dry-run
skdr update csv-reading                     # stages a merge for review
skdr pin csv-reading                        # unpin to resume updates
skdr lock                                   # skills.lock.json + skills.lock.json.d/
skdr --project restore                      # verify offline, stage missing packages in dependency order
skdr doctor
skdr doctor --skill product-demo-video      # just this workflow and its required skills
skdr explain 'Record a product demo' --skill product-demo-video
skdr feedback 'Record a product demo' --missing product-demo-video --irrelevant slide-design
skdr feedback --check
```

**Discovery.** Local search stays offline. Remote search sends the query, not your inventory. Results flag installed names and suggest related local guides from name and description overlap. `skdr add NAME` prefers an existing path and otherwise stages a single exact skills.sh match. If the result page is full or several publishers use that name, choose an explicit listing URL. `info URL` inspects without staging. GitHub results are repositories, not verified skills.

**Sources.** Use public HTTPS, GitHub `owner/repo`, tree or `SKILL.md` blob links, skills.sh listings, ZIPs, or local directories. Pick `--skill NAME` or `--all` for collections. `--ref` selects a Git revision or checks an exact web/local fingerprint. `requires: [other-skill]` pulls missing prerequisites from the same collection; otherwise install them first. Approve dependencies before their consumers. Cycles, missing prerequisites and name collisions block installation. No downloaded script runs during installation.

**Web pages.** `add URL` reads UTF-8 text or extracts the article/main text, headings and code from HTML. Use `--section 'Heading'` for long pages and `--description 'When to use this guide'` for better retrieval. Check the extracted content: a page is untrusted input, not automatically a good procedure. No browser cookies or JavaScript. For client-rendered pages, use `add URL --snapshot ./export.html` or a text export; refresh the file yourself for subsequent checks. Only use public URLs without secrets: query strings are stored. No private-network fetches. Downloads and selected bundles are limited to 32 MiB each.

If a trusted VPN synthesizes DNS replies in `198.18.0.0/15`, set `fake_ip_dns = true` in `~/.config/skill-drawer/config.toml` only while using that resolver. This trusts the VPN to route those names. It is off by default, applies only to HTTPS hostnames on port 443, and does not disable certificate checks or allow literal private IPs.

**Customized guides.** `skdr track my-guide URL --section 'Setup' --into 'Local setup'` records the upstream baseline without overwriting existing work. Omit `--into` for the same heading. `--body` follows the body without frontmatter. Repeat for other sources. Without a mapping, `track` watches for changes and reports them without editing by default. `update SOURCE_SKILL` also checks downstream mappings; `--source URL` filters by recorded source. Only changed mapped content is merged. Conflicting edits leave the installed guide alone. Use `review --discard REVISION` to abandon a proposal.

**When a source changes shape.** `outdated` and `update` show `impact` with local line numbers, exact or possible matches, and the target range for a mapped heading. A missing heading, move, rename, split, removal or uncertain match requires manual review: no automatic replacement, removal or baseline change. Check `changes[].event` and `candidates` for the surviving instructions and paths. These are suggestions, not verified successors. A split needs distinct old instructions in different guides. A failed fetch is not evidence of deletion. Changes are visible within the tracked collection; track the parent collection to observe local directory moves. New baselines record paths. If a GitHub selector disappears, the fallback reads up to 24 guide files (2 MiB total) at the resolved commit; incomplete searches are `unresolved`.

**Routing corrections.** `skdr explain TASK` reports selections, exclusions and token costs without marking guides used. Save a reviewed, sanitized reproduction, never a transcript: `skdr feedback 'Pick samples' --workflow studio --recovered finish --irrelevant paint`. `--recovered` identifies a manual recovery and requires **automatic** delivery on replay, just like `--missing`. Repeat flags for multiple guides. Use `-` for stdin. Obvious secrets are rejected, but screening is not redaction. The local `routing-cases.json` stores the submitted example, replacing expectations for the same task and scope. No passive prompt logging or automatic guide edits. `skdr feedback --check` exits 1 on a miss.

**Workflow prerequisites.** Declare lists alongside `requires` in the guide's frontmatter:

```yaml
requires-commands: [ffmpeg, ffprobe]
requires-runtimes: [python3>=3.11, node>=20.0]
requires-env: [DEMO_API_KEY]
requires-files: [~/.config/demo/settings.json]
requires-mcp: [browser]
```

Retrieved guides with requirements point to `doctor`; hooks don't probe the machine. Run the check in the intended working directory. It checks executable presence, nonempty variables (not their values), regular files and configured MCP servers in Claude user/project settings, `.mcp.json` and Codex user config. MCP `ready` means configured, not connected. Minimum versions require the current Python interpreter or a trusted system Python, Node, Go or Ruby binary; other versions are `unverified`. Missing, invalid or unverified requirements return exit 1. No provisioning or package scripts.

**Rewritten guides.** Try `skdr update my-guide --semantic --probe 'Check exported CSV totals' --dry-run` on a watched source. Repeat without `--dry-run` to stage the proposal. Local matching uses shared words and, when provisioned, MiniLM. It needs a unique instruction and a retained phrase to edit. Inspect the old/new lines and preflight selections with `review --inspect REVISION`. Repeat `--probe` for real prompts: a missed guide, changed selection or excess budget blocks the update. Probes are not stored. Only a single added word inside an otherwise identical line can qualify for trusted automatic publication. Paraphrases and changed parameters require review. The watched baseline advances only on approval.

For larger rewrites, `--semantic --model-backend omp` on a named local guide sends the old and new source text and your guide to the selected reviewer (`saved-sync` required). Use only with material you can share. A second call checks the proposed edit for contradictions; model edits always require review. Neither lexical checks nor model review prove that two procedures are equivalent.

For a watch-only source, inspect `outdated --diff`, reconcile the guide yourself, then repeat `track NAME SOURCE --accept-version VERSION` with the exact reported version. A newer change requires another review. This updates only the baseline.

**Source policy.** `info`, `outdated`, and `review --inspect` report file and line findings. Permission changes show added, removed or changed fields, not secret values. Review the actual diff privately: it can contain sensitive text. For an exact source from `skdr manifest SOURCE` or `skdr why NAME`, set `~/.config/skill-drawer/trust.toml` (not group/world writable):

```toml
[sources."https://skills.sh/example/tools/csv-check"]
mode = "review"  # deny, review (even with --trust-text), or auto-text
```

To require a signed upstream snapshot, add all three fields to that source: `publisher` (signer identity), `key` (a trusted `ssh-ed25519` public key obtained independently), and `signature` (absolute file path or HTTPS URL, optionally containing `{skill}` and `{version}`). Publishers sign the exact output, including its newline:

```sh
skdr manifest SOURCE --skill NAME > manifest.json
ssh-keygen -Y sign -f /path/to/signing-key -n skill-drawer manifest.json
```

Distribute `manifest.json.sig` separately. The signed fields are source, skill, version and bundle digest. `add`, `track` and changed versions verify before acceptance; approval and offline restore recheck the saved signature against **local** policy. Keep the same policy on the destination. An absent policy does not authenticate a publisher. Signature checks require OpenSSH; no keys are imported from a catalog or lock.

**Trust and recovery.** Updates normally require review. `update NAME --trust-text` authorizes publishing a clean, single-file text change from a source you already trust. It cannot clear a hold. Changed headers, supporting files, executable content and risk flags still require review. Heuristics cannot prove text is safe. `remove NAME` archives a managed copy, refusing local edits or required dependencies. `rollback NAME` stages the previous snapshot, including after removal. `lock` exports managed bundles with local edits and exact source snapshots. Transfer **both** the lock and its `.d/` directory privately. `restore` (alias `install`) checks content hashes, refuses divergent installs and stages missing skills without refetching. It does not export approvals, credentials, harness settings or unrelated unmanaged skills. Local source paths must be accessible to check for future updates.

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
- **OMP:** installs `skills/skill-drawer/`, `rules/skill-drawer-navigation.md`, and `extensions/skill-drawer-preflight.ts` (`--format omp-json`). Bare continuations reuse the current note without another lookup; a new request starts clean.
- **Streamlined updates:** `skill-drawer integrate status` checks for drift or newly added T3 profiles, `skill-drawer integrate uninstall` cleanly removes owned files/hook entries, and `skill-drawer maintain --apply` automatically re-syncs managed integrations for the configured state directory.

If configuring Antigravity manually, merge this entry into `hooks.json` (use the absolute executable path):

```json
{"skill-drawer-preflight":{"PreInvocation":[{"type":"command","command":"skill-drawer preflight --format agy-hook","timeout":2}]}}
```

Restart the harness after hook changes. Hooks read prompts locally and never execute bundled scripts. `invocation: user` or `disable-model-invocation: true` requires exact manual lookup. Use `tags: ["trigger:literature review", "trigger:research gap"]` for broad skills to require a coherent group of terms. Names must be unique. Five skills per subcategory and six subcategories per domain are navigation guidelines, not storage limits. Pruning by count requires an explicit `--max-per-subcategory`. After editing managed files directly, run `skill-drawer drawers --rebuild` and `skill-drawer graph build`.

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

**Optional agent review.** Set `agent_review_dir = "/absolute/private/path"` in `~/.config/skill-drawer/config.toml` (empty or omitted disables it). Check with `skill-drawer review --policy`. Use a dedicated owner-only directory containing owner-only `<slug>/` folders (mode 0700). Import from that directory as usual. This does not watch the folder or auto-publish.

`--inspect` reports `approval_blocker` for stale inputs or an adverse review. When `agent_blocker` is null, an agent that reviewed the exact text, sources and scope can run `skill-drawer review --approve REVISION --by-agent --reason TEXT` without another prompt. Only new sourced imports with a single non-executable `SKILL.md` and no risk flags qualify. Publication rechecks eligibility and records the reviewer and reason. For other bundles, summarize the diff and risks for human approval. This is a workflow policy, not isolation from processes with your account's permissions.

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
branches: ["cta-styles: CTA styling or interaction states"]
```

Give each child specific triggers (e.g., `trigger:button animate|animation|transition`). Up to four optional pointers appear on lookup; missing, unsourced, and user-only targets are omitted. Wrap optional example blocks between `<!-- when: scroll gallery -->` and `<!-- end -->` so automatic preflight only loads them when relevant while manual `resolve` returns the whole guide.

For short handoffs, put `handoffs: ["cta-styles: soften|adjust hover|pressed", "page-plan: outline sections"]` on the workflow guide (`page-plan` here). Each entry names that guide or a direct `branches` target, followed by required word groups (`|` means alternatives). Pair an action with an object or constraint, using at least two distinct terms. Scoped matching tries the requested output before supporting inputs. An input can complete a match, not initiate one. Mark examples explicitly or leave them out. Within each pass direct specialist triggers take precedence over shorthand; the most specific handoff wins otherwise. Ties and a project title alone select nothing. Source, invocation, exclusion and budget checks still apply.

Give each worker one deliverable. For example, “We have three samples. Seal them.” can use the samples as inputs. An inventory followed by a count question, a list of forbidden actions, or an undecided choice is not an instruction to perform one of those actions. Keep background separate rather than relying on English phrasing to mark every boundary.

Use `handoff-mode: action` when catalog triggers also describe common inputs. For each listed target, scoped dispatch requires a matching handoff instead of a catalog trigger. Put the operation first: `pack: combine|turn csv archive` needs “combine” or “turn” in the request, while the CSV may come from the supplied inputs. More required groups win; on equal specificity prefer the action in the requested output, then abstain on ties. `timecode` matches a source position such as “at 6 seconds” or “00:06”; “over 6 seconds” supplies a duration. Unlisted direct branches remain eligible by their normal triggers when no handoff matches.

When one workflow guide loads in OMP, direct batched `task` calls inherit its ID in shared context, never the parent's prompt or notes. Only the child's first task uses it. No forwarding by children. A new topic clears the ID; a bare continuation retains it. Put `Skill-Drawer-Workflow: off` on the first shared line for unrelated batches, or `Skill-Drawer-Workflow: page-plan` for explicit scope. Restart OMP after updating the extension. Preview with `skdr explain --workflow page-plan 'Soften hover'`. The ID alone never selects a guide.

Put one current request first. Use shared context below the workflow header for common facts. For per-worker evidence, append a line containing exactly `Upstream note (facts only):`, then factual fields such as `asset: take.webm`, `duration: 12s`, or `visible: cursor`. Do not paste prior instructions, recommendations, answers or proposed next steps into either place. The worker can still read and act on them: the boundary excludes the suffix from automatic lookup and feedback, not from the worker's task.

Scoped requests skip incidental saved suggestions; ask explicitly to search saved items if you also need those results. Without a workflow, direct instructions keep only saved results from the selected guide's sources. Ask for recommendations or a lookup to include other sources.

Register a reviewed contract separately from the guide: `skdr workflow --install evals/demo-workflow.json`. Each required stage names its guide, an unscoped `explicit` request, a `short` request that needs its cue, and an independent `paraphrase`. Include the planner, direct branches and negative, unrelated and ambiguous controls. Register a new workflow before approving its root; it reports pending (exit 1) until present. `skdr workflow` checks the installed graph, contracts and feedback. Missing stages, extra guides or saved results, redirects, stale evidence and budget failures block readiness.

Publishing a sourced automatic guide probes its positive description or triggers. Before replacing files, activation, merge, pruning and removal replay registered workflows and protect passing feedback. Failed checks leave the old guide active. A basic probe is not a substitute for reviewed examples. After manual edits rebuild the graph and rerun `skdr workflow`.

Run `python -m evals.eval_skill_preflight --split demo-handoffs` for the demo cases. `python -m evals.eval_workflow_fallback` compares the optional local encoder offline; it never changes routing. For end-to-end verification use a fresh OMP parent and inspect each child's initial preflight note before any tools; a later lookup does not count.

---

## Verify & Develop

Keep personal libraries and evaluation logs outside the checkout. The sample manifests use fictional data. Build a disposable catalog for the preflight checks; live navigation runs require matching guides in the agent's own environment.

```sh
python -I -m unittest discover -s tests -t . -p 'test_*.py'   # standalone unit tests
python -m unittest discover -s tests -t . -p 'cortex_*.py'    # with optional saved-sync installed
bun test ./tests/test_skill_preflight_context.ts              # OMP preflight extension tests
python -m evals.eval_skill_editorial --run                    # isolated editorial benchmark
python -m evals.synthetic_catalog ./state
python -m evals.eval_skill_preflight --state ./state --split all
python -m evals.eval_skill_navigation --manifest evals/retrieval_scenarios.json --retrieval-only
```

`--retrieval-only` restricts evaluation sessions to local guide reads and read-only drawer/graph queries (`--arm none` for baseline, `--arm oracle` for upper bound; never install `integrations/retrieval-only.ts` as a live hook).
