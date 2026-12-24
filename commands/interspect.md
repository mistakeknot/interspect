---
name: interspect
description: Analyze Interspect evidence — detect patterns, classify by counting-rule thresholds, report readiness
---

# Interspect Analysis

Main analysis command. Queries the evidence store, detects patterns, classifies by counting-rule thresholds, and presents a structured report.

**Automatic collection and reviewer picking are frozen.** This command reports stored evidence, corrections made by hand and rows other tools write. Nothing proposes or applies an exclusion; make one by hand with `/interspect:interspect-override`.

## Locate Library

```bash
# Prefer own copy, fall back to Clavain cache, then monorepo dev path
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
DB=$(_interspect_db_path)
```

## Kernel Evidence (dual-read)

Also query the Intercore kernel's `interspect_events` table for its own count of corrections. A manual correction is normally in both stores, so never add this count to the local one:

```bash
KERNEL_COUNT=unavailable  # the reason goes to stderr
if declare -F _interspect_ic >/dev/null 2>&1 && _interspect_kernel_ready; then
    if KERNEL_EVENTS=$(_interspect_ic interspect query --limit=201 2>/dev/null); then
        KERNEL_COUNT=$(grep -c . <<< "$KERNEL_EVENTS" || true)
        (( KERNEL_COUNT <= 200 )) || KERNEL_COUNT="more than 200"
    else
        echo "interspect: the kernel's corrections cannot be read" >&2
    fi
fi
echo "Kernel corrections: $KERNEL_COUNT"
```

Copying kernel events into the legacy DB is frozen, so `_interspect_get_classified_patterns` reflects only events copied before the freeze. This count comes straight from the kernel. Report `unavailable` as it is, never as 0.

## Pattern Detection & Classification

Use the lib-interspect.sh confidence gate to query and classify all patterns:

```bash
# Get classified patterns: source|event|reason|event_count|session_count|project_count|classification
CLASSIFIED=$(_interspect_get_classified_patterns)
```

Thresholds are loaded from `.clavain/interspect/confidence.json` (defaults: 3 sessions, 2 projects, 5 events).

Classification levels:
- **Ready** (all 3 thresholds met) — "Eligible for proposal in Phase 2."
- **Growing** (1-2 thresholds met) — Show which criteria are not yet met.
- **Emerging** (no thresholds met) — "Watching."

Parse each row and bucket by classification:

```bash
READY_PATTERNS=""
GROWING_PATTERNS=""
EMERGING_PATTERNS=""

while IFS='|' read -r src evt reason ec sc pc cls; do
    [[ -z "$src" ]] && continue
    case "$cls" in
        ready)    READY_PATTERNS+="${src}|${evt}|${reason}|${ec}|${sc}|${pc}\n" ;;
        growing)  GROWING_PATTERNS+="${src}|${evt}|${reason}|${ec}|${sc}|${pc}\n" ;;
        emerging) EMERGING_PATTERNS+="${src}|${evt}|${reason}|${ec}|${sc}|${pc}\n" ;;
    esac
done <<< "$CLASSIFIED"
```

## Report Format

Present the analysis as:

```
## Interspect Analysis Report

Reviewer picking is frozen: these patterns are information only.

### Ready Patterns (evidence threshold met)

| Agent | Event | Reason | Events | Sessions | Projects | Status |
|-------|-------|--------|--------|----------|----------|--------|
{ready patterns}

> These patterns met the evidence threshold. Nothing acts on them automatically.

### Growing Patterns (approaching threshold)

| Agent | Event | Reason | Events | Sessions | Projects | Missing |
|-------|-------|--------|--------|----------|----------|---------|
{growing patterns with missing criteria}

### Emerging Patterns (watching)

| Agent | Event | Events | Sessions |
|-------|-------|--------|----------|
{emerging patterns}

### Evidence Health Summary
- Total evidence events: {total}
- Override events: {overrides} ({override_pct}%)
- Agent dispatch events: {dispatches} (stored history; collection is frozen)
- Kernel events (interspect_events): {kernel_count} (via `ic interspect query`)
- Stored sessions: {total_sessions} (collection is frozen)

### Recommendations
{based on data: suggest running /interspect:interspect-correction if few overrides.
Few recent events is expected while collection is frozen; do not report it as a fault}
```

## Tier 2: Routing Override Eligibility Summary

After showing the analysis report, check for routing-eligible patterns and display a summary:

1. For each ready pattern where the source is a flux-drive agent:
   - Call `_interspect_is_routing_eligible "$agent"` (from lib-interspect.sh)
   - If eligible, count it
2. Display a footer (DO NOT present proposals or AskUserQuestion from this command):

If routing-eligible patterns exist:
> "N pattern(s) met the threshold for an exclusion. Review the evidence with `/interspect:interspect-evidence <agent>`; exclude by hand with `/interspect:interspect-override <agent>`."

Progress display for growing patterns:
- "fd-game-design: 3/5 events, 2/3 sessions (needs 1 more session)"
- "Keep using `/interspect:interspect-correction` when this agent is wrong. Or exclude it by hand with `/interspect:interspect-override`."

## Edge Cases

- **Empty database:** Report "No evidence collected yet. Run `/interspect:interspect-correction <agent> <description>` to record your first correction. Nothing is collected automatically."
- **Only dispatch events:** Report "Evidence consists only of stored agent dispatches. Run `/interspect:interspect-correction` to add correction signals for pattern analysis."
- **No patterns meeting any threshold:** Report all as emerging, with a note about how many more events/sessions are needed.
