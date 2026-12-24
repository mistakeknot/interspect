#!/usr/bin/env bash
# The intake steps the session hook ran before collection was frozen: record the
# session, link its run, take in kernel events, classify the session and sweep
# verdicts. No hook runs them now. The library functions are kept so the freeze can
# be undone, and tests call them through this script to keep them covered.
#
# Input: Hook JSON on stdin (session_id)
# Exit: 0 always (fail-open)

set -uo pipefail
trap 'exit 0' ERR

INPUT=$(cat)
SESSION_ID=$(echo "$INPUT" | jq -r '.session_id // empty') || exit 0
[[ -z "$SESSION_ID" ]] && exit 0

source "$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)/hooks/lib-interspect.sh"
_interspect_ensure_db || exit 0

# Record session start
PROJECT=$(_interspect_project_name 2>/dev/null) || PROJECT=""
TS=$(date -u '+%Y-%m-%dT%H:%M:%SZ')

# SQL-escape
E_SID="${SESSION_ID//\'/\'\'}"
E_PROJECT="${PROJECT//\'/\'\'}"

# Another session may be writing: wait and retry. Hook output reaches the model,
# so discard stdout.
_interspect_sqlite_write "$_INTERSPECT_DB" \
    "INSERT OR IGNORE INTO sessions (session_id, start_ts, project) VALUES ('${E_SID}', '${TS}', '${E_PROJECT}');" \
    >/dev/null || true

# Resolve active ic run for this project (fail-open)
RUN_ID=""
if _interspect_kernel_ready 2>/dev/null; then
    RUN_ID=$(_interspect_run_id)
fi

# Store run_id if available (UPDATE is harmless if empty)
if [[ -n "$RUN_ID" ]]; then
    E_RUN_ID="${RUN_ID//\'/\'\'}"
    _interspect_sqlite_write "$_INTERSPECT_DB" \
        "UPDATE sessions SET run_id = '${E_RUN_ID}' WHERE session_id = '${E_SID}';" \
        >/dev/null || true
fi

# Consume kernel events (catch up since last session)
_interspect_consume_kernel_events "$SESSION_ID" 2>/dev/null || true

# Classify session source for calibration weighting
BEAD_ID=$(cat /tmp/interstat-bead-"${SESSION_ID}" 2>/dev/null || echo "")
SESSION_SOURCE="normal"
SESSION_SOURCE=$(_interspect_classify_session_source "$BEAD_ID" 2>/dev/null) || true
_interspect_update_session_source "$SESSION_ID" "$SESSION_SOURCE" 2>/dev/null || true

# Sweep unrecorded verdicts from previous quality-gates runs
# An empty folder means the selected project's own.
_interspect_sweep_verdicts "" "$SESSION_ID" 2>/dev/null || true

exit 0
