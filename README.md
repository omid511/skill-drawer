# Skill Drawer

Keep a large local collection of agent procedures outside the model's permanent context. One small router handles explicit lookups. Optional turn-start hooks attach a relevant guide, or two for separate tasks or an explicitly requested specialization. Long procedures stay in files until the agent reads the relevant branch.

## Install

Python 3.11+ on Linux with [uv](https://docs.astral.sh/uv/).

```sh
# Standalone (skills + router + harness integrations, zero extra deps):
uv tool install 'skill-drawer @ git+https://github.com/omid511/skill-drawer.git'

# Combined with saved-sync + optional local MiniLM semantic ranking (recommended):
uv tool install 'skill-drawer[semantic] @ git+https://github.com/omid511/skill-drawer.git' \
  --with 'saved-sync @ git+https://github.com/omid511/ig-sync.git'

# Or from local checkouts (editable for development):
uv tool install --editable '.[semantic]' --with-editable ../saved-sync
```

Then connect your coding agent(s) in one command:

```sh
skill-drawer integrate install --adopt       # sync router, rules, and hooks across OMP, AGY + T3 profiles, Claude, Codex, generic
skill-drawer integrate status                # check drift/conflicts anytime
```

Optional: import bundled or existing skill folders (staged for explicit review before activation):

```sh
skill-drawer import ./skills                 # preview placement and conflicts
skill-drawer import ./skills --apply         # stage the bundled guides; note their revision IDs
skill-drawer review --inspect REVISION       # read the recorded paths and comparisons
skill-drawer review --approve REVISION --reason 'Verified procedure, scope and supporting files'
skill-drawer resolve --no-mark-used -- research-engine
printf '%s' 'Plan a literature review on forecast instability' | skill-drawer preflight --format json
```

The default parent state is `$XDG_STATE_HOME/ig-sync` (normally `~/.local/state/ig-sync`), preserving existing installations. Active guides remain under `skill-drawer/`; pending bundles, approval receipts and retained sources use `skill-proposals/`, `skill-approvals/` and `skill-sources/` under the parent. Specify `--state DIR` before the command to use another parent. Never commit state. The standalone command replaces `saved-sync skill`.

**Optional `saved-sync` integration:** installing with `--with 'saved-sync @ git+https://github.com/omid511/ig-sync.git'` (or `--with-editable ../saved-sync`) enables the reviewed knowledge index, admission-checked `from-report`, maintenance inbox, and model-backed `review --run` / `--refine`. `saved-sync graph find` is the separate CLI. No media or account access is needed for local skills. Model refinement sends content to the selected backend; review inputs first.

## Connect an agent

Run `skill-drawer integrate install --adopt` (or `skill-drawer export-router --install-harnesses`) to install and track managed files across detected harnesses (`omp`, `agy`, `claude`, `codex`, `generic`) without symlinks into `~/.local/state/`:

- **Antigravity + T3 Code:** writes local copies of `skills/skill-drawer/`, `rules/skill-drawer-navigation.md`, and the `skill-drawer-preflight` entry in `hooks.json` across `~/.gemini/config` **and** every T3 profile under `~/.t3/userdata/providers/antigravity/*/config`, preserving unrelated hook entries. With `--adopt`, legacy `saved-sync skill preflight` hooks and symlinks pointing into `~/.local/state/...` (which Antigravity's read boundary blocks) are safely migrated to local copies.
- **OMP:** installs `skills/skill-drawer/`, `rules/skill-drawer-navigation.md`, and `extensions/skill-drawer-preflight.ts` (`--format omp-hook`). Bare continuations reuse the current note without another lookup; a new request starts clean.
- **Streamlined updates:** `skill-drawer integrate status` checks for drift or newly added T3 profiles, `skill-drawer integrate uninstall` cleanly removes owned files/hook entries, and `skill-drawer maintain --apply` automatically re-syncs managed integrations whenever a ledger exists.

If configuring Antigravity manually, merge this entry into `hooks.json` (use the absolute executable path):

```json
{"skill-drawer-preflight":{"PreInvocation":[{"type":"command","command":"skill-drawer preflight --format agy-hook","timeout":2}]}}
```

Restart the harness after hook changes. The hooks read prompts locally and never execute bundled scripts. Import only folders you intend to review; bundle symlinks are not copied. No sources means manual discovery. `invocation: user` or `disable-model-invocation: true` requires exact manual lookup. Use `tags: ["trigger:literature review", "trigger:research gap"]` for broad skills to require a coherent group of terms. Names must be unique; a subcategory holds five skills and a domain six subcategories. Import skips existing entries. After editing managed files use `skill-drawer drawers --rebuild` and `skill-drawer graph build`.

## Create and maintain guides

- For a reviewed GitHub checkout, select its relevant README, scripts or notes: `skill-drawer from-script README.md tools/check.py --name audit-exports --use-when 'checking exported row counts' --not-for 'modifying production records'`. No scripts run. Check the cited lines; static cues are excerpts, not a complete analysis. The bundle retains original files. Use `import` for an existing skill folder.
- For Instagram and YouTube, review findings in Cortex first. Use `skill-drawer from-report POST_ID ... --name SLUG --use-when 'specific task'`. Only current skill admissions qualify. Project-only results stay references. Repeated instructions share one step; citations, review decisions and gaps stay in `references/sources.md`. Required long steps link to their exact text.
- Extend a managed guide with `skill-drawer synthesize SLUG POST_ID ...`. Save the output's `review` object as JSON. Compare source evidence, gaps and local rules; matches are lexical hints, not proof. For each finding set a `reason` and `action`: `add` uses the exact instruction (shorter `text` may remove a leading courtesy, not rewrite the rule), `covered` identifies an equivalent existing step, `hold` keeps disputed material in maintenance, `reference` records a project only. Preview with `--review FILE`, then append `--apply` after checking additions and token count. Bundle or admission changes invalidate a review. Authored content and triggers stay intact. The original bundle is archived and `references/synthesis.md` retains the evidence and decisions. Reconcile changed or held sources manually.
- `--refine` returns proposed prose for review rather than replacing source instructions. `--force` allows staging a replacement; the active copy is unchanged until approval, when the old bundle is archived. Include all contributing sources and reconcile local edits first.
- Preview `skill-drawer maintain --watch-dir DIR`. It records a digest and queues changed approvals, missing evidence and upstream edits, including reference changes. `--apply` remembers the directory, archives superseded guides and compresses eligible material. `--apply --import-new` stages new bundles and lists their inspection commands; it never replaces current guides or accepts upstream changes on sight. `--consolidate-sprawl` requires matching procedures without protected links or assets.

### Staged intake and manual approval

Existing active guides remain installed. If you previously scripted `import --apply`, `from-script`, or `from-report` and expected immediate activation, read the returned revision and add separate inspection and human approval steps. Staged bundles are not searchable or available to preflight.

`review --inspect REVISION` lists exact local paths, the guide diff, supporting file changes, nearby active guides and risk hints. Read the actual files and check both trigger matches and near misses. Inspection writes a private receipt but does not approve or send anything to a reviewer. `review --approve REVISION --reason TEXT` requires a current receipt, a nonblank rationale, and unchanged inputs, target and relevant neighbors. Changes to the comparison require reinspection; changed inputs or target require discarding and restaging. If publication stops while rebuilding indexes or retiring the queue entry, retry the same approval with the same reason.

Script proposals and imports containing scripts are marked `manual`: inspect them offline, then explicitly approve or discard them. Non-media manual approval needs neither Cortex nor a model reviewer. The assisted queue marks unsafe candidates, such as stages with stale inputs or declared conflicts, `blocked` before sending them for review. Reviewers should return `hold` for incomplete, truncated or uncertain text rather than recommend publication. A current blocked, held, adverse or failed decision for the same revision cannot be bypassed with manual approval. Resolve the issue or withdraw the revision with `review --discard REVISION`. Withdrawal never removes an active guide, and a new stage requires fresh inspection.

### Incremental semantic review

With Cortex installed, plain `skill-drawer review` shows current jobs without calling a model provider; it may run the local encoder. `skill-drawer review --run` checks up to three pending neighborhoods by default and saves advisory JSON beside the reported queue index under `skill-drawer/reviews/`. First pass baselines existing healthy guides. Later passes consider new or changed bundles, approved findings, evidence drift, registered upstream arrivals, conflicts, overlap and compression candidates. Unchanged completed reviews are reused.

For optional local semantic comparisons, install the encoder dependencies and Cortex together, then provision the encoder assets explicitly:

```sh
uv tool install --editable '.[semantic]' --with-editable ../saved-sync
"$(uv tool dir)/skill-drawer/bin/python" -m skill_drawer.encoder
```

Local MiniLM ranking keeps nearby semantic matches and meaningful lexical matches, with at most 16 ranked candidates plus any additional explicit relationships. Without encoder assets, only lexical matches and explicit relationships are available, so wording variants may be missed. If nothing qualifies, there is no alphabetical fallback. Ranking does not call a provider or establish equivalence.

`skill-drawer schedule --review` previews a separate user service. Add `--install` to watch Cortex's reviewed database, Drawer's catalog and staged arrivals and reconcile weekly; use `--remove` to stop it. Reinstall an old review schedule to update the watched paths. Run `skill-drawer review --run` once at setup. The schedule does not publish or prune. Manual runs accept `--model-backend auto|omp|agy|openai|google|openrouter|api` (no agent harness required when an API key like `OPENAI_API_KEY`, `GEMINI_API_KEY`/`GOOGLE_API_KEY`, `OPENROUTER_API_KEY`, or `OPENAI_BASE_URL` is configured) and `--limit 1` through `8` jobs. Budget checks occur between launches (40k tokens and $0.50 estimated cost per pass). Failed jobs remain pending with a one-hour cooldown.

Assisted review in `auto` mode tries OMP first, falls back to sandboxed Antigravity (`agy`, cycling across T3 profiles), and then fails over to any configured direct API key (`openai`, `google`, `openrouter`, or OpenAI-compatible `api`). Inspect content before enabling: when routing is needed, it can send short descriptions of the shortlisted guides. The editor sees approved findings, gaps and excerpts for the subject and at most two selected neighbors. Each installed guide can include up to two explicitly linked Markdown excerpts under `references/` (2,400 bytes combined). Scripts, raw media and source, project and synthesis ledgers are excluded. A paraphrased duplicate requires a full quoted instruction and a fresh equivalence comparison without the editor's verdict. These checks are fallible, not independent human approval.

For consolidation, compare the proposed entry points in `preserve_routes`. For subdivision, inspect `branches` and `retain_in_parent`: ranges count lines from the guide body, excluding frontmatter. Preserve shared rules and verify both intended prompts and near misses before manually changing a hierarchy.

Read the proposal and inspect the underlying guide before authorizing assisted publication. `skill-drawer review --publish FILENAME` accepts the current listed basename, not a path. Unchanged `create` and `extend` decisions for report findings and `keep` for a staged guide can publish. Verify the source and trigger, especially claims of equivalent meaning. Conflicts, compression, reorganization, merges and splits require manual judgment. Ordinary preflight and resolution never run the reviewer.

### Conditional specialists

“Build a landing page” loads design guidance, not an experiment or a component catalog. “Build a landing page with scroll transitions” can load both design and motion. To offer a specialist without loading it by default, add a condition to the parent's frontmatter:

```yaml
branches: ["button-design: CTA styling or interaction states"]
```

Give the child its own specific triggers. In `trigger:button animate|animation|transition`, require `button` and one of the alternatives. Up to four optional pointers appear with an exact read-only lookup; missing, unsourced and user-only targets are omitted. Links are directional and refreshed on graph build. Existing installations keep their own copies on import: review and merge changed triggers in managed guides before rebuilding. For private landing-page experiment guides use explicit cues such as `trigger:ab test landing` or `trigger:landing experiment`, not the page name alone.

For optional examples only, wrap a block between `<!-- when: scroll gallery -->` and `<!-- end -->` on their own lines. Automatic loading shows this block when either term matches. Leave requirements and checks outside blocks. Manual resolution returns the whole guide. A separate request to find a saved item does not replace a procedure. With a compatible Cortex index, explicit saved-item lookups can also return a single unambiguous two-term match when stronger matches are absent.

## Verify

```sh
python -m unittest
python -m unittest cortex_integration           # with optional Cortex installed
python -m eval_skill_editorial --run           # Cortex + metered OMP; isolated fixtures, no downstream tasks
bun test ./test_skill_preflight_context.ts      # installed OMP extension
python -m eval_skill_preflight --split research # after approving the bundled research guide
python -m eval_skill_preflight --split all      # requires the original curated local collection
python -m eval_skill_navigation --manifest retrieval_scenarios.json --retrieval-only
python -m eval_skill_navigation --manifest hierarchy_holdout.json --retrieval-only
```

`--retrieval-only` restricts fresh sessions to local guide reads and literal read-only drawer/graph queries, then requires `READY` rather than an answer. Don't install `integrations/retrieval-only.ts` as a normal hook. Use `--arm none` for native reads without the drawer or `--arm oracle` to inject the expected eligible guides and saved items, not the references. Run the oracle with the optional Cortex environment for saved items. `summary.end_to_end` keeps invalid sessions in the denominator. A clean case requires all expected guides, branch references and specified knowledge, without unexpected guides. This measures delivery, not task performance.

The navigation evaluator launches real OMP sessions with Sol 6.2 medium and consumes quota. It reports derived evidence, not raw messages. The research cases use the bundled guide; other scenarios assume matching local guides. `--no-preflight` tests manual discovery, not injection. Missing skills, interrupted sessions and missing answer signals are not successes. Regex checks are evidence of specific answer content, not a general quality assessment.
