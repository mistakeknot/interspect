---
name: interspect-propose
description: Detect routing-eligible patterns and propose agent exclusions
argument-hint: "[optional: specific agent to check]"
---

# Interspect Propose

Tier 2 analysis: detect patterns eligible for routing overrides and present proposals.

<propose_target> #$ARGUMENTS </propose_target>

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
# decision read or canary evaluation: a failed migration leaves prior exposed
# evidence and aggregates in place.
if ! _interspect_ensure_db; then
    echo "Error: Interspect initialization failed (gate migration or database error); stopping before any evidence is read." >&2
    exit 1
fi
DB=$(_interspect_db_path)
```

**If this block exits non-zero, stop here.** Do not run any later block or evaluate canaries; report the error above to the user.

## Detect Routing-Eligible Patterns

Get classified patterns and filter for routing eligibility:

```bash
CLASSIFIED=$(_interspect_get_classified_patterns)
```

For each pattern classified as "ready":
1. Check `_interspect_is_routing_eligible "$agent"` — skip if not eligible (blacklisted, below threshold)
2. Check `_interspect_override_exists "$agent"` — skip if override already exists
3. Collect eligible patterns into a list

## Cross-Cutting Agent Check

Cross-cutting agents: `fd-architecture`, `fd-quality`, `fd-safety`, `fd-correctness`.

If a routing-eligible pattern involves a cross-cutting agent, it still appears in proposals but with an explicit warning:
> "Warning: {agent} provides structural/security coverage across all projects. Excluding it may hide systemic issues."

The proposal for cross-cutting agents requires the user to select "Yes, exclude despite warning" (not just "Accept").

## Present Proposals (Batch Mode)

Show the pattern analysis table first (same as `/interspect` output), then present all eligible proposals together for batch decision-making.

If no eligible patterns exist and no evidence exists at all:
> "No patterns detected yet. Record corrections via `/interspect:interspect-correction` when agents produce irrelevant findings. Interspect learns from your overrides."

If patterns exist but none are routing-eligible:
> "Patterns detected but not routing-eligible. Routing overrides require >=80% of corrections to be 'agent_wrong'. Keep recording corrections via `/interspect:interspect-correction`."

If eligible patterns exist, show a summary table first:

```
Interspect found N routing-eligible patterns:

| Agent | Events | Sessions | agent_wrong% | Warning |
|-------|--------|----------|-------------|---------|
| fd-game-design | 8 | 4 | 100% | |
| fd-performance | 6 | 3 | 83% | |
| fd-correctness | 5 | 3 | 100% | cross-cutting |
```

Then present a single multi-select AskUserQuestion:

```
Which agents do you want to exclude from this project? (Select all that apply)

Options:
- "fd-game-design — 100% irrelevant (8 events)"
- "fd-performance — 83% irrelevant (6 events)"
- "fd-correctness — cross-cutting, 100% irrelevant (5 events)"
- "Show evidence details" — View recent corrections before deciding
```

If "Show evidence details" is selected, query evidence for each eligible agent:

```bash
local escaped
escaped=$(_interspect_sql_escape "$agent")
sqlite3 -separator '|' "$DB" "SELECT ts, override_reason, substr(context, 1, 200) FROM evidence WHERE source = '${escaped}' AND event = 'override' AND $(_interspect_eligible_sql) ORDER BY ts DESC LIMIT 5;"
```

Format as human-readable summaries:
```
Recent corrections for fd-game-design:
- Feb 10, 2:23pm: Recommended async patterns for sync-only project
- Feb 9, 11:45am: Suggested multiplayer architecture for single-player game
```

Then re-present the multi-select choice.

For all selected agents, apply overrides in batch (call `_interspect_apply_routing_override` for each).

## Progress Display

For patterns that are "growing" (not yet ready), show progress:

```
### Approaching Threshold
- {agent}: {events}/{min_events} events, {sessions}/{min_sessions} sessions ({needs} more {criteria})
```

## On Accept

If user accepts, proceed to apply the override:
1. Call `_interspect_approve_override "$agent"` for each selected agent (promotes the existing propose entry to exclude with canary monitoring)
2. Report result to user

## On Decline

Skip this pattern. It will re-propose next session if still eligible. Do not blacklist.

## Prompt Tuning Proposals (Type 1)

After routing override proposals, check for overlay-eligible patterns. These have a **different threshold band** from routing overrides:

**Overlay eligibility criteria:**
- Pattern classified as "ready" (same min_sessions, min_diversity, min_events thresholds)
- `agent_wrong_pct` is 40-79% (between "sometimes wrong" and "almost always wrong")
  - Below 40%: too noisy, not enough signal for a tuning instruction
  - 80%+: should be a routing override instead (agent is almost always wrong)
- Pattern has specific, actionable context (from evidence `context` field) that could sharpen the agent

```bash
# Filter classified patterns for overlay eligibility (40-79% wrong)
for each pattern in CLASSIFIED where status == "ready":
    agent_wrong_pct = pattern.agent_wrong_pct
    if agent_wrong_pct >= 40 && agent_wrong_pct < 80:
        # Check no active overlay already exists for this agent
        existing=$(_interspect_read_overlays "$agent")
        if [[ -n "$existing" ]]; then
            # Agent already has overlays — show in table but note "has overlay"
        fi
        # Eligible for overlay proposal
```

If no overlay-eligible patterns exist, skip this section silently.

If eligible patterns exist, present after the routing override section:

```
### Prompt Tuning Proposals (Type 1)

These agents produce SOME useful findings but have recurring blind spots. Overlays can sharpen their focus without removing the agent.

| Agent | Events | Wrong% | Proposed Adjustment |
|-------|--------|--------|---------------------|
```

### Auto-Draft Overlay Content

For each overlay-eligible pattern, draft the tuning instruction:

1. Query recent evidence context:
```bash
local escaped
escaped=$(_interspect_sql_escape "$agent")
CONTEXTS=$(sqlite3 "$DB" "SELECT context FROM evidence WHERE source = '${escaped}' AND event = 'override' AND $(_interspect_eligible_sql) AND override_reason = 'agent_wrong' ORDER BY ts DESC LIMIT 10;")
EVIDENCE_IDS=$(sqlite3 "$DB" "SELECT id FROM evidence WHERE source = '${escaped}' AND event = 'override' AND $(_interspect_eligible_sql) AND override_reason = 'agent_wrong' ORDER BY ts DESC LIMIT 10;")
```

2. Summarize the pattern: analyze what the agent gets wrong and in what contexts
3. Draft a 2-3 sentence instruction for the overlay
4. **Sanitize the draft BEFORE presenting to user** (F8): Run `_interspect_sanitize` on the LLM-generated text so the user approves exactly what will be written
5. Present sanitized draft to user for approval/editing via AskUserQuestion

### On Accept (Overlay)

1. Generate overlay ID: `overlay-$(head -c 4 /dev/urandom | xxd -p)`
2. Collect evidence IDs as JSON array: `echo "$EVIDENCE_IDS" | jq -R -s 'split("\n") | map(select(length > 0))'`
3. Call `_interspect_write_overlay "$agent" "$overlay_id" "$content" "$evidence_ids_json" "interspect"`
4. Report success with canary info:
```
Overlay **{overlay_id}** created for {agent}.
- Content: "{first 80 chars of content}..."
- Token estimate: {tokens}
- Canary monitoring: active (20-use window, 14-day expiry)

The agent will receive this tuning instruction in future reviews.
```

## Skill Tuning Proposals (`--source-kind=skill`)

When `--source-kind=skill` is passed, list skill-tuning candidates instead of agent exclusions.

```bash
# Skills already proposed (pending approval)
_interspect_read_routing_overrides | jq -r '.overrides[] | select(.kind=="skill_tune" and .state=="proposed") | "PENDING  \(.skill)  \(.action)"'
```

For each skill with ≥10 invocations whose worst signal shows a deficit (see the
`skills` block in `routing-calibration.json`; skill calibration is frozen, so say
these scores are historical):
1. Resolve the action: `ACTION=$(_interspect_select_skill_action "$skill")`
2. Generate the body: `CONTENT=$(_interspect_generate_skill_overlay "$skill" "$ACTION")`
3. Propose it: `_interspect_propose_skill_tune "$skill" "$ACTION" "$CONTENT" "$EVIDENCE_IDS"`

Safe-list actions (`tighten_description`, `when_to_use_add`) auto-apply under
`/interspect:interspect-enable-autonomy` via `/interspect:interspect-tune --source-kind=skill`; body
rewrites and availability changes remain propose-only.
