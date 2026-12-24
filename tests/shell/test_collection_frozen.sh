#!/usr/bin/env bash
# Automatic collection is frozen: no hook may record a session, an agent call, a
# kernel event or a verdict. The session hook still creates the database, because
# other tools record only into one that exists, and still shows its two notices.
# Evidence that other tools or a person record must be stored without a session row.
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
has() { [[ "$1" == *"$2"* ]] && echo yes || echo no; }

PROJ="$TEST_DIR/proj"
export HOME="$TEST_DIR/home" INTERLAB_MUTATIONS_DB="$TEST_DIR/mutations.db"
unset INTERSPECT_PRIVATE_DB INTERSPECT_DB INTERCORE_DB FLUX_ROUTING_OVERRIDES_PATH
export CLAUDE_PROJECT_DIR="$PROJ" CLAUDE_PLUGIN_ROOT="$SRC_DIR"
mkdir -p "$HOME" "$PROJ/.claude" "$PROJ/.clavain/verdicts"
cd "$PROJ" || exit 1
git init -q
STORE="$PROJ/.clavain/interspect"; DB="$STORE/interspect.db"; KERNEL=.clavain/intercore.db
q() { sqlite3 -cmd '.timeout 10000' "$DB" "$1"; }
start() { # session id, source
    printf '{"session_id":"%s","source":"%s"}' "$1" "$2" | bash "$SRC_DIR/hooks/interspect-session.sh" 2>/dev/null
}
lib() { bash -c 'source "$CLAUDE_PLUGIN_ROOT/hooks/lib-interspect.sh"; _interspect_ensure_db; '"$1" 2>/dev/null; }
rows() { q "SELECT (SELECT COUNT(*) FROM sessions)||'/'||(SELECT COUNT(*) FROM evidence);"; }

echo "=== Only the session hook is registered ==="
for manifest in hooks/hooks.json kimi.plugin.json; do
    assert_eq "$manifest starts only the session hook" \
        "$(jq -r '.. | .command? // empty' "$SRC_DIR/$manifest" | sed 's|.*/||' | sort -u | tr '\n' ' ')" "interspect-session.sh "
done
assert_eq "every hook script is registered" \
    "$(cd "$SRC_DIR/hooks" && ls interspect-*.sh | tr '\n' ' ')" "interspect-session.sh "

echo "=== A first start creates an empty database ==="
OUT=$(start first startup)
assert_eq "it succeeds" "$?" "0"
assert_eq "the database exists and holds no rows" "$(rows)" "0/0"
assert_eq "it is intact" "$(q 'PRAGMA integrity_check;')" "ok"
assert_eq "it says nothing" "$OUT" ""

echo "=== Later starts leave waiting events and verdicts alone ==="
printf '{"status":"NEEDS_ATTENTION","findings_count":2,"model":"sonnet"}\n' > .clavain/verdicts/fd-safety.json
sqlite3 "$INTERLAB_MUTATIONS_DB" "CREATE TABLE mutations (id INTEGER PRIMARY KEY, task_type TEXT, hypothesis TEXT, quality_signal REAL, campaign_id TEXT, created_at TEXT, is_new_best INTEGER);
    INSERT INTO mutations VALUES (1,'speed','h1',0.5,'c','2026-01-01',1);"
positions() { ic --db="$KERNEL" events cursor list; ic --db="$KERNEL" state get interspect-disagreement-review-cursor global 2>&1; }
HAVE_IC=0
if command -v ic >/dev/null 2>&1; then
    HAVE_IC=1
    ic --db="$KERNEL" init >/dev/null
    start registers startup >/dev/null # registers the event position
    RUN=$(ic --db="$KERNEL" run create --project="$PROJ" --goal=x)
    ic --db="$KERNEL" run advance "$RUN" >/dev/null 2>&1
    ic --db="$KERNEL" events emit --source=review --type=disagreement_resolved --session=s \
        --context='{"finding_id":"f","agents":{"fd-safety":"high","fd-quality":"low"},"resolution":"discarded","dismissal_reason":"agent_wrong","chosen_severity":"low","impact":"decision_changed"}' >/dev/null
    BEFORE=$(positions)
else
    echo "  SKIP: ic is not installed; kernel events are not checked"
fi
for how in startup resume clear compact; do
    start "s-$how" "$how" >/dev/null
    assert_eq "$how adds no session or evidence" "$(rows)" "0/0"
done
(( ! HAVE_IC )) || assert_eq "the kernel positions do not move" "$(positions)" "$BEFORE"
assert_eq "no verdict is marked as recorded" "$(ls -A .clavain/verdicts | tr '\n' ' ')" "fd-safety.json "
if (( HAVE_IC )); then
    # The steps are only unplugged: run by hand, they take in what was waiting.
    lib '_interspect_consume_kernel_events by-hand' >/dev/null
    assert_eq "the waiting events were really there" "$(( $(q "SELECT COUNT(*) FROM evidence WHERE source LIKE 'kernel-%';") > 0 ))" "1"
    q "DELETE FROM evidence;"
fi

echo "=== What stays works without a session row ==="
q "INSERT INTO sessions (session_id,start_ts,project) VALUES ('stored','2026-01-01T00:00:00Z','proj');
   INSERT INTO evidence (ts,session_id,seq,source,event,context,project) VALUES ('2026-01-01T00:00:00Z','stored',1,'fd-x','agent_dispatch','{}','proj');"
STORED=$(q "SELECT * FROM sessions; SELECT * FROM evidence;")
# Resume the stored session itself: with a kernel run active, collection would link it.
if (( HAVE_IC )); then
    assert_eq "a kernel run is active" "$(lib '_interspect_run_id')" "$RUN"
fi
assert_eq "a start with stored rows says nothing" "$(start quiet startup)$(start stored resume)" ""
assert_eq "stored rows are unchanged" "$(q "SELECT * FROM sessions; SELECT * FROM evidence;")" "$STORED"
lib '_interspect_insert_evidence no-row fd-safety override agent_wrong "{}" interspect-correction' >/dev/null
assert_eq "a manual correction is recorded" \
    "$(q "SELECT source||'/'||event||'/'||project FROM evidence WHERE session_id='no-row';")" "fd-safety/override/proj"
printf '{"version":1,"overrides":[{"agent":"fd-kept-out","action":"exclude","reason":"r","evidence_ids":[],"created_by":"human"}]}\n' > .claude/routing-overrides.json
q "INSERT INTO canary (file,commit_sha,group_id,applied_at,window_uses,window_expires_at,baseline_override_rate,baseline_fp_rate,baseline_finding_density,status)
   VALUES ('f','c','fd-alerted','2026-01-01T00:00:00Z',20,'2026-01-02T00:00:00Z',0,0,0,'alert');"
OUT=$(start notices startup | jq -r 'select(.hookSpecificOutput.hookEventName == "SessionStart") | .hookSpecificOutput.additionalContext')
assert_eq "an exclusion is announced" "$(has "$OUT" "1 active exclusion(s): fd-kept-out")" "yes"
assert_eq "a stored alert is announced" "$(has "$OUT" "Canary alert for fd-alerted")" "yes"
assert_eq "nothing else is announced" "$(wc -l <<<"$OUT" | tr -d ' ')" "2"

echo "=== Nothing is written outside a project's own store ==="
q "DELETE FROM evidence; DELETE FROM sessions;"
assert_eq "input without a session id still succeeds" "$(printf '{}' | bash "$SRC_DIR/hooks/interspect-session.sh" >/dev/null 2>&1; echo $?)" "0"
assert_eq "and records nothing" "$(rows)" "0/0"
mkdir "$TEST_DIR/bare" && git -C "$TEST_DIR/bare" init -q
for input in '{}' '{"session_id":""}' 'not json' ''; do
    printf '%s' "$input" | CLAUDE_PROJECT_DIR="$TEST_DIR/bare" bash "$SRC_DIR/hooks/interspect-session.sh" >/dev/null 2>&1
    assert_eq "input '$input' succeeds and touches no store" "$?/$(ls -A "$TEST_DIR/bare")" "0/.git"
done
mkdir "$TEST_DIR/bin"; for t in bash cat dirname; do ln -s "$(type -P $t)" "$TEST_DIR/bin/$t"; done
head -c 1048576 /dev/zero | tr '\0' ' ' | PATH="$TEST_DIR/bin" bash "$SRC_DIR/hooks/interspect-session.sh" >/dev/null 2>&1
assert_eq "without jq or sqlite3 it still reads all its input" "${PIPESTATUS[*]}" "0 0 0"

echo ""
echo "Passed: $PASS  Failed: $FAIL"
(( FAIL == 0 ))
