---
name: interspect-reset
description: Nuclear reset — revert all active modifications, clear evidence, archive data
argument-hint: "[scope: all|evidence|canary|modifications]"
disable-model-invocation: true
---

# Interspect Reset

Nuclear option: clear interspect data and revert all active modifications. For when something goes fundamentally wrong.

<reset_scope> #$ARGUMENTS </reset_scope>

## Locate Library

```bash
INTERSPECT_LIB="${CLAUDE_PLUGIN_ROOT}/hooks/lib-interspect.sh"
if [[ ! -f "$INTERSPECT_LIB" ]]; then
    INTERSPECT_LIB=$(find ~/.claude/plugins/cache -path '*/interspect/*/hooks/lib-interspect.sh' 2>/dev/null | head -1)
fi
if [[ -z "$INTERSPECT_LIB" || ! -f "$INTERSPECT_LIB" ]]; then
    echo "Error: Could not locate hooks/lib-interspect.sh" >&2
    exit 1
fi
source "$INTERSPECT_LIB"
_interspect_ensure_db
DB=$(_interspect_db_path)
```

## Parse Scope

Default scope is `all` if no argument provided. Valid scopes: `all`, `evidence`, `canary`, `modifications`.

## Pre-Reset Summary

Before doing anything, show what will be affected. Report a count of `unavailable` as it is, never as 0:

```bash
EVIDENCE_COUNT=$(sqlite3 "$DB" "SELECT COUNT(*) FROM evidence;" 2>/dev/null || echo "unavailable")
CANARY_COUNT=$(sqlite3 "$DB" "SELECT COUNT(*) FROM canary;" 2>/dev/null || echo "unavailable")
MOD_COUNT=$(sqlite3 "$DB" "SELECT COUNT(*) FROM modifications WHERE status = 'applied';" 2>/dev/null || echo "unavailable")
SESSION_COUNT=$(sqlite3 "$DB" "SELECT COUNT(*) FROM sessions;" 2>/dev/null || echo "unavailable")
```

Present:

```
## Interspect Reset — Scope: {scope}

Data that will be cleared:
{if scope == "all" or scope == "evidence":  "- Evidence: {evidence_count} events"}
{if scope == "all" or scope == "canary":    "- Canaries: {canary_count} records"}
{if scope == "all" or scope == "modifications": "- Modifications: {mod_count} active"}

Preserved (not affected):
- Sessions: {session_count} records
- routing-overrides.json (revert separately with /interspect:interspect-revert)
- Overlay files in .clavain/interspect/overlays/
```

## Confirmation

Use **AskUserQuestion** to confirm:

```
This will permanently delete the data listed above. This cannot be undone.

Options:
- "Proceed with reset" — Clear the data
- "Cancel" — Abort without changes
```

## Execute Reset

If confirmed:

```bash
_interspect_reset "$SCOPE"
```

## Revert Active Routing Overrides (if scope is "all")

If scope is `all`, also offer to revert routing overrides:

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

if ROOT=$(_interspect_project_root 2>/dev/null); then
    FILEPATH="${FLUX_ROUTING_OVERRIDES_PATH:-.claude/routing-overrides.json}"
    _interspect_validate_overrides_path "$FILEPATH" || exit 1
    FULLPATH="${ROOT}/${FILEPATH}"

    if [[ -f "$FULLPATH" ]]; then
        OVERRIDE_COUNT=$(jq '.overrides | length' "$FULLPATH" 2>/dev/null || echo "0")
        if [[ "$OVERRIDE_COUNT" -gt 0 ]]; then
            # AskUserQuestion: "Also revert {override_count} routing override(s)?"
            # Options: "Yes, revert all overrides", "No, keep overrides"
            # If yes: write empty overrides array
            :
        fi
    fi
fi
```

## Report

```
## Reset Complete

Cleared: {scope description}
{if overrides reverted: "Reverted: {override_count} routing override(s)"}

Automatic collection is frozen, so nothing refills the cleared data. New corrections are still recorded.
Run `/interspect:interspect-status` to verify clean state.
```
