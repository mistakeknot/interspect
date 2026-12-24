# interspect

Evidence store and manual exclusions for flux-drive reviewers in Claude Code. Records corrections you make by hand and evidence other tools write, reports what is stored, and lets you exclude an agent by hand. Clavain companion plugin.

> Automatic collection is **frozen**: no hook records sessions or agent dispatches, or copies kernel events into the store.
>
> Reviewer picking is **frozen**: nothing samples or judges canaries, calibrates scores, proposes exclusions or loads overlays into a session. Exclusions you made stay in force, stored data stays, and manual corrections still work.

## Installation

```bash
claude plugin add interspect@interagency-marketplace
claude plugin update interspect@interagency-marketplace
```

## Usage

```bash
# Core workflow
/interspect              # Analyze evidence, detect patterns, report readiness
/interspect:interspect-status       # Overview — stored evidence, canaries, modifications
/interspect:interspect-evidence     # Detailed agent evidence view

# Corrections
/interspect:interspect-correction   # Record a manual correction event

# Routing overrides
/interspect:interspect-override     # Exclude an agent by hand
/interspect:interspect-revert       # Revert override or disable overlays

# Diagnostics
/interspect:interspect-health       # Evidence store diagnostics
/interspect:interspect-disable-autonomy  # Clear the stored autonomy setting, or revert all exclusions
/interspect:interspect-unblock      # Remove a blacklist entry

# Frozen: these only say so
# /interspect:calibrate, and /interspect:interspect-{propose,approve,tune,enable-autonomy}

# Skill calibration, frozen: stored data only (add --source-kind=skill to most commands)
/interspect:interspect-status --source-kind=skill                  # Skill calibration view
/interspect:interspect-health --source-kind=skill                  # Skill signal coverage
```

## How It Works

One hook runs, at **SessionStart**. It creates the evidence store if it is missing, and lists current exclusions and any stored canary alert. It records nothing about the session.

Evidence is kept in SQLite (`.clavain/interspect/interspect.db`). `/interspect` reports patterns that reach the counting-rule thresholds, but nothing acts on them. An exclusion made by hand stays until you revert it; its effect is not monitored.

### SessionEnd routing calibration

Frozen. Clavain still calls `scripts/write-routing-calibration.sh` when a session
ends; it now exits `2` (a valid no-op) without opening the evidence store or
changing the routing calibration file. A calibration file that already exists is
left as it is, and its readers keep using it.

## Skill Calibration

> **Frozen.** No hook or `/interspect:calibrate` run collects skill evidence,
> signals or scores any more. Existing rows, tables and scripts stay, so old data
> can still be read. The rest of this section describes the loop as it was built.

The same closed loop also tunes **skills**, not just agents. Every Claude Code
`Skill` invocation captured in `~/.claude/audit.log` is drained into the evidence
store (`source_kind='skill'`), scored across four signals (`tokens`, `error`,
`no_redirect`, `bead_close`) against per-skill goal weights, and — when a skill's
description triggers too eagerly or too rarely — turned into an overlay at
`~/.claude/skill-overlays/<plugin>:<skill>.md` that the skill loader merges over
the source SKILL.md. Safe-list patches (`tighten_description`, `when_to_use_add`)
auto-apply under autonomy; body rewrites and availability changes are always
propose-only. Nothing monitors an applied overlay or reverts it automatically. Interspect reads only `~/.claude/audit.log` for
completed Claude skill invocations; `tool-time` keeps its own `events.jsonl`
untouched.

When Intermesh was installed, the former Stop hook also drained
`~/.local/state/intermesh/routes.jsonl`. Each `intermesh.route.v1` candidate is
stored as `skill_route` decision evidence with its `route_id`, but no success
signal is created until an actual outcome is observed. Intermesh never writes
the Interspect database or calibration artifacts.

## Architecture

- **18 commands** — analysis, manual exclusions, diagnostics; five are frozen
- **1 hook** — SessionStart: creates the store, shows exclusions and stored alerts
- **1 core library** — `hooks/lib-interspect.sh` (sourced by the commands and the hook)
- **SQLite storage** — per-project evidence database
- **Routing overrides** — `.claude/routing-overrides.json` (cross-repo contract)

## License

MIT
