#!/usr/bin/env bash
# SessionStart hook: show active exclusions and stored canary alerts.
#
# Automatic collection is frozen: this hook records no session, takes in no kernel
# events and sweeps no verdicts. It still creates the project's database, because
# other tools (Clavain's gauge gate, for one) record only into one that exists.
#
# Input: Hook JSON on stdin (session_id; without one, nothing is touched)
# Output: additionalContext JSON when there is something to show, else nothing
# Exit: 0 always (fail-open)

set -uo pipefail
trap 'exit 0' ERR

# Read the input first, so the sender never hits a closed pipe.
INPUT=$(cat)

# Guard: fail-open if dependencies unavailable
command -v jq &>/dev/null || exit 0
command -v sqlite3 &>/dev/null || exit 0

# Only a real session may create or migrate the database.
SESSION_ID=$(jq -r '.session_id // empty' <<<"$INPUT" 2>/dev/null) || exit 0
[[ -n "$SESSION_ID" ]] || exit 0

# Source shared library
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
source "${SCRIPT_DIR}/lib-interspect.sh"

# Create the database if this project has none yet
_interspect_ensure_db || exit 0

# Build session-start summary: active overrides + stored canary alerts
SUMMARY_PARTS=()

# Active routing overrides
OVERRIDES_REL="${FLUX_ROUTING_OVERRIDES_PATH:-.claude/routing-overrides.json}"
if ROOT=$(_interspect_project_root) && _interspect_validate_overrides_path "$OVERRIDES_REL" 2>/dev/null; then
    OVERRIDES_FILE="${ROOT}/${OVERRIDES_REL}"
    if [[ -f "$OVERRIDES_FILE" ]]; then
        OVERRIDE_COUNT=$(jq '[.overrides[] | select(.action == "exclude")] | length' "$OVERRIDES_FILE" 2>/dev/null || echo "0")
        if (( OVERRIDE_COUNT > 0 )); then
            EXCLUDED_AGENTS=$(jq -r '[.overrides[] | select(.action == "exclude") | .agent] | join(", ")' "$OVERRIDES_FILE" 2>/dev/null || echo "")
            SUMMARY_PARTS+=("Interspect: ${OVERRIDE_COUNT} active exclusion(s): ${EXCLUDED_AGENTS}")
        fi
    fi
fi

# Canary alerts (highest priority — shown last so it's the final thing read)
ALERT_COUNT=$(sqlite3 "$_INTERSPECT_DB" "SELECT COUNT(*) FROM canary WHERE status = 'alert';" 2>/dev/null || echo "0")
if (( ALERT_COUNT > 0 )); then
    ALERT_AGENTS=$(sqlite3 -separator ', ' "$_INTERSPECT_DB" "SELECT group_id FROM canary WHERE status = 'alert';" 2>/dev/null || echo "")
    SUMMARY_PARTS+=("WARNING: Canary alert for ${ALERT_AGENTS} — review quality may have degraded. Run /interspect:interspect-status or /interspect:interspect-revert <agent>.")
fi

# Emit summary as additionalContext if there's anything to report
if (( ${#SUMMARY_PARTS[@]} > 0 )); then
    # Join parts with newlines (safe via jq)
    SUMMARY=$(printf '%s\n' "${SUMMARY_PARTS[@]}")
    jq -n --arg ctx "$SUMMARY" '{hookSpecificOutput:{hookEventName:"SessionStart",additionalContext:$ctx}}'
fi

exit 0
