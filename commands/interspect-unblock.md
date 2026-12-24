---
name: interspect-unblock
description: Remove a pattern from the routing override blacklist
argument-hint: "<agent-name>"
disable-model-invocation: true
---

# Interspect Unblock

Remove a pattern from the blacklist. Proposals are frozen, so this changes nothing else today.

<unblock_target> #$ARGUMENTS </unblock_target>

## Execute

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

if ! _interspect_validate_agent_name "$AGENT"; then
    exit 1
fi
_interspect_unblacklist_pattern "$AGENT"
```

Report: "Unblocked {agent}. Proposals are frozen, so nothing will propose it automatically." or "No blacklist entry found for {agent}."
