#!/usr/bin/env bash
# SessionStart hook: record session start in Interspect evidence store.
#
# Inserts a row into the sessions table. Silent — no output, no context injection.
# Runs async alongside the main session-start.sh hook.
#
# Input: Hook JSON on stdin (session_id)
# Output: None
# Exit: 0 always (fail-open)

set -uo pipefail
trap 'exit 0' ERR

# Guard: fail-open if dependencies unavailable
command -v jq &>/dev/null || exit 0
command -v sqlite3 &>/dev/null || exit 0

# Read hook input
INPUT=$(cat)

# Extract session_id
SESSION_ID=$(echo "$INPUT" | jq -r '.session_id // empty') || exit 0
[[ -z "$SESSION_ID" ]] && exit 0

# Source shared library
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
source "${SCRIPT_DIR}/lib-interspect.sh"

# Ensure DB exists
_interspect_ensure_db || exit 0

# Record session start
PROJECT=$(_interspect_project_name 2>/dev/null) || PROJECT=""
TS=$(date -u '+%Y-%m-%dT%H:%M:%SZ')

# SQL-escape
E_SID="${SESSION_ID//\'/\'\'}"
E_PROJECT="${PROJECT//\'/\'\'}"

sqlite3 "$_INTERSPECT_DB" \
    "INSERT OR IGNORE INTO sessions (session_id, start_ts, project) VALUES ('${E_SID}', '${TS}', '${E_PROJECT}');" \
    2>/dev/null || true

# Resolve active ic run for this project (fail-open)
RUN_ID=""
if _interspect_kernel_ready 2>/dev/null && PROJECT_ROOT=$(_interspect_project_root); then
    RUN_ID=$(_interspect_ic run current --project="$PROJECT_ROOT" 2>/dev/null) || RUN_ID=""
fi

# Store run_id if available (UPDATE is harmless if empty)
if [[ -n "$RUN_ID" ]]; then
    E_RUN_ID="${RUN_ID//\'/\'\'}"
    sqlite3 "$_INTERSPECT_DB" \
        "UPDATE sessions SET run_id = '${E_RUN_ID}' WHERE session_id = '${E_SID}';" \
        2>/dev/null || true
fi

# Consume kernel events (catch up since last session)
_interspect_consume_kernel_events "$SESSION_ID" 2>/dev/null || true

# Skill evidence catch-up ingest: drain any Skill rows
# accumulated since the last run into evidence + skill_signals. Backgrounded
# and fail-open so it never delays or breaks session start.
if command -v python3 &>/dev/null; then
    ( python3 "${SCRIPT_DIR}/../scripts/ingest-skill-audit.py" \
        --db "$_INTERSPECT_DB" >/dev/null 2>&1 || true ) &

    # Skill-signal collectors: normalize pending skill
    # evidence into skill_signals. The slow collectors (bead_close, no_redirect,
    # tokens) read .beads/issues.jsonl, session transcripts, and cass — all
    # fail-open. Backgrounded and capped via --limit so session start stays
    # cheap. The inline 'error' signal is written by ingest, so its catch-up
    # collector is omitted here.
    #
    # With many sessions starting at once (parallel agents on one host), each
    # session used to launch its own copy of these collectors, which read whole
    # transcripts, and the copies piled up and starved the machine. So only one
    # catch-up pass runs per DB at a time (non-blocking flock; a session that
    # loses the race skips, since the running pass drains the same backlog and
    # the next session retries), and the pass runs at the lowest CPU and I/O
    # priority. Without flock (e.g. stock macOS) it runs unserialized, as before.
    _SIGNALS_DIR="${SCRIPT_DIR}/../scripts/signals"
    if [[ -d "$_SIGNALS_DIR" ]]; then
        (
            if command -v flock &>/dev/null; then
                exec 2>/dev/null 9>"${_INTERSPECT_DB}.collect.lock" || exit 0
                flock -n 9 || exit 0
            fi
            _LOWPRI=()
            command -v nice &>/dev/null && _LOWPRI+=(nice -n 19)
            command -v ionice &>/dev/null && _LOWPRI=(ionice -c 3 ${_LOWPRI[@]+"${_LOWPRI[@]}"})
            # Bounds per collector: wall-clock timeout and a virtual-memory cap
            # (a runaway pass is killed rather than starving the host). Both
            # tunable; set to 0 to disable.
            _TMO="${INTERSPECT_COLLECT_TIMEOUT:-300}"
            _MEM="${INTERSPECT_COLLECT_MEM_KB:-2097152}"
            [[ "$_MEM" =~ ^[0-9]+$ && "$_MEM" -gt 0 ]] && ulimit -v "$_MEM" 2>/dev/null
            _TMOCMD=()
            if [[ "$_TMO" =~ ^[0-9]+$ && "$_TMO" -gt 0 ]] && command -v timeout &>/dev/null; then
                _TMOCMD=(timeout -k 10 "$_TMO")
            fi
            for _c in collect_bead_close collect_no_redirect collect_tokens; do
                ${_LOWPRI[@]+"${_LOWPRI[@]}"} ${_TMOCMD[@]+"${_TMOCMD[@]}"} python3 "${_SIGNALS_DIR}/${_c}.py" \
                    --db "$_INTERSPECT_DB" --limit 200 >/dev/null 2>&1 || true
            done
        ) &
    fi
fi

# Classify session source for calibration weighting
BEAD_ID=$(cat /tmp/interstat-bead-"${SESSION_ID}" 2>/dev/null || echo "")
SESSION_SOURCE="normal"
SESSION_SOURCE=$(_interspect_classify_session_source "$BEAD_ID" 2>/dev/null) || true
_interspect_update_session_source "$SESSION_ID" "$SESSION_SOURCE" 2>/dev/null || true

# Sweep unrecorded verdicts from previous quality-gates runs
# Use absolute path — hook CWD may be plugin install dir, not project root
if _SWEEP_ROOT=$(_interspect_project_root); then
    _interspect_sweep_verdicts "${_SWEEP_ROOT}/.clavain/verdicts" "$SESSION_ID" 2>/dev/null || true
fi

# Check for canary alerts — evaluate completed canaries first
_interspect_check_canaries >/dev/null 2>&1 || true

# Build session-start summary: active overrides + canary alerts
SUMMARY_PARTS=()

# Active routing overrides
if ROOT=$(_interspect_project_root); then
    OVERRIDES_FILE="${ROOT}/${FLUX_ROUTING_OVERRIDES_PATH:-.claude/routing-overrides.json}"
    if [[ -f "$OVERRIDES_FILE" ]]; then
        OVERRIDE_COUNT=$(jq '[.overrides[] | select(.action == "exclude")] | length' "$OVERRIDES_FILE" 2>/dev/null || echo "0")
        PROPOSE_COUNT=$(jq '[.overrides[] | select(.action == "propose")] | length' "$OVERRIDES_FILE" 2>/dev/null || echo "0")
        if (( OVERRIDE_COUNT > 0 )); then
            EXCLUDED_AGENTS=$(jq -r '[.overrides[] | select(.action == "exclude") | .agent] | join(", ")' "$OVERRIDES_FILE" 2>/dev/null || echo "")
            SUMMARY_PARTS+=("Interspect: ${OVERRIDE_COUNT} active exclusion(s): ${EXCLUDED_AGENTS}")
        fi
        if (( PROPOSE_COUNT > 0 )); then
            PROPOSED_AGENTS=$(jq -r '[.overrides[] | select(.action == "propose") | .agent] | join(", ")' "$OVERRIDES_FILE" 2>/dev/null || echo "")
            SUMMARY_PARTS+=("Interspect: ${PROPOSE_COUNT} pending proposal(s): ${PROPOSED_AGENTS}. Run /interspect:interspect-approve <agent> to apply.")
        fi
    fi
fi

# Evidence stats
EVIDENCE_COUNT=$(sqlite3 "$_INTERSPECT_DB" "SELECT COUNT(*) FROM evidence;" 2>/dev/null || echo "0")
SESSION_COUNT=$(sqlite3 "$_INTERSPECT_DB" "SELECT COUNT(*) FROM sessions;" 2>/dev/null || echo "0")
if (( EVIDENCE_COUNT > 0 )); then
    SUMMARY_PARTS+=("Interspect: ${EVIDENCE_COUNT} evidence events across ${SESSION_COUNT} sessions.")
fi

# Canary alerts (highest priority — shown last so it's the final thing read)
ALERT_COUNT=$(sqlite3 "$_INTERSPECT_DB" "SELECT COUNT(*) FROM canary WHERE status = 'alert';" 2>/dev/null || echo "0")
if (( ALERT_COUNT > 0 )); then
    ALERT_AGENTS=$(sqlite3 -separator ', ' "$_INTERSPECT_DB" "SELECT group_id FROM canary WHERE status = 'alert';" 2>/dev/null || echo "")
    SUMMARY_PARTS+=("WARNING: Canary alert for ${ALERT_AGENTS} — review quality may have degraded. Run /interspect:interspect-status or /interspect:interspect-revert <agent>.")
fi

# Inject active overlays into session context (fail-open)
if ROOT=$(_interspect_project_root); then
    OVERLAY_DIR="${ROOT}/.clavain/interspect/overlays"
    if [[ -d "$OVERLAY_DIR" ]]; then
        OVERLAY_TOKENS=0
        MAX_OVERLAY_TOKENS=2000
        for agent_dir in "$OVERLAY_DIR"/*/; do
            [[ -d "$agent_dir" ]] || continue
            agent=$(basename "$agent_dir")
            agent_content=$(_interspect_read_overlays "$agent" 2>/dev/null) || continue
            [[ -z "$agent_content" ]] && continue
            tokens=$(_interspect_count_overlay_tokens "$agent_content")
            new_total=$((OVERLAY_TOKENS + tokens))
            if (( new_total > MAX_OVERLAY_TOKENS )); then
                break
            fi
            OVERLAY_TOKENS=$new_total
            SUMMARY_PARTS+=("[Interspect tuning for ${agent}]"$'\n'"${agent_content}")
        done
    fi
fi

# --- Skill calibration (throttled, fail-open) ---------------------------
# Refresh per-skill composite scores from collected signals at most once/24h.
# score-skills.py makes no API calls; backgrounded so session start never blocks.
CALIB_SENTINEL="${HOME}/.clavain/interspect/.skill-scoring-last-run"
SCORE_SCRIPT="$(dirname "${BASH_SOURCE[0]}")/../scripts/score-skills.py"
SCORE_COMMAND=(python3 "$SCORE_SCRIPT" --db "$_INTERSPECT_DB")
SCORE_LOG="${HOME}/.clavain/logs/skill-scoring.log"
if [[ "${INTERSPECT_PRIVATE_DB+x}" == x ]]; then
    CALIB_SENTINEL="$(dirname "$_INTERSPECT_DB")/.skill-scoring-last-run"
    SCORE_LOG="$(dirname "$_INTERSPECT_DB")/skill-scoring.log"
fi
if [[ -f "$SCORE_SCRIPT" ]] && command -v python3 >/dev/null 2>&1; then
    if [[ ! -f "$CALIB_SENTINEL" ]] || [[ -n "$(find "$CALIB_SENTINEL" -mmin +1440 2>/dev/null)" ]]; then
        mkdir -p "$(dirname "$CALIB_SENTINEL")" "$(dirname "$SCORE_LOG")"
        touch "$CALIB_SENTINEL"
        ( nohup "${SCORE_COMMAND[@]}" >> "$SCORE_LOG" 2>&1 & ) 2>/dev/null
    fi
fi

# Emit summary as additionalContext if there's anything to report
if (( ${#SUMMARY_PARTS[@]} > 0 )); then
    # Join parts with newlines (safe via jq)
    SUMMARY=$(printf '%s\n' "${SUMMARY_PARTS[@]}")
    jq -n --arg ctx "$SUMMARY" '{"additionalContext":$ctx}'
fi

exit 0
