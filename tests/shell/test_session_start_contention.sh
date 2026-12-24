#!/usr/bin/env bash
# Session starts that overlap, or meet a busy database, must succeed and leave the
# store intact. The hook records nothing (collection is frozen); the intake steps it
# used to run must still record every session, so the freeze can be undone.
set -eo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
TEST_DIR=$(mktemp -d)
REAL_HOME="$HOME"
trap 'HOME="$REAL_HOME"; rm -rf "$TEST_DIR"' EXIT
export HOME="$TEST_DIR/home" CLAUDE_PROJECT_DIR="$TEST_DIR/project" CLAUDE_PLUGIN_ROOT="$ROOT"
mkdir -p "$HOME" "$CLAUDE_PROJECT_DIR"
unset INTERSPECT_PRIVATE_DB
DB="$CLAUDE_PROJECT_DIR/.clavain/interspect/interspect.db"

FAIL=0
check() {
    if [[ "$2" == "$3" ]]; then echo "  PASS: $1"; else echo "  FAIL: $1 (got '$2', expected '$3')"; FAIL=1; fi
}
start() { printf '{"session_id":"%s"}' "$1" | bash "$ROOT/hooks/interspect-session.sh"; }
intake() { printf '{"session_id":"%s"}' "$1" | bash "$ROOT/tests/shell/helpers/intake.sh"; }
count() { sqlite3 "$DB" "SELECT COUNT(*) FROM sessions WHERE session_id LIKE '$1';"; }

# Six first starts race to create the store.
PIDS=(); FAILED=0
for i in 1 2 3 4 5 6; do start "start-$i" >/dev/null & PIDS+=($!); done
for pid in "${PIDS[@]}"; do wait "$pid" || FAILED=$((FAILED + 1)); done
check "six overlapping starts succeed" "$FAILED" "0"
check "they leave an intact store" "$(sqlite3 "$DB" 'PRAGMA integrity_check;')" "ok"
check "they record nothing" "$(count '%')" "0"

intake first >/dev/null
check "first intake is recorded" "$(count first)" "1"
for i in 1 2 3 4 5 6; do intake "overlap-$i" >/dev/null & done
wait
check "six overlapping intakes are all recorded" "$(count 'overlap-%')" "6"

# Hold the write lock for two seconds while a session starts and an intake runs.
/usr/bin/env python3 - "$DB" "$TEST_DIR/locked" <<'PY' &
import pathlib, sqlite3, sys, time
con = sqlite3.connect(sys.argv[1], timeout=10, isolation_level=None)
con.execute("BEGIN IMMEDIATE")
pathlib.Path(sys.argv[2]).touch()
time.sleep(2)
con.execute("COMMIT")
PY
for _ in $(seq 600); do [[ -e "$TEST_DIR/locked" ]] && break; sleep 0.1; done
check "lock is held" "$([[ -e "$TEST_DIR/locked" ]] && echo yes)" "yes"
intake busy >"$TEST_DIR/intake.out" &
RC=0; OUT=$(start quiet) || RC=$?
wait
check "a start during a write lock succeeds" "$RC" "0"
check "it records nothing" "$(count quiet)" "0"
check "an intake during a write lock is recorded" "$(count busy)" "1"
OUT+=$'\n'$(cat "$TEST_DIR/intake.out")
check "waiting adds nothing to the hook output" "$(grep -c '^5000$' <<<"$OUT" || true)" "0"

[[ "$FAIL" -eq 0 ]]
