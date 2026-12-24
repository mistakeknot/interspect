# interspect — Development Guide

## Canonical References
1. [`PHILOSOPHY.md`](./PHILOSOPHY.md) — direction for ideation and planning decisions.
2. `CLAUDE.md` — implementation details, architecture, testing, and release workflow.

> Cross-AI documentation for interspect. Works with Claude Code, Codex CLI, and other AI coding tools.

## Quick Reference

| Item | Value |
|------|-------|
| Repo | `https://github.com/mistakeknot/interspect` |
| Namespace | `interspect:` |
| Manifest | `.claude-plugin/plugin.json` |
| Components | 0 skills, 18 commands (7 model-invocable, 11 user-only), 0 agents, 3 hooks (SessionStart + PostToolUse + Stop), 1 script |
| License | MIT |

### Release workflow
```bash
scripts/bump-version.sh <version>   # bump, commit, push, publish
```

## Overview

**interspect** is an agent performance profiler and routing optimizer — a Clavain companion plugin. Collects evidence about flux-drive agent accuracy, proposes routing overrides for underperforming agents, and monitors canary periods.

**Problem:** Flux-drive agents have variable quality per domain. Bad routing wastes tokens and produces poor reviews. No evidence-based way to tune agent selection.

**Solution:** Three hooks collect evidence passively. 18 commands provide analysis, override management, and canary monitoring. Evidence stored in SQLite; routing overrides written to `.claude/routing-overrides.json`.

**Plugin Type:** Claude Code command + hook plugin (Clavain companion)
**Current Version:** see `.claude-plugin/plugin.json` (this line used to hardcode a version and rotted 18 releases behind)

## Architecture

```
interspect/
├── .claude-plugin/
│   └── plugin.json               # Metadata only (commands/hooks via convention)
├── commands/                     # 18 total — see § Commands for the full index
│   ├── interspect.md             # Main analysis — detect patterns, classify, report
│   ├── interspect-status.md      # Overview — sessions, evidence, canaries
│   ├── interspect-evidence.md    # Detailed agent evidence view
│   ├── interspect-correction.md  # Record manual correction event
│   ├── interspect-propose.md     # Propose routing override from patterns
│   ├── interspect-override.md    # Apply routing override directly
│   ├── interspect-revert.md      # Revert override or disable overlays
│   ├── interspect-approve.md     # Approve pending modification
│   ├── interspect-health.md      # Signal diagnostics
│   ├── interspect-tune.md        # Prompt/CLAUDE.md/skill overlay generation
│   ├── interspect-effectiveness.md  # Routing effectiveness metrics
│   ├── interspect-reset.md       # Nuclear reset
│   ├── calibrate.md              # Compute agent scores + delegation stats
│   ├── calibrate-audit.md        # Calibration drift self-audit
│   ├── delegation-status.md      # Delegation routing status
│   ├── interspect-enable-autonomy.md
│   ├── interspect-disable-autonomy.md
│   └── interspect-unblock.md     # Unblock stalled modification
├── hooks/
│   ├── hooks.json                # SessionStart + PostToolUse(Task) + Stop
│   ├── lib-interspect.sh         # Core library (114KB monolith)
│   ├── interspect-session.sh     # SessionStart: record, consume kernel events, canary check
│   ├── interspect-evidence.sh    # PostToolUse: record evidence on Task tool use
│   └── interspect-session-end.sh # Stop: close session record
├── scripts/
│   └── bump-version.sh
├── CLAUDE.md
├── AGENTS.md                     # This file
├── PHILOSOPHY.md
└── LICENSE
```

## Commands

All 18 commands are user-invocable by typing them. Rows marked ⌨ carry
`disable-model-invocation: true`: Claude will not reach for them on its own, and
their descriptions are not loaded into context every session. Everything else is
identical — they run exactly the same when you type them.

Note the namespace: most files are named `interspect-*`, so the invocation is
`/interspect:interspect-status`, not `/interspect:status`. Only `interspect`,
`calibrate`, `calibrate-audit`, and `delegation-status` take the short form.

### Model-invocable (7)

These stay advertised because a hook or a shipped skill nudges toward them at
runtime — demoting them would break the nudge.

| Command | Purpose | Nudged by |
|---------|---------|-----------|
| `/interspect:interspect` | Analyze evidence — detect patterns, classify by counting-rule thresholds | main entry |
| `/interspect:interspect-status` | Overview — session counts, evidence stats, active canaries, modifications | canary alert (SessionStart) |
| `/interspect:interspect-revert` | Revert a routing override, an agent overlay, or a tool remediation | canary alert (SessionStart) |
| `/interspect:interspect-approve` | Promote pending proposals to active routing overrides | pending-proposal summary |
| `/interspect:interspect-propose` | Detect routing-eligible patterns and propose agent exclusions | `lib-interspect.sh` |
| `/interspect:interspect-correction` | Record that an agent got something wrong | interflux `flux-engine` skill |
| `/interspect:calibrate` | Compute agent scores and delegation stats; write routing + delegation calibration | `fd-eval-calibration-metrics` |

### User-invocable only (11) ⌨

Operator verbs — you reach for these deliberately; Claude has no reason to pick
them mid-task.

| Command | Purpose |
|---------|---------|
| `/interspect:interspect-tune` ⌨ | Generate a prompt tuning overlay for an agent, a CLAUDE.md remediation for a tool source, or a skill overlay |
| `/interspect:interspect-effectiveness` ⌨ | Routing effectiveness — override rate trends, per-agent impact, recommendations |
| `/interspect:interspect-evidence` ⌨ | Detailed evidence for one agent — event breakdown, timeline, recent events |
| `/interspect:interspect-health` ⌨ | Signal collection diagnostics — evidence channels, dark sessions, DB health |
| `/interspect:interspect-override` ⌨ | Manually exclude an agent from flux-drive triage, bypassing evidence requirements |
| `/interspect:interspect-unblock` ⌨ | Remove a pattern from the routing override blacklist |
| `/interspect:interspect-enable-autonomy` ⌨ | Enable autonomous mode — low/medium-risk overrides auto-apply with canary monitoring |
| `/interspect:interspect-disable-autonomy` ⌨ | Disable autonomous mode — all overrides require explicit approval |
| `/interspect:interspect-reset` ⌨ | Nuclear reset — revert all active modifications, clear evidence, archive data |
| `/interspect:calibrate-audit` ⌨ | Self-audit calibration — compare current ranking vs an N-day-old snapshot, flag drift |
| `/interspect:delegation-status` ⌨ | Delegation routing status — pass rates, recent outcomes, calibration state |

## Hooks

| Hook | Event | Purpose |
|------|-------|---------|
| `interspect-session.sh` | SessionStart | Record session, consume kernel events, check canary alerts |
| `interspect-evidence.sh` | PostToolUse (Task) | Record evidence from Task tool use |
| `interspect-session-end.sh` | Stop | Close session record |

## Project root

One rule resolves the project root across hooks, commands, and standalone Python
scripts (`_interspect_project_root` in `hooks/lib-interspect.sh`,
`resolve_project_root` in `scripts/project_root.py`): `CLAUDE_PROJECT_DIR` if
set, otherwise the git repository root. It never walks ancestor `.clavain`
directories, never falls back to the current working directory, and refuses `/`,
shared temp directories (`/tmp`, `/var/tmp`, `/private/tmp`, `/private/var/tmp`,
`/dev/shm`), symlinks to them, non-directories, a relative `CLAUDE_PROJECT_DIR`,
and paths that contain a newline. A path containing `..` is resolved to its real
folder first, because after a link `..` can name two different folders. Callers
must handle failure without constructing paths such as `/.clavain/...`.

- **Project files:** get every default path below the root from
  `_interspect_project_path` or `_interspect_project_db` (shell), or `project_path`
  or `project_db` (Python). They refuse a symbolic link in any part below the root
  and a file with more than one hard link, because either can belong to another
  project. A database is refused with its `-wal`, `-shm`, `-journal`, lock and cache
  files. The root itself may be a link, and `INTERSPECT_PRIVATE_DB` may point
  elsewhere.
- **Unknown counts:** print `unavailable (<reason>)`, never 0.
- **Collectors:** `--limit` counts signals written, not rows examined, so rows
  without an answer stay pending and never hide later ones.
- **Git:** call it through `_interspect_git -C "$root"`, never plain `git`.
  Inherited variables such as `GIT_DIR` override `-C`, so the wrapper clears them.
- **Kernel (`ic`):** call it through `_interspect_ic`, never plain `ic`, which
  would pick a database at or above the current directory. A project without its
  own `.clavain/intercore.db` gets no kernel reads or cursor changes. A stored
  event position that `ic` could not read pauses all kernel evidence, because `ic`
  would start again from 0 and repeat old events.
  Hooks do this silently; `/interspect:interspect-status` shows the reason
  (`_interspect_kernel_report`).
- **`clavain-cli`:** it works on `$CLAVAIN_DIR/interspect`, so set `CLAVAIN_DIR` to
  the selected project's `.clavain`.

Explicit overrides keep their documented behavior: `INTERSPECT_PRIVATE_DB`
redirects hook/library evidence storage, `INTERSPECT_DB` overrides the ledger
path in `scripts/harness_write.py`, and `--db`/`--repo-root` override standalone
Python scripts.

## Core Library

`hooks/lib-interspect.sh` (114KB) is the monolithic core. All commands source it. Discovery path: first checks `~/.claude/plugins/cache/*/clavain/*/hooks/lib-interspect.sh`, then `~/projects/*/os/clavain/hooks/lib-interspect.sh`. Uses path search (not `$CLAUDE_PLUGIN_ROOT`) to enable sourcing from Clavain hooks.

## Canary Monitoring

When a routing override is applied, it enters a canary period:
- **Window:** 20 uses over 14 days
- **Alert threshold:** 20% regression
- SessionStart hook injects `additionalContext` warning if canary alerts exist

Skill overlays carry their own canary (`skill_canary_samples`, keyed by the
applying `modifications.id`): the trigger is **any single signal regressing >20% AND
the composite regressing >10%**, checked by
`_interspect_evaluate_skill_canary`. No hook or command records samples or calls
it, so overlays are not reverted automatically.

## Skill Calibration

> **Frozen.** No hook or `/interspect:calibrate` run collects skill evidence,
> signals or scores any more. Existing rows, tables and scripts stay, so old data
> can still be read. The rest of this section describes the loop as it was built.

Generalizes the routing loop from `source_kind='agent'` to skills. Pipeline:

`~/.claude/audit.log` (tool=Skill) → `ingest-skill-audit.py` → `evidence(source_kind='skill')`
→ four collectors (`scripts/signals/collect_{tokens,bead_close,no_redirect,error}.py`) → `skill_signals`
→ `infer-skill-goals.py` (Haiku one-shot, `skill_goals`) → `score-skills.py` (weighted composite, `skills` block in `routing-calibration.json`, `schema_version:3`)
→ `/interspect:interspect-tune --source-kind=skill` → overlay at `~/.claude/skill-overlays/` + `kind:"skill_tune"` override. The canary tables and helpers exist, but no hook or command ever sampled or evaluated them, so nothing was promoted or reverted automatically.

- **Signal→goal mapping:** `tokens→speed`, `error→precision`, `no_redirect→precision` (0.5×), `bead_close→completeness`.
- **Per-action autonomy:** `tighten_description` / `when_to_use_add` auto-apply under `/interspect:interspect-enable-autonomy`; `skill_md_body_rewrite` / `availability` are propose-only (safe-list in `skill-autonomy-policy.json`).
- All `/interspect:{tune,propose,approve,revert,status,effectiveness,health}` accept `--source-kind=skill`.
- Optional `intermesh.route.v1` receipts enter the same evidence table as `event='skill_route'` decision rows. They carry no synthetic success signal; `route_id` is retained for later outcome attachment.

## Data Storage

To store hook evidence outside the project, set `INTERSPECT_PRIVATE_DB` to an
absolute database path in an existing, user-owned directory with mode `0700`.
The directory path must contain no symlink components. Existing database files
and SQLite sidecars must be owned regular files with one link. New databases
are created exclusively with mode `0600`. Invalid overrides fail telemetry
without falling back to project storage. Keep the same environment when running
shared-library analysis commands against that evidence; standalone Python
collectors require their existing `--db` option. The skill scorer, when
run by hand, uses its `--db` database and writes its output beside it.
No data is migrated or deleted. The default remains project-local when the
variable is unset; a set-but-empty value is invalid. Python is required only
for override validation. Mode checks do not attest macOS ACLs; the operator
must provision the directory without additional ACL grants. This redirects
evidence storage, not project policy, overlays or cross-project discovery.
Automatic project calibration is skipped in private mode because those
calibrators assume project-local evidence. Collection and session accounting
remain active. `INTERSPECT_DB` retains its prior meaning for other companions;
this new variable does not intercept it. Resolve macOS temporary paths with
`realpath` before use. Validation does not protect against concurrent changes
by the directory owner or writable ancestors.
If no project root can be resolved, initialization now exits without creating
an `overlays` directory in the working directory.

- **Evidence DB:** `.clavain/interspect/interspect.db` (SQLite, per-project). Tables include `evidence` (with `source_kind` ∈ `agent|tool|pattern|skill`), `canary`/`canary_samples` (agent/tool canaries), and the skill-calibration tables `skill_goals`, `skill_signals`, `skill_canary_samples`.
- **Routing overrides:** `.claude/routing-overrides.json` (cross-repo contract). Carries agent `exclude`/`propose` entries plus `kind:"skill_tune"` entries.
- **Skill overlays:** `~/.claude/skill-overlays/<plugin>:<skill>.md` (USER HOME — read by the Claude Code skill loader, not repo-tracked).
- **Skill autonomy policy:** `.clavain/interspect/skill-autonomy-policy.json` (per-action safe-list; defaults baked into `lib-interspect.sh`).
- **Protected paths:** `.clavain/interspect/protected-paths.json`

## Integration Points

| Tool | Relationship |
|------|-------------|
| Clavain | Primary integration — Clavain discovers interspect via `_discover_interspect_plugin()`, sources `lib-interspect.sh` |
| Intercore | Dual-read from `interspect_events` kernel table via `ic interspect query`; kernel events consumed at session start |
| flux-drive agents | The subjects being profiled; routing overrides target flux-drive agent IDs |
| interpulse | interpulse monitors context pressure; interspect monitors routing quality (complementary) |
| tool-time | **Boundary:** tool-time continues to own `~/.claude/tool-time/events.jsonl` for its community-comparison flows. Completed Claude skill-invocation signals come from `~/.claude/audit.log`; Interspect never reads or writes tool-time's event log. The two share no storage. |
| Intermesh | Optional routing-decision input from `~/.local/state/intermesh/routes.jsonl`; Interspect owns outcome attachment and calibration, while Intermesh never writes Interspect state. |
| skills (Skill loader) | The subjects of skill calibration; skill overlays at `~/.claude/skill-overlays/` are merged over source SKILL.md by the loader |

## Testing

The low-confidence gate requires Python 3.12+ and SQLite JSON1. Run
`bash tests/shell/test_low_confidence_gate.sh` and the structural `test_gate_*.py`
tests as well as the suite below. Standalone clones need the existing shared
structural fixtures on `PYTHONPATH`.

Gate identities are caller assertions, not authenticated sessions. Direct DB
writers are trusted. Canonical `gate_*` columns and structured keys are separate
from diagnostics; review/finding IDs preserve ASCII case and match exactly
(including `P0-1` and ISO timestamp review IDs). Missing review
identity uses explicit session scope, never a special `unscoped:` prefix.
Generated `basename@timestamp` review IDs reject `@` in the basename so their
component boundary is unique; explicit review/finding IDs still allow `:` and `@`.
Migration audits and re-quarantines legacy lifts, holds invalid rows, and lists
all previously eligible rows it holds, including expired context-only flags.
Guard revision 3 also permanently holds pre-existing review IDs containing more
than one `@`: earlier generators did not preserve a unique basename/timestamp
boundary. These rows retain diagnostics/audits but no usable corroboration key,
even if the ID was explicit. New unambiguous generation remains supported;
re-running a repair conservatively holds this shape again.
Override reconciliation uses SQLite integer-ID affinity (including string IDs)
and retained audits, reports affected overrides, and never reverses them.
A migration error stops gate
writes. See `CLAUDE.md` for rollout, rollback and trust-boundary acceptance.

All agent producers pass confidence classification through the Python gate.
Disagreement events honor top-level or nested true flags for every dismissal;
malformed nested contexts and non-boolean flags are rejected. Missing top-level
classification remains conservatively held. Execution-defect and kernel consumers validate raw JSON before shell
extraction and preserve top-level/nested flags; their flagged rows without a
valid routing tuple stay held at v0. Persistent triggers reject agent flag/context
mismatches. Non-agent shell and skill-audit writes remain independent; harness
writes use `source_kind=memory`, which the existing production CHECK does not
support (an independent schema mismatch, not a reason to relax gate guards).
JSON1 is checked at startup. Base-era NULL finding keys are permanently v0;
rollback retains audits, and a reviewed forward migration can reuse them.
Delegation, tool canary, review/decomposition/plan calibration, and skill signal
readers enforce both ordinary quarantine and corroboration eligibility. Python
`eligible_sql` mirrors `_interspect_eligible_sql`, with executable parity tests.
Skill scoring, tuning, invocation counts, baselines and goal refinement share
`skill_signal_eligible_sql` / `_interspect_skill_signal_eligible_sql`: the backing
evidence must match invocation ID, skill and session. No eligible signals means
no overlay body and no refined goal weights. Canary sample creation requires a
matching collected signal with eligible evidence; evaluation and status recheck
that relationship so later quarantine or migration excludes retained samples
from counts and averages. Samples without a matching signal are ineligible.
Raw diagnostic counts and gate-control scans intentionally retain held rows.

Guard revision 4 invalidates agent canaries whose sample sessions or baseline/
monitoring windows overlap previously exposed evidence re-held by migration.
Affected canaries become `needs_review`; their samples are deleted, usage reset,
and numeric baselines cleared. The migration summary lists their IDs and
`interspect_gate_override_review` retains the previous canary and samples with
affected evidence IDs. Evaluation cannot pass/alert these canaries, and status
ignores any retained samples under them. Missing historical window metadata is
handled conservatively; operators must reconcile and establish a new canary.
Overrides remain unchanged. Path-aware override reconciliation is repeatable
even after an implicit migration without a routing-overrides path. The retained
`interspect_gate_exposed` IDs also cover later lifts when the original immutable
audit snapshot captured a held row.

Canary matching resolves the backing agent separately from the modification
identity: an overlay canary's compound `agent/overlay` group_id invalidates by the
part before `/` (its baseline is computed from that agent's evidence), and a row
matches by any source recorded for it, including the `gate_source`/`source` kept in
its first audit, because a revision-3 repair clears canonical identities of
ambiguous review IDs. Revision 3 kept no exposure table, so a row its audit shows
as held (never corroborated) is treated as possibly exposed: a later lift followed
by another repair would otherwise leave audit and row both merely held. This
over-invalidates conservatively; operators review the listed canaries. Reverting
an override or overlay also closes its `needs_review` canaries, and
`/interspect:interspect-status` reports them as invalidated (not "collecting").
`calibrate-audit.py` `defect_escape_rate` uses `skill_signal_eligible_sql`, so
signals tied to ineligible, quarantined or missing invocations never count.
`interspect-status`, `-propose`, `-approve` and `-tune` stop with an error when
`_interspect_ensure_db` (including the gate migration) fails, before any decision
read or canary evaluation. Migration reconciles the validated
`FLUX_ROUTING_OVERRIDES_PATH` (default `.claude/routing-overrides.json`) and fails
on an unsafe path. Tool-mode tuning validates `$TARGET` and SQL-escapes it.

Finished-session agent sampling deliberately ignores ordinary time quarantine
(48 hours by default), while excluding held low-confidence findings. Other
decision readers retain the full eligibility predicate. Autonomy and agent
scoring count canonical `gate_session` identities (lowercase raw session fallback)
and use `gate_source` when present; sampling uses canonical session IDs for
aggregation and use deduplication. The audit trend's agreement, diversity and
evidence count exclude ineligible evidence. Agent tune targets must match the
agent-name regex and are SQL-escaped before querying.

```bash
cd tests && uv run pytest -q
```

## Decay Policy

Evidence and calibration data (C2) follow intermem's decay model:

| Data type | Grace period | Decay rate | Hysteresis | Action |
|-----------|-------------|------------|------------|--------|
| Evidence records | 90 days | Excluded from analysis after 90d | N/A | Old evidence not counted in pattern detection |
| Canary windows | 14 days | Window expires after 14d or 20 uses | N/A | Auto-evaluated at expiry |
| Routing overrides | None | Permanent until reverted | N/A | Manual revert via `/interspect:interspect-revert` |
| Session records | 90 days | Excluded from baseline after 90d | N/A | Old sessions not counted in canary baselines |

**Standard pattern:** Grace period → linear exclusion → no hysteresis needed (evidence is append-only, not demotable). Interspect uses a 90-day rolling window rather than per-entry decay because evidence is statistical — individual records don't go "stale," but old aggregate patterns lose relevance.

## Signed Evidence (moat play)

Interspect can emit **HMAC-signed action receipts** for routing-calibration events, turning its evidence trail into portable, third-party-verifiable proof. This is the "every action produces evidence" principle made cryptographic. See `docs/canon/signed-receipts-v1.md` for the receipt schema, canonicalization, and trust model.

- **Opt-in**: set `INTERSPECT_SIGNED_RECEIPTS=1`. Off by default (zero overhead on the evidence hot path).
- **Agent identity**: receipts are signed as `sylveste://agent/interspect#<rotation_epoch>`. The signing key self-provisions on first use under `.clavain/keys/receipts/` (canon §Key handling).
- **Substrate**: `ic receipt emit` (sign + store), `ic receipt verify <id> | --since=<dur>` (verify, exit 0=valid/1=not-found/2=bad-sig/3=bad-schema/4=unknown-key), `ic receipt keygen` (rotate). Receipts live in the **intercore** DB (`action_receipts`, schema v35), not the interspect DB.
- **Wired now**: routing-**override** applications (via `_interspect_emit_receipt` in `_interspect_insert_evidence`, fail-open). The emission is guarded so a signing failure never breaks evidence recording.
- **Not yet wired** (follow-up): proposal and canary-evaluation paths are distinct code paths and are tracked separately. `/interspect:interspect-status` surfaces the current interspect signed-receipt count.
- **Prerequisite**: the intercore DB must be migrated to schema v35 (`ic init` or normal migration). Without it, emission fails open (no receipt, no error).

## Known Constraints

- `lib-interspect.sh` is 114KB — monolithic by necessity (all commands need the same DB/routing/canary functions)
- plugin.json has no `commands` or `hooks` keys — they load via convention (commands/ dir, hooks/hooks.json)
- Missing README.md (interspect is the only repo without one)
- Discovery uses path search rather than `$CLAUDE_PLUGIN_ROOT` — required for cross-plugin sourcing from Clavain
