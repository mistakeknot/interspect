---
name: interspect-effectiveness
description: Show routing effectiveness metrics — override rate trends, per-agent impact, and actionable recommendations
argument-hint: "[--window=30]"
disable-model-invocation: true
---

# Interspect Effectiveness

Show the impact of routing changes on review quality.

<effectiveness_args> #$ARGUMENTS </effectiveness_args>

## Locate Library

```bash
INTERSPECT_LIB="${CLAUDE_PLUGIN_ROOT}/hooks/lib-interspect.sh"
if [[ ! -f "$INTERSPECT_LIB" ]]; then
    INTERSPECT_LIB=$(find ~/.claude/plugins/cache -path '*/interspect/*/hooks/lib-interspect.sh' -o -path '*/clavain/*/hooks/lib-interspect.sh' 2>/dev/null | head -1)
fi
if [[ -z "$INTERSPECT_LIB" || ! -f "$INTERSPECT_LIB" ]]; then
    echo "Error: Could not locate hooks/lib-interspect.sh" >&2
    exit 1
fi
source "$INTERSPECT_LIB"
_interspect_ensure_db
```

## Parse Arguments

Extract `--window=N` from `<effectiveness_args>` (default 30). Accept bare number too.
Extract `--global` flag if present.

## Generate Report

```bash
WINDOW=${window:-30}
if [[ "$GLOBAL" == "true" ]]; then
    REPORT=$(_interspect_cross_project_report "$WINDOW")
else
    REPORT=$(_interspect_effectiveness_report "$WINDOW")
fi
```

## Display

Present the effectiveness dashboard in this format:

### 1. Header
`Routing Effectiveness — Last ${WINDOW} days`

### 2. Active Overrides
Read from `_interspect_read_routing_overrides`. For each override with `action: "exclude"`:
- Show agent name, how long ago it was applied
- Query canary table for canary status (active/passed/alert)

### 3. Aggregate Metrics
From REPORT JSON:
- `Override rate: X%` with trend vs prior window from `.prior`
- `Dispatches: N across M sessions`
- `Corrections: N`

### 4. Per-Agent Table
From REPORT `.agents` array, cross-referenced with `.prior`:

| Agent | Dispatches | Rate | Trend |
|-------|-----------|------|-------|

Compute trend by comparing current override_rate with prior:
- Rate decreased by >2%: `↓ improving`
- Rate increased by >2%: `↑ declining ⚠`
- Within ±2%: `→ stable`
- No prior data: `— new`

### 5. Recommendations
- Agent with override_rate > 50%: suggest `/interspect:interspect-propose`
- Agent with declining trend (rate up >10%): warn and suggest `/interspect:interspect-evidence <agent>`
- All stable/improving: "Routing is healthy"

### 6. Global Mode (--global)

When `--global` is set, the report uses `_interspect_cross_project_report` which aggregates across all project interspect databases found under `~/projects/`.

Additional display for global mode:
- Header: `Cross-Project Routing Effectiveness — Last ${WINDOW} days (${project_count} projects)`
- Add "Projects" column to per-agent table showing project count and list
- Highlight agents appearing in >50% of projects with high override rates: "Consider global exclusion"
- Show which projects each problematic agent appears in

### 7. Skill Mode (`--source-kind=skill`)

When `--source-kind=skill` is passed, report per-skill score deltas over time
instead of agent override rates. Source: the `skills` block in
`routing-calibration.json` plus snapshot history.

```bash
if ! declare -F _interspect_db_path >/dev/null 2>&1; then
    INTERSPECT_LIB="${CLAUDE_PLUGIN_ROOT:-}/hooks/lib-interspect.sh"
    [[ -f "$INTERSPECT_LIB" ]] || INTERSPECT_LIB=$(find ~/.claude/plugins/cache -path '*/interspect/*/hooks/lib-interspect.sh' -o -path '*/clavain/*/hooks/lib-interspect.sh' 2>/dev/null | head -1)
    if [[ -z "$INTERSPECT_LIB" || ! -f "$INTERSPECT_LIB" ]]; then
        echo "Error: Could not locate hooks/lib-interspect.sh" >&2
        exit 1
    fi
    source "$INTERSPECT_LIB"
fi

CAL=""
HIST_DIR=""
CURRENT='[]'
PRIOR=""
if CALIB_DB=$(_interspect_db_path 2>/dev/null); then
    CAL="$(dirname "$CALIB_DB")/routing-calibration.json"
    HIST_DIR="$(dirname "$CAL")/calibration-history"
    # Current per-skill scores
    CURRENT=$(jq -c '[.skills[]? | {skill, score, invocations_30d, classified_from}]' "$CAL" 2>/dev/null || echo '[]')
    # Oldest snapshot in-window for the delta (reuse the agent snapshot machinery)
    PRIOR=$(ls -1 "$HIST_DIR"/*.json 2>/dev/null | sort | head -1)
fi
```

Display a leaderboard:
```
Skill Calibration — Last ${WINDOW} days

| Skill | Score | Δ vs prior | Invocations 30d | Classified | Per-signal (tok/err/no_redir/bead) |
|-------|------:|-----------:|----------------:|------------|------------------------------------|
{skills sorted by score ascending (worst first); Δ from PRIOR snapshot if present}
```

Recommendations:
- Score < 0.5 with a degrading Δ: suggest `/interspect:interspect-tune --source-kind=skill <skill>`
- Skill with an active overlay whose canary mean Δ is negative: suggest `/interspect:interspect-revert --source-kind=skill <skill>`; nothing reverts it automatically
- All stable/improving: "No regression in the stored skill results"
- Always: "Skill calibration is frozen; these results are historical"
