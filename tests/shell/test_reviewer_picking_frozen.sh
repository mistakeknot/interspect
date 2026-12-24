#!/usr/bin/env bash
# Automatic reviewer picking is frozen: no hook, script or command may sample or
# judge canaries, calibrate, propose or apply exclusions, or add tuning text to a
# session. Manual corrections, exclusions and reverts must keep working, and
# stored rows must stay as they are.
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

PLUGIN="$TEST_DIR/plugin"; PROJ="$TEST_DIR/proj"; LOG="$TEST_DIR/started.log"
export HOME="$TEST_DIR/home" INTERSPECT_QUARANTINE_HOURS=0
unset INTERSPECT_PRIVATE_DB FLUX_ROUTING_OVERRIDES_PATH
mkdir -p "$PLUGIN" "$PROJ/.claude" "$HOME" "$TEST_DIR/bin"
cp -R "$SRC_DIR/hooks" "$SRC_DIR/scripts" "$SRC_DIR/commands" "$PLUGIN/"
[[ -d "$SRC_DIR/config" ]] && cp -R "$SRC_DIR/config" "$PLUGIN/"
# Calibration runs through the Clavain command line; record any call.
printf '#!/usr/bin/env bash\necho "$*" >> %q\n' "$LOG" > "$TEST_DIR/bin/clavain-cli"
chmod +x "$TEST_DIR/bin/clavain-cli"
export PATH="$TEST_DIR/bin:$PATH"
export CLAUDE_PROJECT_DIR="$PROJ" CLAUDE_PLUGIN_ROOT="$PLUGIN" CLAUDE_SESSION_ID=manual
cd "$PROJ" || exit 1
git init -q && git config user.email t@example.com && git config user.name t
STORE="$PROJ/.clavain/interspect"; DB="$STORE/interspect.db"
q() { sqlite3 "$DB" "$1"; }
hook() { bash "$PLUGIN/hooks/$1" 2>/dev/null; }
lib() { bash -c 'source "$CLAUDE_PLUGIN_ROOT/hooks/lib-interspect.sh"; _interspect_ensure_db; '"$1" 2>&1; }
canaries() { q "SELECT group_id||':'||status||':'||uses_so_far FROM canary ORDER BY id;" | tr '\n' ' '; }

echo "=== Seed a store that would trigger every automatic step ==="
lib : >/dev/null
q "INSERT INTO canary (file,commit_sha,group_id,applied_at,window_uses,window_expires_at,baseline_override_rate,baseline_fp_rate,baseline_finding_density,status)
   VALUES ('f','c','fd-open','2026-01-01T00:00:00Z',20,'2099-01-01T00:00:00Z',0,0,0,'active'),
          ('f','c','fd-done','2026-01-01T00:00:00Z',20,'2026-01-02T00:00:00Z',0,0,0,'active');"
for i in 1 2 3 4 5; do
    q "INSERT INTO sessions (session_id,start_ts,end_ts,project,source) VALUES ('old-$i',datetime('now','-$i days'),datetime('now','-$i days','+1 hour'),'proj','normal');"
    lib "_interspect_record_verdict old-$i fd-quality NEEDS_ATTENTION 1 sonnet shipping" >/dev/null
done
mkdir -p "$STORE/overlays/fd-open"
printf -- '---\nactive: true\n---\nTUNING TEXT\n' > "$STORE/overlays/fd-open/one.md"
printf '{"protected_paths":[],"modification_allow_list":[".claude/*"]}\n' > "$STORE/protected-paths.json"
cat > "$PROJ/.claude/routing-overrides.json" <<'JSON'
{"version":1,"overrides":[{"agent":"fd-waiting","action":"propose","reason":"r","evidence_ids":[]},{"agent":"fd-kept-out","action":"exclude","reason":"r","evidence_ids":[],"created_by":"human"}]}
JSON
git add .claude && git commit -qm seed
BEFORE=$(canaries)
assert_eq "both canaries start active" "$BEFORE" "fd-open:active:0 fd-done:active:0 "

echo "=== Hooks take no automatic step ==="
START=$(echo '{"session_id":"s1"}' | hook interspect-session.sh)
assert_eq "session start succeeds" "$?" "0"
echo '{"session_id":"s1","tool_name":"Task","tool_input":{"subagent_type":"rev","description":"d"}}' | hook interspect-evidence.sh
assert_eq "tool hook succeeds" "$?" "0"
lib '_interspect_insert_evidence s1 fd-open override agent_wrong "{}" interspect-correction' >/dev/null
echo '{"session_id":"s1"}' | hook interspect-session-end.sh
assert_eq "session end succeeds" "$?" "0"
assert_eq "tuning text is not added to the session" "$(has "$START" "TUNING TEXT")" "no"
assert_eq "a waiting proposal is not offered" "$(has "$START" "fd-waiting")" "no"
assert_eq "no canary sample is taken" "$(q "SELECT COUNT(*) FROM canary_samples;")" "0"
assert_eq "no canary is judged" "$(canaries)" "$BEFORE"

echo "=== The routing calibration script does nothing ==="
bash "$PLUGIN/scripts/write-routing-calibration.sh" >/dev/null 2>&1
assert_eq "it reports a valid no-op" "$?" "2"
printf '{"schema_version":2,"kept":true}\n' > "$STORE/routing-calibration.json"
bash "$PLUGIN/scripts/write-routing-calibration.sh" >/dev/null 2>&1
assert_eq "it reports a no-op over an existing file" "$?" "2"
assert_eq "it leaves an existing file alone" "$(cat "$STORE/routing-calibration.json")" '{"schema_version":2,"kept":true}'
rm "$STORE/routing-calibration.json"
assert_eq "nothing was calibrated" "$(cat "$LOG" 2>/dev/null)$(find "$PROJ/.clavain" -name '*calibration*')" ""

echo "=== Frozen commands hold no steps ==="
for c in calibrate interspect-propose interspect-approve interspect-tune interspect-enable-autonomy; do
    doc=$(cat "$PLUGIN/commands/$c.md")
    assert_eq "$c says it is frozen and runs nothing" \
        "$(has "$doc" "**Frozen.**")/$(has "$doc" '```')/$(has "$doc" '_interspect_')" "yes/no/no"
    assert_eq "$c is not offered to the model" "$(has "$doc" "disable-model-invocation: true")" "yes"
done
assert_eq "status does not judge canaries" "$(grep -c '_interspect_check_canaries' "$PLUGIN/commands/interspect-status.md")" "0"

echo "=== What stays ==="
assert_eq "active exclusions are still announced" "$(has "$START" "fd-kept-out")" "yes"
assert_eq "session row recorded and closed" \
    "$(q "SELECT COUNT(*) FROM sessions WHERE session_id='s1' AND end_ts IS NOT NULL;")" "1"
assert_eq "agent call recorded" "$(q "SELECT source FROM evidence WHERE session_id='s1' AND event='agent_dispatch';")" "rev"
assert_eq "manual correction recorded" "$(q "SELECT source FROM evidence WHERE session_id='s1' AND event='override';")" "fd-open"
q "UPDATE canary SET status='alert' WHERE group_id='fd-done';"
assert_eq "a stored alert is still shown" \
    "$(has "$(echo '{"session_id":"s2"}' | hook interspect-session.sh)" "Canary alert for fd-done")" "yes"

echo "=== Manual exclusion and revert ==="
state() { jq -r --arg a "$1" '[.overrides[]|select(.agent==$a)|.action]|join(",")' "$PROJ/.claude/routing-overrides.json"; }
exclude() { lib "_interspect_apply_routing_override $1 '${2:-not relevant}' '[]' human >/dev/null; echo rc=\$?" | grep -o 'rc=.*'; }
revert() { lib "_interspect_revert_routing_override $1 >/dev/null; echo rc=\$?" | grep -o 'rc=.*'; }
# fd-open still has an old active canary, which nothing will ever close.
assert_eq "exclude an agent that has an old canary" "$(exclude fd-open)/$(state fd-open)" "rc=0/exclude"
assert_eq "it starts no new canary" "$(q "SELECT COUNT(*) FROM canary;")" "2"
assert_eq "it is recorded" "$(q "SELECT status FROM modifications WHERE group_id='fd-open';")" "applied"
assert_eq "revert it" "$(revert fd-open)/$(state fd-open)" "rc=0/"
assert_eq "the revert closes the old canary" "$(q "SELECT status FROM canary WHERE group_id='fd-open';")" "reverted"
assert_eq "exclude it again" "$(exclude fd-open)/$(state fd-open)" "rc=0/exclude"
assert_eq "exclude a second agent" "$(exclude fd-other)/$(state fd-other)" "rc=0/exclude"

# Proposals can no longer be approved, so excluding by hand must replace one.
# Run the command page's own check, then its status counts.
block() { awk -v want="$2" '/^```bash/{b="";on=1;next} /^```/{if(on&&index(b,want)){printf "%s",b;exit} on=0;next} on{b=b $0 "\n"}' "$PLUGIN/commands/$1.md"; }
GUARD=$(block interspect-override 'is already excluded')
assert_eq "the override page has its check" "$(has "$GUARD" "_interspect_override_exists")" "yes"
assert_eq "the page lets a waiting proposal be excluded" "$(lib "AGENT=fd-waiting; $GUARD")" ""
assert_eq "the page stops for an excluded agent" "$(has "$(lib "AGENT=fd-kept-out; $GUARD")" "already excluded")" "yes"
COUNTS=$(block interspect-status 'OVERRIDES_JSON=')
assert_eq "status counts exclusions and proposals apart" "$(lib "$COUNTS"'
echo "$EXCLUSION_COUNT/$PROPOSAL_COUNT"')" "3/1"
assert_eq "exclude an agent that has a waiting proposal" "$(exclude fd-waiting)/$(state fd-waiting)" "rc=0/exclude"
assert_eq "that is recorded too" "$(q "SELECT COUNT(*) FROM modifications WHERE group_id='fd-waiting';")" "1"
assert_eq "excluding it again changes the entry, not the count" \
    "$(exclude fd-waiting redundant)/$(state fd-waiting)/$(q "SELECT COUNT(*) FROM modifications WHERE group_id='fd-waiting';")" "rc=0/exclude/1"
assert_eq "no entry claims to be monitored" "$(jq '[.overrides[]|select(has("canary"))]|length' "$PROJ/.claude/routing-overrides.json")" "0"
assert_eq "other entries are kept" "$(state fd-kept-out)" "exclude"
assert_eq "still no new canary" "$(q "SELECT COUNT(*) FROM canary;")" "2"

echo ""
echo "Passed: $PASS  Failed: $FAIL"
(( FAIL == 0 ))
