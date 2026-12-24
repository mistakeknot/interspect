#!/usr/bin/env bash
# Skill calibration is frozen: no hook may start skill ingest, the skill-signal
# collectors or skill scoring. The rest of each hook must keep working, because
# other tools read the sessions and evidence tables.
#
# The hooks used to start these scripts in the background, so the test replaces
# them with stubs that log their name, then allows time for a stray one to start.
set -uo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
TEST_DIR=$(mktemp -d) && [[ -n "$TEST_DIR" && -d "$TEST_DIR" ]] || { echo "FAIL: mktemp -d"; exit 1; }
# Tests point HOME inside this folder; restore it so removing the folder is
# not mistaken for removing the home folder.
REAL_HOME=$HOME
trap 'HOME=$REAL_HOME; rm -rf "$TEST_DIR"' EXIT
PASS=0; FAIL=0
assert_eq() {
    if [[ "$2" == "$3" ]]; then echo "  PASS: $1"; PASS=$((PASS+1))
    else echo "  FAIL: $1 (got '$2', want '$3')"; FAIL=$((FAIL+1)); fi
}

PLUGIN="$TEST_DIR/plugin"; PROJ="$TEST_DIR/proj"; LOG="$TEST_DIR/started.log"
export HOME="$TEST_DIR/home"
unset INTERSPECT_PRIVATE_DB
mkdir -p "$PLUGIN" "$PROJ" "$HOME"
cp -R "$SRC_DIR/hooks" "$SRC_DIR/scripts" "$PLUGIN/"
[[ -d "$SRC_DIR/config" ]] && cp -R "$SRC_DIR/config" "$PLUGIN/"
STUBS=(ingest-skill-audit score-skills signals/collect_error signals/collect_bead_close
       signals/collect_no_redirect signals/collect_tokens)
for s in "${STUBS[@]}"; do
    [[ -f "$PLUGIN/scripts/$s.py" ]] || { echo "FAIL: no $s.py to stub"; exit 1; }
    printf '#!/usr/bin/env python3\nopen(%s, "a").write("%s\\n")\n' "'$LOG'" "$s" > "$PLUGIN/scripts/$s.py"
done
git -C "$PROJ" init -q
export CLAUDE_PROJECT_DIR="$PROJ" CLAUDE_PLUGIN_ROOT="$PLUGIN"
cd "$PROJ" || exit 1
DB="$PROJ/.clavain/interspect/interspect.db"
hook() { bash "$PLUGIN/hooks/$1" >/dev/null 2>&1; }

echo "=== Stubs log when run ==="
python3 "$PLUGIN/scripts/score-skills.py"
assert_eq "a started stub is seen" "$(cat "$LOG" 2>/dev/null)" "score-skills"
rm -f "$LOG"
chmod +x "$PLUGIN/scripts/signals/collect_error.py"
"$PLUGIN/scripts/signals/collect_error.py"
assert_eq "a stub started directly is seen" "$(cat "$LOG" 2>/dev/null)" "signals/collect_error"
rm -f "$LOG"

echo "=== Hooks start no skill script ==="
echo '{"session_id":"s1"}' | hook interspect-session.sh
assert_eq "session start succeeds" "$?" "0"
echo '{"session_id":"s1","tool_name":"Skill","tool_input":{"skill":"foo"}}' | hook interspect-evidence.sh
assert_eq "tool hook succeeds on a skill call" "$?" "0"
echo '{"session_id":"s1","tool_name":"Task","tool_input":{"subagent_type":"rev","description":"d"}}' | hook interspect-evidence.sh
assert_eq "tool hook succeeds on an agent call" "$?" "0"
echo '{"session_id":"s1"}' | hook interspect-session-end.sh
assert_eq "session end succeeds" "$?" "0"
calibrate=$(awk '/^```bash$/{on=1;next} /^```$/{on=0} on' "$SRC_DIR/commands/calibrate.md")
# It stops early on an empty database; ignore that so every step runs.
bash -c "exit() { :; }
$calibrate
echo reached-the-end" >"$TEST_DIR/calibrate.out" 2>&1
assert_eq "every step of the calibrate command ran" "$(tail -1 "$TEST_DIR/calibrate.out")" "reached-the-end"
sleep 3
assert_eq "no skill script was started" "$(sort -u "$LOG" 2>/dev/null | tr '\n' ' ')" ""

echo "=== The rest of the hooks still works ==="
assert_eq "session row recorded and closed" \
    "$(sqlite3 "$DB" "SELECT COUNT(*) FROM sessions WHERE session_id='s1' AND end_ts IS NOT NULL;")" "1"
assert_eq "agent call recorded" \
    "$(sqlite3 "$DB" "SELECT source||'/'||event FROM evidence WHERE session_id='s1';")" "rev/agent_dispatch"
assert_eq "skill tables still exist for readers" \
    "$(sqlite3 "$DB" "SELECT COUNT(*) FROM skill_signals;")" "0"

echo ""
echo "Passed: $PASS  Failed: $FAIL"
(( FAIL == 0 ))
