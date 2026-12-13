# Skill Drawer

Keep a large local collection of agent procedures outside the model's permanent context. One small router handles explicit lookups. Optional turn-start hooks attach a relevant guide, or two for separate tasks or an explicitly requested specialization. Long procedures stay in files until the agent reads the relevant branch.

## Install

Python 3.11+ on Linux. From this checkout:

```sh
uv tool install --editable .
skill-drawer import ./skills                 # preview placement and conflicts
skill-drawer import ./skills --apply         # install the bundled research and frontend guides
skill-drawer export-router --install-harnesses
skill-drawer resolve --no-mark-used -- research-engine
printf '%s' 'Plan a literature review on forecast instability' | skill-drawer preflight --format json
```

The default parent state is `$XDG_STATE_HOME/ig-sync` (normally `~/.local/state/ig-sync`), preserving existing installations. Only the `skill-drawer/` subtree holds the drawer. Specify `--state DIR` before the command to use another parent. State is private; never commit it. The standalone command replaces `saved-sync skill`.

**Optional Cortex integration:** install with `uv tool install --editable . --with-editable ../yt-cortex` instead for the reviewed knowledge index, admission-checked `from-report`, maintenance inbox and optional model-backed `--refine`. `saved-sync graph find` is the separate Cortex CLI. No media or account access is needed for local skills. Model refinement sends content to the selected backend; review inputs first.

## Connect an agent

Install only the router as a native skill. With OMP, copy `integrations/skill-drawer-preflight.ts` to `~/.omp/agent/extensions/` and `integrations/omp-rule.md` to `~/.omp/agent/rules/skill-drawer-navigation.md`. The extension uses `~/.local/bin/skill-drawer` with a 1.5 second timeout. Bare continuations like “keep going” reuse the current note without another lookup; a new request starts clean, even if it has no matches. For Antigravity, copy `integrations/agy-rule.md` to `~/.gemini/config/rules/skill-drawer-navigation.md` and merge this entry into `~/.gemini/config/hooks.json` (use the absolute executable path):

```json
{"skill-drawer-preflight":{"PreInvocation":[{"type":"command","command":"skill-drawer preflight --format agy-hook","timeout":2}]}}
```

Restart the harness after hook changes. The hooks read prompts locally and never execute bundled scripts. Only import reviewed folders: import copies the directory including symlink targets. No sources means manual discovery. `invocation: user` or `disable-model-invocation: true` requires exact manual lookup. Use `tags: ["trigger:literature review", "trigger:research gap"]` for broad skills to require a coherent group of terms. Names must be unique; a subcategory holds five skills and a domain six subcategories. Import skips existing entries. After editing managed files use `skill-drawer drawers --rebuild` and `skill-drawer graph build`.

## Create and maintain guides

- For a reviewed GitHub checkout, select its relevant README, scripts or notes: `skill-drawer from-script README.md tools/check.py --name audit-exports --use-when 'checking exported row counts' --not-for 'modifying production records'`. No scripts run. Check the cited lines; static cues are excerpts, not a complete analysis. The bundle retains original files. Use `import` for an existing skill folder.
- For Instagram and YouTube, review findings in Cortex first. Use `skill-drawer from-report POST_ID ... --name SLUG --use-when 'specific task'`. Only current skill admissions qualify. Project-only results stay references. Repeated instructions share one step; citations, review decisions and gaps stay in `references/sources.md`. Required long steps link to their exact text.
- Extend a managed guide with `skill-drawer synthesize SLUG POST_ID ...`. Save the output's `review` object as JSON. Compare source evidence, gaps and local rules; matches are lexical hints, not proof. For each finding set a `reason` and `action`: `add` uses the exact instruction (shorter `text` may remove a leading courtesy, not rewrite the rule), `covered` identifies an equivalent existing step, `hold` keeps disputed material in maintenance, `reference` records a project only. Preview with `--review FILE`, then append `--apply` after checking additions and token count. Bundle or admission changes invalidate a review. Authored content and triggers stay intact. The original bundle is archived and `references/synthesis.md` retains the evidence and decisions. Reconcile changed or held sources manually.
- `--refine` returns proposed prose for review rather than replacing source instructions. `--force` archives the previous bundle under `skill-drawer/archive/` before replacing it. Include all contributing sources and reconcile local edits first.
- Preview `skill-drawer maintain --watch-dir DIR`. It records a digest and queues changed approvals, missing evidence and upstream edits, including reference changes. `--apply` remembers the directory, archives superseded guides and compresses eligible material. `--import-new` does not replace existing guides. Reconcile changed bundles manually; matching copies clear the alert. `--consolidate-sprawl` requires matching procedures without protected links or assets. Review unresolved size warnings rather than cutting required steps.

### Incremental semantic review

With Cortex installed, `skill-drawer review` shows current jobs without launching a model. `skill-drawer review --run` checks up to three pending neighborhoods, saving advisory JSON beside the reported index under `skill-drawer/reviews/`. First pass baselines existing healthy guides. Later passes consider new or changed bundles, approved findings, evidence drift, registered upstream arrivals, conflicts, overlap and compression candidates. Unchanged completed reviews are reused.

`skill-drawer schedule --review` previews a separate user service. Add `--install` to watch Cortex's reviewed database and Drawer's catalog and reconcile weekly; use `--remove` to stop it. Run `skill-drawer review --run` once at setup. This does not enable automatic publication or pruning. Manual runs accept `--model-backend omp` or `agy` and `--limit 1` through `8` jobs. Budget checks occur between launches (40k tokens and $0.50 estimated OMP cost per pass; Antigravity uses account quota). Failed jobs remain pending with a one-hour cooldown.

Review uses OMP first and sandboxed Antigravity plan mode on provider failure. Inspect content before enabling: routing can send up to 48 names and short descriptions to find related tasks even without shared words. The editor sees approved findings, gaps and selected guide excerpts (subject plus at most two neighbors). Each installed guide can include up to two explicitly linked Markdown excerpts under `references/` (2,400 bytes combined). Scripts, raw media and source, project and synthesis ledgers are excluded. A paraphrased duplicate requires a full quoted instruction and a fresh equivalence comparison without the editor's verdict. These checks are fallible, not independent human approval.

For consolidation, compare the proposed entry points in `preserve_routes`. For subdivision, inspect `branches` and `retain_in_parent`: ranges count lines from the guide body, excluding frontmatter. Preserve shared rules and verify both intended prompts and near misses before manually changing a hierarchy.

Read the proposal file before approving. `skill-drawer review --publish FILENAME` accepts the listed basename, not a path. Only unchanged `create` and `extend` proposals can publish. Verify the source and trigger, especially claims of equivalent meaning. Conflicts, compression, reorganization, merges and splits require manual judgment. Ordinary preflight and resolution never run the reviewer.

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
python -m eval_skill_preflight --split research # after importing the bundled guide
python -m eval_skill_preflight --split all      # requires the original curated local collection
python -m eval_skill_navigation --manifest retrieval_scenarios.json --retrieval-only
python -m eval_skill_navigation --manifest hierarchy_holdout.json --retrieval-only
```

`--retrieval-only` restricts fresh sessions to local guide reads and literal read-only drawer/graph queries, then requires `READY` rather than an answer. Don't install `integrations/retrieval-only.ts` as a normal hook. Use `--arm none` for native reads without the drawer or `--arm oracle` to inject the expected eligible guides and saved items, not the references. Run the oracle with the optional Cortex environment for saved items. `summary.end_to_end` keeps invalid sessions in the denominator. A clean case requires all expected guides, branch references and specified knowledge, without unexpected guides. This measures delivery, not task performance.

The navigation evaluator launches real OMP sessions with Sol 6.2 medium and consumes quota. It reports derived evidence, not raw messages. The research cases use the bundled guide; other scenarios assume matching local guides. `--no-preflight` tests manual discovery, not injection. Missing skills, interrupted sessions and missing answer signals are not successes. Regex checks are evidence of specific answer content, not a general quality assessment.
