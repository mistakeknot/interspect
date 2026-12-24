---
name: interspect-revert
description: Revert a routing override (agent), an agent overlay, or a tool remediation
argument-hint: "<agent-name> | tool:<source> | --source-kind=skill <skill> | <commit-sha>"
---

# Interspect Revert

Remove a routing override and optionally blacklist the pattern. Proposals are frozen, so nothing re-proposes an exclusion today; a blacklist entry only matters if they are ever turned back on.

<revert_target> #$ARGUMENTS </revert_target>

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

## Parse Target

Four target shapes:
- `--source-kind=skill <skill>` or `skill:<skill>` — revert a skill overlay (7aj8.7). Strip into `SKILL`, set `KIND=skill`, skip directly to "Skill Overlay Revert" below.
- `tool:<source>` — disable a tool remediation (sfhq.4). Strip the `tool:` prefix into `TOOL_SOURCE`, set `KIND=tool`, skip directly to "Tool Remediation Revert" below.
- 7+ hex chars — target by commit SHA.
- Otherwise — target by agent name (`AGENT`), set `KIND=agent`.

## Disambiguation Check (F7)

Determine what exists for this agent — routing override, overlays, or both:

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

ROOT=$(_interspect_project_root) || {
    echo "Error: no project root: run inside a git repository or set CLAUDE_PROJECT_DIR" >&2
    exit 1
}
FILEPATH="${FLUX_ROUTING_OVERRIDES_PATH:-.claude/routing-overrides.json}"
_interspect_validate_overrides_path "$FILEPATH" || exit 1
FULLPATH="${ROOT}/${FILEPATH}"

HAS_OVERRIDE=false
HAS_OVERLAYS=false

# Check routing override
if [[ -f "$FULLPATH" ]] && jq -e --arg agent "$AGENT" '.overrides[] | select(.agent == $agent)' "$FULLPATH" >/dev/null 2>&1; then
    HAS_OVERRIDE=true
fi

# Check active overlays (using shared parser — F4)
OVERLAY_FILES=$(_interspect_project_files ".clavain/interspect/overlays/${AGENT}" .md) || exit 1
if [[ -n "$OVERLAY_FILES" ]]; then
    while IFS= read -r overlay_file; do
        [[ -f "$overlay_file" ]] || continue
        if _interspect_overlay_is_active "$overlay_file"; then
            HAS_OVERLAYS=true
            break
        fi
    done <<< "$OVERLAY_FILES"
fi
```

**If NEITHER exists:** Report "No routing override or active overlays found for {agent}." and exit.

**If BOTH exist:** Ask user via AskUserQuestion:
```
Agent {agent} has both a routing override and active overlays. Which do you want to revert?

Options:
- "Routing override" — Remove the agent exclusion
- "Overlays" — Disable prompt tuning overlays
- "Both" — Remove override AND disable all overlays
```

**If only routing override:** Proceed to routing override revert (below).
**If only overlays (or user chose overlays/both):** Proceed to overlay revert section.

## Routing Override Revert

(Only runs if HAS_OVERRIDE=true AND user chose "Routing override" or "Both")

### Idempotency Check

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
ROOT=$(_interspect_project_root) || {
    echo "Error: no project root: run inside a git repository or set CLAUDE_PROJECT_DIR" >&2
    exit 1
}
FILEPATH="${FLUX_ROUTING_OVERRIDES_PATH:-.claude/routing-overrides.json}"
_interspect_validate_overrides_path "$FILEPATH" || exit 1
FULLPATH="${ROOT}/${FILEPATH}"

if [[ ! -f "$FULLPATH" ]] || ! jq -e --arg agent "$AGENT" '.overrides[] | select(.agent == $agent)' "$FULLPATH" >/dev/null 2>&1; then
    echo "Override for ${AGENT} not found. Already removed or never existed."
    # Continue to overlay revert if user chose "Both"
fi
```

## Remove Override

Call the library function which handles validation, flock, git commit, and DB updates atomically:

```bash
_interspect_revert_routing_override "$AGENT"
REVERT_EXIT=$?
```

## Blacklist Decision

After successful revert, ask the user whether to blacklist:

```
Override for {agent} has been removed. Proposals are frozen, so it will not come back by itself. Should it also be blacklisted in case they are turned back on?

Options:
- "Leave it unlisted" (Recommended) — No blacklist entry
- "Blacklist permanently" — Never propose this exclusion, even if proposals return
```

If "Blacklist permanently":
```bash
_interspect_blacklist_pattern "$AGENT" "User reverted via /interspect:interspect-revert"
```

## Report (Routing Override)

```
Reverted routing override for **{agent}**.
{if blacklisted: "Pattern blacklisted.
Run `/interspect:interspect-unblock {agent}` to remove the entry."}
{if not blacklisted: "No blacklist entry was added. Proposals are frozen, so nothing will re-propose it."}
```

## Overlay Revert

(Only runs if HAS_OVERLAYS=true AND user chose "Overlays" or "Both")

### List Active Overlays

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
ROOT=$(_interspect_project_root) || {
    echo "Error: no project root: run inside a git repository or set CLAUDE_PROJECT_DIR" >&2
    exit 1
}
OVERLAY_FILES=$(_interspect_project_files ".clavain/interspect/overlays/${AGENT}" .md) || exit 1
ACTIVE_OVERLAYS=()
if [[ -n "$OVERLAY_FILES" ]]; then
    while IFS= read -r overlay_file; do
        [[ -f "$overlay_file" ]] || continue
        if _interspect_overlay_is_active "$overlay_file"; then
            overlay_id=$(basename "$overlay_file" .md)
            body=$(_interspect_overlay_body "$overlay_file")
            preview=$(echo "$body" | head -c 120)
            ACTIVE_OVERLAYS+=("$overlay_id|$preview")
        fi
    done <<< "$OVERLAY_FILES"
fi
```

### Select Overlays to Disable

If only one active overlay: confirm disable directly.

If multiple active overlays: present via AskUserQuestion (multi-select):
```
Which overlays do you want to disable for {agent}?

Options:
- "{overlay_id_1} — {preview_1}"
- "{overlay_id_2} — {preview_2}"
- "All overlays" — Disable all {count} active overlays
```

### Disable Selected Overlays

For each selected overlay:
```bash
_interspect_disable_overlay "$AGENT" "$overlay_id"
```

### Blacklist Decision (Overlay)

Same flow as routing override blacklist — ask whether to blacklist overlays for this agent in case proposals return.

### Report (Overlay)

```
Disabled {count} overlay(s) for **{agent}**: {overlay_ids joined}.
{if blacklisted: "Pattern blacklisted for this agent."}
{if not blacklisted: "No blacklist entry was added. Proposals are frozen, so nothing will re-propose one."}
Canary monitoring closed for disabled overlays.
```

## Tool Remediation Revert

(Only runs if `KIND=tool` from "Parse Target")

### List Active Tool Remediations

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
ROOT=$(_interspect_project_root) || {
    echo "Error: no project root: run inside a git repository or set CLAUDE_PROJECT_DIR" >&2
    exit 1
}
TR_FILES=$(_interspect_project_files ".clavain/interspect/tool-remediations/${TOOL_SOURCE}" .md) || exit 1

if [[ -z "$TR_FILES" ]]; then
    echo "No tool remediations found for ${TOOL_SOURCE}."
    exit 0
fi

ACTIVE_REMEDIATIONS=()
while IFS= read -r remediation_file; do
    [[ -f "$remediation_file" ]] || continue
    if _interspect_overlay_is_active "$remediation_file"; then
        overlay_id=$(basename "$remediation_file" .md)
        body=$(_interspect_overlay_body "$remediation_file")
        preview=$(echo "$body" | head -c 120)
        ACTIVE_REMEDIATIONS+=("$overlay_id|$preview")
    fi
done <<< "$TR_FILES"

if [[ ${#ACTIVE_REMEDIATIONS[@]} -eq 0 ]]; then
    echo "No active tool remediations for ${TOOL_SOURCE}."
    exit 0
fi
```

### Select Remediations to Disable

If only one active: confirm disable directly.

If multiple: present via AskUserQuestion (multi-select):
```
Which tool remediations do you want to disable for tool:{TOOL_SOURCE}?

Options:
- "{overlay_id_1} — {preview_1}"
- "{overlay_id_2} — {preview_2}"
- "All remediations" — Disable all {count} active
```

### Disable Selected

For each selected overlay_id:
```bash
_interspect_disable_tool_remediation "$TOOL_SOURCE" "$overlay_id"
```

This sets `active: false` in the file frontmatter, marks the canary as `disabled` with `verdict_reason='user_disabled'`, and git commits.

### Report

```
Disabled {count} tool remediation(s) for **tool:{TOOL_SOURCE}**: {overlay_ids joined}.
Canary monitoring closed.
The CLAUDE.md rules added at apply time were NOT auto-removed — review your CLAUDE.md
under "## Tool Usage" and remove obsolete entries manually if desired.
```

Note: tool remediations don't have a routing-override-style blacklist concept — the
patterns can still show up in reports, but nothing proposes or applies a remediation now.

## Skill Overlay Revert

(Only runs if `KIND=skill` from "Parse Target")

```bash
_interspect_validate_skill_name "$SKILL" || { echo "Invalid skill name: ${SKILL}"; exit 1; }
OVERLAY="${HOME}/.claude/skill-overlays/${SKILL}.md"
HAS_OVERLAY=false; [[ -f "$OVERLAY" ]] && HAS_OVERLAY=true
HAS_ENTRY=$(_interspect_read_routing_overrides | jq -r --arg k "skill:${SKILL}" 'any(.overrides[]; .agent==$k and .state!="reverted")')

if [[ "$HAS_OVERLAY" != true && "$HAS_ENTRY" != true ]]; then
    echo "No active skill overlay or proposal found for ${SKILL}."
else
    _interspect_disable_skill_overlay "$SKILL"
fi
```

`_interspect_disable_skill_overlay` removes `~/.claude/skill-overlays/<skill>.md`,
marks the `modifications` row `reverted`, and flips the `routing-overrides.json`
`skill_tune` entry to `state='reverted'`. Nothing calls it automatically.

### Report (Skill)

```
Reverted skill overlay for **{skill}**.
The overlay file was removed; the skill loader falls back to the source SKILL.md.
Skill calibration is frozen, so no new signals will arrive. Re-tuning would use only stored ones.
```
