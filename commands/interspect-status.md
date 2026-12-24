---
name: interspect-status
description: Interspect overview — stored evidence and session counts, stored canaries, and modifications
argument-hint: "[optional: agent or component name for detailed view]"
---

# Interspect Status

Show what Interspect has stored and which modifications are in force.

**Automatic collection is frozen.** No hook records sessions or agent dispatches, or copies kernel events. Only corrections made by hand and rows other tools write are new.

<status_target> #$ARGUMENTS </status_target>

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
# Initialization (including the gate migration) must succeed before any
# decision read: a failed migration leaves prior exposed
# evidence and aggregates in place.
if ! _interspect_ensure_db; then
    echo "Error: Interspect initialization failed (gate migration or database error); stopping before any evidence is read." >&2
    exit 1
fi
DB=$(_interspect_db_path)
```

**If this block exits non-zero, stop here.** Do not run any later block or evaluate canaries; report the error above to the user.

## Overview (no arguments)

Query and present:

```bash
if ! declare -F _interspect_project_root >/dev/null 2>&1; then
    INTERSPECT_LIB="${CLAUDE_PLUGIN_ROOT:-}/hooks/lib-interspect.sh"
    [[ -f "$INTERSPECT_LIB" ]] || INTERSPECT_LIB=$(find ~/.claude/plugins/cache -path '*/interspect/*/hooks/lib-interspect.sh' -o -path '*/clavain/*/hooks/lib-interspect.sh' 2>/dev/null | head -1)
    if [[ -z "$INTERSPECT_LIB" || ! -f "$INTERSPECT_LIB" ]]; then
        echo "Error: Could not locate hooks/lib-interspect.sh" >&2
        exit 1
    fi
    source "$INTERSPECT_LIB"
fi
DB="${DB:-$(_interspect_db_path 2>/dev/null || true)}"

# Stored session stats. Nothing records sessions now.
TOTAL_SESSIONS=$(sqlite3 "$DB" "SELECT COUNT(*) FROM sessions;")
DARK_SESSIONS=$(sqlite3 "$DB" "SELECT COUNT(*) FROM sessions WHERE end_ts IS NULL AND start_ts < datetime('now', '-24 hours');")
RECENT_SESSIONS=$(sqlite3 "$DB" "SELECT COUNT(*) FROM sessions WHERE start_ts > datetime('now', '-7 days');")

# Evidence stats
TOTAL_EVIDENCE=$(sqlite3 "$DB" "SELECT COUNT(*) FROM evidence;")
OVERRIDE_COUNT=$(sqlite3 "$DB" "SELECT COUNT(*) FROM evidence WHERE event = 'override';")
DISPATCH_COUNT=$(sqlite3 "$DB" "SELECT COUNT(*) FROM evidence WHERE event = 'agent_dispatch';")

# Signed-receipt count (moat play). Receipts live in the intercore DB (not the
# interspect DB). This prints a number, or "unavailable" and the reason: show it as
# printed, never as 0. The feature is opt-in (INTERSPECT_SIGNED_RECEIPTS=1). Verify
# integrity with `ic receipt verify --since=30d`.
SIGNED_RECEIPTS=$(_interspect_receipt_count)


# Top agents by evidence count
TOP_AGENTS=$(sqlite3 -separator ' | ' "$DB" "SELECT source, COUNT(*) as cnt, COUNT(DISTINCT session_id) as sessions FROM evidence GROUP BY source ORDER BY cnt DESC LIMIT 10;")

# Active canaries
ACTIVE_CANARIES=$(sqlite3 "$DB" "SELECT COUNT(*) FROM canary WHERE status = 'active';")
ALERT_CANARIES=$(sqlite3 "$DB" "SELECT COUNT(*) FROM canary WHERE status = 'alert';")
# Canaries retired by a gate migration (backing evidence re-quarantined): not monitoring
REVIEW_CANARIES=$(sqlite3 "$DB" "SELECT COUNT(*) FROM canary WHERE status = 'needs_review';")

# Stored canary results. Canaries are frozen: nothing samples or judges them now.
CANARY_SUMMARY=$(_interspect_get_canary_summary 2>/dev/null || echo "[]")
CANARY_COUNT=$(sqlite3 "$DB" "SELECT COUNT(*) FROM canary;" 2>/dev/null || echo "unavailable")

# Active modifications
ACTIVE_MODS=$(sqlite3 "$DB" "SELECT COUNT(*) FROM modifications WHERE status = 'applied';")
```

Present as:

```
## Interspect Status

### Sessions (stored history; collection is frozen)
- Total: {total_sessions}
- Last 7 days: {recent_sessions} (0 is expected)
- No recorded end: {dark_sessions}

### Evidence
- Total events: {total_evidence}
- Overrides (corrections): {override_count}
- Agent dispatches: {dispatch_count} (stored history)
- Signed receipts: {signed_receipts} (verify: `ic receipt verify --since=30d`)

### Top Agents by Evidence
| Agent | Events | Sessions |
|-------|--------|----------|
{top_agents rows}

### Canaries: {canary_count} total ({active_canaries} active, {alert_canaries} alerting, {review_canaries} need review)

{for each canary in CANARY_SUMMARY (parse with jq):
  **{agent}** [{status}]
  - Applied: {applied_at}
  - Window: {uses_so_far}/{window_uses} uses
  - Expires: {window_expires_at}
  - Baseline: OR={baseline_override_rate}, FP={baseline_fp_rate}, FD={baseline_finding_density}
    {if status == "needs_review": "(invalidated by gate migration — NOT collecting; baseline and samples were cleared)"}
    {else if baseline values are null: "(insufficient historical data)"}
  - Current:  OR={avg_override_rate}, FP={avg_fp_rate}, FD={avg_finding_density}
    {if sample_count == 0: "(no samples yet)"}
  - Samples: {sample_count}
  - Verdict: {verdict_reason}
  - {if status == "active" and uses_so_far > 0:
      Progress: [generate progress bar using uses_so_far/window_uses]}
  - Next action: {
      status == "active": "Stored only. Canaries are frozen, so this one will not reach a verdict."
      status == "passed": "Override confirmed safe. No action needed."
      status == "alert": "Review quality may have degraded. Consider /interspect:interspect-revert {agent}."
      status == "expired_unused": "Window expired without usage. Override remains."
      status == "reverted": "Override was reverted. Canary closed."
      status == "needs_review": "Backing evidence was re-quarantined by a gate migration; the old aggregate is retained in interspect_gate_override_review. Reconcile the override, then revert it (closes this canary) or re-apply it by hand (no new canary is created)."
    }
}

{if review_canaries > 0:
  "**Review required:** {review_canaries} canary(ies) were invalidated by a gate migration and are not monitoring their overrides."}

{if alert_canaries > 0:
  "**Action required:** {alert_canaries} canary alert(s) detected. Review overrides above and consider reverting."}

{if canary_count == 0:
  "No canaries. Canary monitoring is frozen, so none are created."}

### Modifications: {active_mods} applied
```

## Effectiveness

```bash
EFFECTIVENESS=$(_interspect_effectiveness_summary 2>/dev/null || echo "")
```

Present if non-empty and not "insufficient data":
```
### {EFFECTIVENESS}
```

If it contains "insufficient data", show dimmed: `(Effectiveness: collecting data — need 60+ days of evidence)`

## Routing Overrides

Read routing overrides using the shared-lock reader (prevents torn reads during concurrent apply):

```bash
OVERRIDES_JSON=$(_interspect_read_routing_overrides_locked)
EXCLUSION_COUNT=$(echo "$OVERRIDES_JSON" | jq '[.overrides[] | select(.action == "exclude")] | length')
PROPOSAL_COUNT=$(echo "$OVERRIDES_JSON" | jq '[.overrides[] | select(.action == "propose")] | length')
OVERRIDES=$(echo "$OVERRIDES_JSON" | jq -r '.overrides[] | [.agent, .action, .reason, .created, .created_by] | @tsv')
```

Present routing overrides with actionable context:

```
### Routing Overrides: {exclusion_count} active exclusion(s), {proposal_count} waiting proposal(s)

| Agent | Action | Reason | Created | Source | Canary | Next Action |
|-------|--------|--------|---------|--------|--------|-------------|
{for each override:
  - query canary table for status
  - if created_by=interspect, check modifications table for consistency
  - if agent not in roster, flag as "orphaned"
  - show next-action hint}

{if exclusion_count >= 3: "Warning: High exclusion rate (N agents). Review the agent roster, or remove one with `/interspect:interspect-revert <agent>`."}

> You can also hand-edit `.claude/routing-overrides.json` — set `"created_by": "human"` for custom overrides.
```

## Active Overlays

Check for overlay files using shared parsers (F4, F10):

```bash
if ! declare -F _interspect_project_root >/dev/null 2>&1; then
    INTERSPECT_LIB="${CLAUDE_PLUGIN_ROOT:-}/hooks/lib-interspect.sh"
    [[ -f "$INTERSPECT_LIB" ]] || INTERSPECT_LIB=$(find ~/.claude/plugins/cache -path '*/interspect/*/hooks/lib-interspect.sh' -o -path '*/clavain/*/hooks/lib-interspect.sh' 2>/dev/null | head -1)
    if [[ -z "$INTERSPECT_LIB" || ! -f "$INTERSPECT_LIB" ]]; then
        echo "Error: Could not locate hooks/lib-interspect.sh" >&2
        exit 1
    fi
    source "$INTERSPECT_LIB"
fi
DB="${DB:-$(_interspect_db_path 2>/dev/null || true)}"

OVERLAY_DIR=""
if _interspect_project_root >/dev/null 2>&1; then
    OVERLAY_DIR=$(_interspect_project_path ".clavain/interspect/overlays") || OVERLAY_DIR=""
fi
TOTAL_ACTIVE=0
AGENT_COUNT=0

if [[ -n "$OVERLAY_DIR" && -d "$OVERLAY_DIR" ]]; then
    for agent_dir in "$OVERLAY_DIR"/*/; do
        [[ -d "$agent_dir" ]] || continue
        agent=$(basename "$agent_dir")
        active_count=0
        total_count=0
        token_est=0
        overlays=$(_interspect_project_files ".clavain/interspect/overlays/${agent}" .md) || continue
        while IFS= read -r overlay; do
            [[ -f "$overlay" ]] || continue
            total_count=$((total_count + 1))
            if _interspect_overlay_is_active "$overlay"; then
                active_count=$((active_count + 1))
                body=$(_interspect_overlay_body "$overlay")
                tokens=$(_interspect_count_overlay_tokens "$body")
                token_est=$((token_est + tokens))
            fi
        done <<< "$overlays"
        if [[ $total_count -gt 0 ]]; then
            AGENT_COUNT=$((AGENT_COUNT + 1))
            TOTAL_ACTIVE=$((TOTAL_ACTIVE + active_count))
            # Query canary status for this agent's overlays
            escaped_agent=$(_interspect_sql_escape "$agent")
            canary_status="none"
            if [[ -n "$DB" && -f "$DB" ]]; then
                canary_status=$(sqlite3 "$DB" "SELECT status FROM canary WHERE group_id LIKE '${escaped_agent}/%' AND status IN ('active','needs_review') ORDER BY status = 'needs_review' DESC LIMIT 1;" 2>/dev/null || echo "none")
            fi
            # Store row: agent, active_count, total_count, token_est, canary_status
        fi
    done
fi
```

Present:

```
### Overlays: {TOTAL_ACTIVE} active across {AGENT_COUNT} agents

| Agent | Active | Total | Est. Tokens | Canary | Next Action |
|-------|--------|-------|-------------|--------|-------------|
{for each agent with overlays:
  - Canary column: "monitoring", "passed", "alert", "needs_review", or "none"
  - Next Action:
    canary == "active": "Stored only, not monitored ({uses}/{window} uses)"
    canary == "alert": "Review — run /interspect:interspect-revert {agent}"
    canary == "passed": "Stable"
    canary == "needs_review": "Canary invalidated by gate migration — review, then revert or re-apply"
    canary == "none": "No canary (manual overlay?)"
  - Token budget warning if token_est > 400: " ⚠ near budget (500)"
}

{if TOTAL_ACTIVE == 0 and OVERLAY_DIR exists:
  "No active overlays."}
{if not -d OVERLAY_DIR:
  "Overlays directory not initialized. Run any interspect command to create it."}
```

## Skills (`--source-kind=skill`)

When `--source-kind=skill` is passed (or always, as a compact extra section),
show the skill-calibration state alongside agents:

```bash
if ! declare -F _interspect_project_root >/dev/null 2>&1; then
    INTERSPECT_LIB="${CLAUDE_PLUGIN_ROOT:-}/hooks/lib-interspect.sh"
    [[ -f "$INTERSPECT_LIB" ]] || INTERSPECT_LIB=$(find ~/.claude/plugins/cache -path '*/interspect/*/hooks/lib-interspect.sh' -o -path '*/clavain/*/hooks/lib-interspect.sh' 2>/dev/null | head -1)
    if [[ -z "$INTERSPECT_LIB" || ! -f "$INTERSPECT_LIB" ]]; then
        echo "Error: Could not locate hooks/lib-interspect.sh" >&2
        exit 1
    fi
    source "$INTERSPECT_LIB"
fi
DB="${DB:-$(_interspect_db_path 2>/dev/null || true)}"

# Skill tune entries (active / proposed / reverted)
SKILL_ENTRIES=$(_interspect_read_routing_overrides | jq -r '.overrides[] | select(.kind=="skill_tune") | [.skill, .action, .state, (.modification_id // "—")] | @tsv')

# Per-skill canary progress (active overlays only)
SKILL_CANARIES=""
if [[ -n "$DB" && -f "$DB" ]]; then
    SKILL_CANARIES=$(sqlite3 -separator ' | ' "$DB" "
      SELECT s.skill_name, COUNT(DISTINCT s.invocation_id) AS samples,
             ROUND(AVG(s.per_signal_delta), 3) AS mean_delta
      FROM skill_canary_samples s
      JOIN modifications m ON m.id = s.modification_id AND m.status = 'applied'
      WHERE $(_interspect_skill_canary_eligible_sql s)
      GROUP BY s.skill_name;")
fi

# Scored skills (if a calibration has been written)
CALIB_FILE=""
SKILL_SCORES=""
if CALIB_DB=$(_interspect_db_path 2>/dev/null); then
    CALIB_FILE="$(dirname "$CALIB_DB")/routing-calibration.json"
    if [[ -f "$CALIB_FILE" ]]; then
        SKILL_SCORES=$(jq -r '.skills[]? | [.skill, .score, .invocations_30d, .classified_from] | @tsv' "$CALIB_FILE" 2>/dev/null || true)
    fi
fi
```

Present:
```
### Skills

| Skill | Action | State | Mod | Canary samples | Mean Δ |
|-------|--------|-------|-----|----------------|--------|
{skill_tune rows joined with canary progress}

| Skill | Score | Invocations 30d | Classified |
|-------|------:|----------------:|------------|
{scored skills, worst score first}

{if no skill_tune entries and no scores:
  "No stored skill results. Skill calibration is frozen, so none will be added."}
```

Say that these are historical results: skill calibration is frozen, and nothing
monitors overlays or reverts them. If a skill with an active overlay has a strongly
negative mean Δ, suggest `/interspect:interspect-revert --source-kind=skill <skill>`.

## Navigation

```
Run `/interspect` for pattern analysis.
Run `/interspect:interspect-evidence <agent>` for detailed agent evidence.
Run `/interspect:interspect-health` for signal diagnostics.
Run `/interspect:interspect-override <agent>` to exclude an agent by hand.
Run `/interspect:interspect-revert <agent>` to remove an override or disable overlays.
Run `/interspect:interspect-status --source-kind=skill` for the skill-calibration view.
```

## Detailed View (agent name provided)

If an agent/component name is given, show detailed view:

```bash
AGENT="$1"
E_AGENT="${AGENT//\'/\'\'}"

# Event breakdown
EVENTS=$(sqlite3 -separator ' | ' "$DB" "SELECT event, override_reason, COUNT(*) FROM evidence WHERE source = '${E_AGENT}' GROUP BY event, override_reason;")

# Timeline (last 4 weeks, weekly buckets)
TIMELINE=$(sqlite3 -separator ' | ' "$DB" "SELECT strftime('%Y-W%W', ts) as week, COUNT(*) FROM evidence WHERE source = '${E_AGENT}' AND ts > datetime('now', '-28 days') GROUP BY week ORDER BY week;")

# Recent events
RECENT=$(sqlite3 -separator ' | ' "$DB" "SELECT ts, event, override_reason, substr(context, 1, 100) FROM evidence WHERE source = '${E_AGENT}' ORDER BY ts DESC LIMIT 5;")
```

Present as:

```
## Interspect: {agent} Detail

### Event Breakdown
| Event | Reason | Count |
|-------|--------|-------|
{events rows}

### Weekly Timeline (last 4 weeks)
{week} | {count} {'█' * count}

### Recent Events
{recent events with timestamps}
```
