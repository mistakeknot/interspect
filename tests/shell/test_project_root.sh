#!/usr/bin/env bash
# Regression test for _interspect_project_root / _interspect_db_path / _interspect_ensure_db,
# cross-repo git metadata isolation, command markdown blocks, and session hook root hygiene.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

TEST_DIR="$(cd "$(mktemp -d)" && pwd -P)"
# A repository above the temp directory must not count as the project.
export GIT_CEILING_DIRECTORIES="${TEST_DIR%/*}"
trap 'rm -rf "$TEST_DIR"' EXIT

PASS=0
FAIL=0

assert_fail() {
    local desc="$1" rc="$2"
    if [[ "$rc" -ne 0 ]]; then
        echo "  PASS: $desc (rc=$rc)"
        ((PASS++)) || true
    else
        echo "  FAIL: $desc (expected non-zero rc, got 0)"
        ((FAIL++)) || true
    fi
}

assert_ok() {
    local desc="$1" rc="$2"
    if [[ "$rc" -eq 0 ]]; then
        echo "  PASS: $desc"
        ((PASS++)) || true
    else
        echo "  FAIL: $desc (expected rc=0, got $rc)"
        ((FAIL++)) || true
    fi
}

assert_eq() {
    local desc="$1" got="$2" expected="$3"
    if [[ "$got" == "$expected" ]]; then
        echo "  PASS: $desc"
        ((PASS++)) || true
    else
        echo "  FAIL: $desc (got '$got', expected '$expected')"
        ((FAIL++)) || true
    fi
}

extract_bash_block() {
    local md_file="$1" needle="$2"
    python3 - "$md_file" "$needle" <<'PY'
import re, sys
text = open(sys.argv[1], encoding="utf-8").read()
needle = sys.argv[2]
for block in re.findall(r"```bash\n(.*?)```", text, re.S):
    if needle in block:
        sys.stdout.write(block)
        sys.exit(0)
sys.stderr.write(f"block matching {needle!r} not found in {sys.argv[1]}\n")
sys.exit(1)
PY
}

echo "=== 1. Non-git CWD with NO CLAUDE_PROJECT_DIR must refuse and write nothing ==="
NONGIT_CWD="$TEST_DIR/nongit-cwd"
mkdir -p "$NONGIT_CWD/.clavain/interspect"
rc=0
(
    cd "$NONGIT_CWD"
    unset CLAUDE_PROJECT_DIR INTERSPECT_PRIVATE_DB
    export HOME="$TEST_DIR/home"
    mkdir -p "$HOME"
    source "$REPO_ROOT/hooks/lib-interspect.sh"
    _interspect_db_path >/dev/null 2>&1
) || rc=$?
assert_fail "non-git CWD even with existing .clavain/interspect is rejected" "$rc"

rc=0
(
    cd "$NONGIT_CWD"
    unset CLAUDE_PROJECT_DIR INTERSPECT_PRIVATE_DB
    export HOME="$TEST_DIR/home"
    source "$REPO_ROOT/hooks/lib-interspect.sh"
    _interspect_ensure_db >/dev/null 2>&1
) || rc=$?
assert_fail "_interspect_ensure_db refuses non-git CWD" "$rc"
[[ ! -e "$NONGIT_CWD/.clavain/interspect/interspect.db" ]]
assert_ok "no interspect.db created inside non-git CWD" "$?"

EMPTY_CWD="$TEST_DIR/empty-nongit-cwd"
mkdir -p "$EMPTY_CWD"
(
    cd "$EMPTY_CWD"
    unset CLAUDE_PROJECT_DIR INTERSPECT_PRIVATE_DB
    export HOME="$TEST_DIR/home"
    source "$REPO_ROOT/hooks/lib-interspect.sh"
    _interspect_read_routing_overrides_locked >/dev/null 2>&1 || true
    _interspect_load_manifest >/dev/null 2>&1 || true
    _interspect_load_confidence >/dev/null 2>&1 || true
)
[[ ! -e "$EMPTY_CWD/.clavain" ]]
assert_ok "read/load helpers create no .clavain directory in non-git CWD" "$?"

echo "=== 2. Refused roots (/, shared temp dirs, symlinks, files, whitespace) ==="
TMP_LINK="$TEST_DIR/link-to-tmp"
ln -s /tmp "$TMP_LINK"
REG_FILE="$TEST_DIR/not-a-dir.txt"
printf 'x\n' > "$REG_FILE"

for badroot in / /tmp /tmp/ /tmp/// /var/tmp /var/tmp/ /private/tmp /private/tmp// /private/var/tmp /dev/shm "$TMP_LINK" "$REG_FILE" "   "; do
    rc=0
    (
        cd "$TEST_DIR"
        export CLAUDE_PROJECT_DIR="$badroot"
        unset INTERSPECT_PRIVATE_DB
        source "$REPO_ROOT/hooks/lib-interspect.sh"
        _interspect_db_path >/dev/null 2>&1
    ) || rc=$?
    assert_fail "CLAUDE_PROJECT_DIR='$badroot' is rejected" "$rc"
done

echo "=== 3. Valid dedicated CLAUDE_PROJECT_DIR subdir still works ==="
GOOD_PROJ="$TEST_DIR/valid-project"
mkdir -p "$GOOD_PROJ"
rc=0
out=$(
    cd "$TEST_DIR"
    export CLAUDE_PROJECT_DIR="$GOOD_PROJ"
    unset INTERSPECT_PRIVATE_DB
    source "$REPO_ROOT/hooks/lib-interspect.sh"
    _interspect_db_path
) || rc=$?
assert_ok "explicit project dir resolves" "$rc"
[[ "$out" == "${GOOD_PROJ}/.clavain/interspect/interspect.db" ]]
assert_ok "resolved path matches expected project DB" "$?"

echo "=== 4. Valid git repo resolves without CLAUDE_PROJECT_DIR ==="
GIT_PROJ="$TEST_DIR/git-project"
mkdir -p "$GIT_PROJ"
git -C "$GIT_PROJ" init -q
rc=0
out=$(
    cd "$GIT_PROJ"
    unset CLAUDE_PROJECT_DIR INTERSPECT_PRIVATE_DB
    source "$REPO_ROOT/hooks/lib-interspect.sh"
    _interspect_db_path
) || rc=$?
assert_ok "git repo root resolves without CLAUDE_PROJECT_DIR" "$rc"
[[ "$out" == "${GIT_PROJ}/.clavain/interspect/interspect.db" ]]
assert_ok "resolved path matches git root DB" "$?"

echo "=== 5. No project root: empty output, clear error, nothing written ==="
run_no_root() (
    cd "$EMPTY_CWD"
    unset CLAUDE_PROJECT_DIR INTERSPECT_PRIVATE_DB
    export HOME="$TEST_DIR/home"
    source "$REPO_ROOT/hooks/lib-interspect.sh"
    "$@"
)
rc=0; out=$(run_no_root _interspect_project_root 2>/dev/null) || rc=$?
assert_fail "_interspect_project_root fails" "$rc"
[[ -z "$out" ]]; assert_ok "_interspect_project_root prints nothing" "$?"
rc=0; out=$(run_no_root _interspect_project_name 2>/dev/null) || rc=$?
assert_fail "_interspect_project_name fails without project root (never pwd)" "$rc"
[[ -z "$out" ]]; assert_ok "_interspect_project_name prints nothing without root" "$?"
rc=0; out=$(run_no_root _interspect_set_autonomy true 2>&1) || rc=$?
assert_fail "_interspect_set_autonomy fails" "$rc"
[[ "$out" == *"no project root"* ]]; assert_ok "_interspect_set_autonomy says why" "$?"
rc=0
(
    cd "$EMPTY_CWD"
    unset CLAUDE_PROJECT_DIR INTERSPECT_PRIVATE_DB
    export HOME="$TEST_DIR/home"
    echo '{"session_id":"s1"}' | bash "$REPO_ROOT/hooks/interspect-session.sh"
) >/dev/null 2>&1 || rc=$?
assert_ok "session hook exits 0" "$rc"
[[ -z "$(ls -A "$EMPTY_CWD")" ]]; assert_ok "nothing written to the working directory" "$?"

echo "=== 6. CLAUDE_PROJECT_DIR wins over the enclosing repository for every caller ==="
for proj in "$GOOD_PROJ" "$GIT_PROJ"; do
    mkdir -p "$proj/.clavain/interspect"
    echo '{"autonomy":false}' > "$proj/.clavain/interspect/confidence.json"
done
rc=0
(
    cd "$GIT_PROJ"
    export CLAUDE_PROJECT_DIR="$GOOD_PROJ" HOME="$TEST_DIR/home"
    unset INTERSPECT_PRIVATE_DB
    source "$REPO_ROOT/hooks/lib-interspect.sh"
    [[ "$(_interspect_project_root)" == "$GOOD_PROJ" ]] &&
        [[ "$(_interspect_db_path)" == "$GOOD_PROJ/"* ]] &&
        _interspect_set_autonomy true >/dev/null 2>&1
) || rc=$?
assert_ok "root, database and autonomy setting agree" "$rc"
[[ "$(jq -r .autonomy "$GOOD_PROJ/.clavain/interspect/confidence.json") $(jq -r .autonomy "$GIT_PROJ/.clavain/interspect/confidence.json")" == "true false" ]]
assert_ok "autonomy setting is written to CLAUDE_PROJECT_DIR only" "$?"

echo "=== 7. Finding 10: git metadata & project identity come from selected root, never CWD ==="
REPO_A="$TEST_DIR/repo-a"
REPO_B="$TEST_DIR/repo-b"
NONGIT_A="$TEST_DIR/nongit-a"
mkdir -p "$REPO_A" "$REPO_B" "$NONGIT_A"

for r in "$REPO_A" "$REPO_B"; do
    git -C "$r" init -q
    git -C "$r" config user.name "Test User"
    git -C "$r" config user.email "test@example.com"
done

printf 'alpha\n' > "$REPO_A/a.txt"
git -C "$REPO_A" checkout -qb branch-a
git -C "$REPO_A" add a.txt
git -C "$REPO_A" commit -qm "commit in repo A"
SHA_A="$(git -C "$REPO_A" rev-parse --short HEAD)"

printf 'beta\n' > "$REPO_B/b.txt"
git -C "$REPO_B" checkout -qb branch-b
git -C "$REPO_B" add b.txt
git -C "$REPO_B" commit -qm "commit in repo B"
# Second commit + staged interspect change so HEAD~1 exists and CWD git diff looks self-building.
mkdir -p "$REPO_B/interverse/interspect"
printf 'edit\n' > "$REPO_B/interverse/interspect/change.txt"
git -C "$REPO_B" add interverse/interspect/change.txt
git -C "$REPO_B" commit -qm "interspect change in repo B"
SHA_B="$(git -C "$REPO_B" rev-parse --short HEAD)"

[[ "$SHA_A" != "$SHA_B" ]]
assert_ok "test setup has distinct commits in repo A and repo B" "$?"

rc=0
(
    cd "$REPO_B"
    export CLAUDE_PROJECT_DIR="$REPO_A" HOME="$TEST_DIR/home"
    export INTERSPECT_QUARANTINE_HOURS=0
    unset INTERSPECT_PRIVATE_DB
    source "$REPO_ROOT/hooks/lib-interspect.sh"
    _interspect_ensure_db
    _interspect_insert_evidence "sess-a1" "fd-safety" "agent_dispatch" "" '{"subagent_type":"fd-safety"}' "interspect-evidence" "" "" "" "agent"
    _interspect_insert_evidence "sess-a1" "Bash" "tool_error_rate_high" "" '{"count":3}' "tool-time-pattern" "" "" "" "tool"
) || rc=$?
assert_ok "evidence inserts succeed with CLAUDE_PROJECT_DIR=repo-a and CWD=repo-b" "$rc"

DB_A="$REPO_A/.clavain/interspect/interspect.db"
[[ -f "$DB_A" && ! -e "$REPO_B/.clavain" ]]
assert_ok "DB created in repo-a only, repo-b untouched" "$?"

AGENT_ROW=$(sqlite3 -separator '|' "$DB_A" "SELECT project, source_version FROM evidence WHERE source_kind='agent' LIMIT 1;")
assert_eq "agent evidence records repo-a project and repo-a commit" "$AGENT_ROW" "repo-a|${SHA_A}"

TOOL_ROW=$(sqlite3 -separator '|' "$DB_A" "SELECT project, source_version FROM evidence WHERE source_kind='tool' LIMIT 1;")
assert_eq "tool evidence records repo-a project and repo-a commit" "$TOOL_ROW" "repo-a|${SHA_A}"

SESS_SRC=$(
    cd "$REPO_B"
    export CLAUDE_PROJECT_DIR="$REPO_A" HOME="$TEST_DIR/home"
    unset INTERSPECT_PRIVATE_DB
    source "$REPO_ROOT/hooks/lib-interspect.sh"
    _interspect_classify_session_source ""
)
assert_eq "_interspect_classify_session_source reads repo-a git diff, not CWD repo-b" "$SESS_SRC" "normal"

SESS_SRC_B=$(
    cd "$REPO_A"
    export CLAUDE_PROJECT_DIR="$REPO_B" HOME="$TEST_DIR/home"
    unset INTERSPECT_PRIVATE_DB
    source "$REPO_ROOT/hooks/lib-interspect.sh"
    _interspect_classify_session_source ""
)
assert_eq "_interspect_classify_session_source reads repo-b git diff when CLAUDE_PROJECT_DIR=repo-b" "$SESS_SRC_B" "self-building"

BRANCH_A=$(
    cd "$REPO_B"
    export CLAUDE_PROJECT_DIR="$REPO_A" HOME="$TEST_DIR/home"
    unset INTERSPECT_PRIVATE_DB
    source "$REPO_ROOT/hooks/lib-interspect.sh"
    _interspect_project_branch
)
assert_eq "_interspect_project_branch reads repo-a branch, not CWD repo-b" "$BRANCH_A" "branch-a"

# Non-git CLAUDE_PROJECT_DIR while CWD is repo-b must record empty commit, never repo-b's SHA.
rc=0
(
    cd "$REPO_B"
    export CLAUDE_PROJECT_DIR="$NONGIT_A" HOME="$TEST_DIR/home"
    export INTERSPECT_QUARANTINE_HOURS=0
    unset INTERSPECT_PRIVATE_DB
    source "$REPO_ROOT/hooks/lib-interspect.sh"
    _interspect_ensure_db
    _interspect_insert_evidence "sess-ng1" "fd-safety" "agent_dispatch" "" '{}' "interspect-evidence" "" "" "" "agent"
    _interspect_insert_evidence "sess-ng1" "Bash" "tool_error_rate_high" "" '{}' "tool-time-pattern" "" "" "" "tool"
) || rc=$?
assert_ok "evidence inserts succeed with non-git CLAUDE_PROJECT_DIR and CWD=repo-b" "$rc"

DB_NG="$NONGIT_A/.clavain/interspect/interspect.db"
NG_AGENT=$(sqlite3 -separator '|' "$DB_NG" "SELECT project, COALESCE(source_version,'') FROM evidence WHERE source_kind='agent' LIMIT 1;")
assert_eq "non-git CLAUDE_PROJECT_DIR agent evidence has empty commit (not repo-b)" "$NG_AGENT" "nongit-a|"
NG_TOOL=$(sqlite3 -separator '|' "$DB_NG" "SELECT project, COALESCE(source_version,'') FROM evidence WHERE source_kind='tool' LIMIT 1;")
assert_eq "non-git CLAUDE_PROJECT_DIR tool evidence has empty commit (not repo-b)" "$NG_TOOL" "nongit-a|"

echo "=== 8. Finding 11: command markdown shell blocks run separately and honor project root ==="
mkdir -p "$REPO_A/.claude" "$REPO_B/.claude"
mkdir -p "$REPO_A/.clavain/interspect/overlays/fd-safety" "$REPO_B/.clavain/interspect/overlays/fd-safety"
mkdir -p "$REPO_A/.clavain/interspect/tool-remediations/Bash" "$REPO_B/.clavain/interspect/tool-remediations/Bash"
mkdir -p "$REPO_A/.clavain/flux-drive" "$REPO_B/.clavain/flux-drive"

cat > "$REPO_A/.claude/routing-overrides.json" <<'JSON'
{"version":1,"overrides":[{"agent":"fd-from-a","action":"propose","reason":"from A","evidence_ids":[],"created":"2026-01-01T00:00:00Z"},{"agent":"fd-excl-a","action":"exclude","reason":"excl A","evidence_ids":[]}]}
JSON
cat > "$REPO_B/.claude/routing-overrides.json" <<'JSON'
{"version":1,"overrides":[{"agent":"fd-from-b","action":"propose","reason":"from B","evidence_ids":[],"created":"2026-01-01T00:00:00Z"},{"agent":"fd-excl-b","action":"exclude","reason":"excl B","evidence_ids":[]}]}
JSON
cat > "$REPO_A/.clavain/interspect/routing-calibration.json" <<'JSON'
{"schema_version":3,"skills":[{"skill":"skill-a","score":0.8,"invocations_30d":12,"classified_from":"observed"}]}
JSON
cat > "$REPO_B/.clavain/interspect/routing-calibration.json" <<'JSON'
{"schema_version":3,"skills":[{"skill":"skill-b","score":0.2,"invocations_30d":15,"classified_from":"observed"}]}
JSON
cat > "$REPO_A/.clavain/interspect/plan-execution-calibration.json" <<'JSON'
{"schema_version":1,"overall_pass_rate":0.91,"total":11,"min_n":5,"cells":{"cell-a":{"n":11,"weighted_pass_rate":0.91,"escalated":0}}}
JSON
cat > "$REPO_B/.clavain/interspect/plan-execution-calibration.json" <<'JSON'
{"schema_version":1,"overall_pass_rate":0.12,"total":9,"min_n":5,"cells":{"cell-b":{"n":9,"weighted_pass_rate":0.12,"escalated":2}}}
JSON
cat > "$REPO_A/.clavain/flux-drive/domain-cache.json" <<'JSON'
{"domains":["domain-a"]}
JSON
cat > "$REPO_B/.clavain/flux-drive/domain-cache.json" <<'JSON'
{"domains":["domain-b"]}
JSON
printf -- '---\nactive: true\n---\noverlay from A\n' > "$REPO_A/.clavain/interspect/overlays/fd-safety/ov-a.md"
printf -- '---\nactive: true\n---\noverlay from B\n' > "$REPO_B/.clavain/interspect/overlays/fd-safety/ov-b.md"
printf -- '---\nactive: true\n---\nremediation from A\n' > "$REPO_A/.clavain/interspect/tool-remediations/Bash/tr-a.md"
printf -- '---\nactive: true\n---\nremediation from B\n' > "$REPO_B/.clavain/interspect/tool-remediations/Bash/tr-b.md"

# 8a. interspect-approve.md Read Pending Proposals (separate block!)
APPROVE_BLK=$(extract_bash_block "$REPO_ROOT/commands/interspect-approve.md" "PROPOSALS=")
out=$(
    cd "$REPO_B"
    export CLAUDE_PLUGIN_ROOT="$REPO_ROOT" CLAUDE_PROJECT_DIR="$REPO_A" HOME="$TEST_DIR/home"
    unset INTERSPECT_PRIVATE_DB
    bash -c "$APPROVE_BLK"$'\necho "PROPOSALS=$PROPOSALS"'
) 2>/dev/null
[[ "$out" == *"fd-from-a"* && "$out" != *"fd-from-b"* ]]
assert_ok "interspect-approve block selects CLAUDE_PROJECT_DIR over CWD when run separately" "$?"

rc=0
out=$(
    cd "$EMPTY_CWD"
    export CLAUDE_PLUGIN_ROOT="$REPO_ROOT" HOME="$TEST_DIR/home"
    unset CLAUDE_PROJECT_DIR INTERSPECT_PRIVATE_DB
    bash -c "$APPROVE_BLK" 2>&1
) || rc=$?
assert_fail "interspect-approve block fails in non-git CWD with no CLAUDE_PROJECT_DIR" "$rc"

# 8b. interspect-effectiveness.md Skill Mode (separate block!)
EFF_BLK=$(extract_bash_block "$REPO_ROOT/commands/interspect-effectiveness.md" "HIST_DIR=")
out=$(
    cd "$REPO_B"
    export CLAUDE_PLUGIN_ROOT="$REPO_ROOT" CLAUDE_PROJECT_DIR="$REPO_A" HOME="$TEST_DIR/home"
    unset INTERSPECT_PRIVATE_DB
    bash -c "$EFF_BLK"$'\necho "CAL=$CAL"\necho "CURRENT=$CURRENT"'
) 2>/dev/null
[[ "$out" == *"CAL=${REPO_A}/.clavain/interspect/routing-calibration.json"* && "$out" == *"skill-a"* && "$out" != *"skill-b"* ]]
assert_ok "interspect-effectiveness skill block reads CLAUDE_PROJECT_DIR when run separately" "$?"

out=$(
    cd "$EMPTY_CWD"
    export CLAUDE_PLUGIN_ROOT="$REPO_ROOT" HOME="$TEST_DIR/home"
    unset CLAUDE_PROJECT_DIR INTERSPECT_PRIVATE_DB
    bash -c "$EFF_BLK"$'\necho "CAL=$CAL"\necho "HIST_DIR=$HIST_DIR"\necho "CURRENT=$CURRENT"'
) 2>&1
[[ "$out" == *"CAL="* && "$out" != *"/.clavain"* && "$out" == *"CURRENT=[]"* ]]
assert_ok "interspect-effectiveness skill block never constructs /.clavain without root" "$?"

# 8c. interspect-status.md Skills block (separate block!)
STATUS_SKILLS_BLK=$(extract_bash_block "$REPO_ROOT/commands/interspect-status.md" "SKILL_SCORES=")
out=$(
    cd "$REPO_B"
    export CLAUDE_PLUGIN_ROOT="$REPO_ROOT" CLAUDE_PROJECT_DIR="$REPO_A" HOME="$TEST_DIR/home"
    unset INTERSPECT_PRIVATE_DB
    bash -c "$STATUS_SKILLS_BLK"$'\necho "SKILL_SCORES=$SKILL_SCORES"'
) 2>/dev/null
[[ "$out" == *"skill-a"* && "$out" != *"skill-b"* ]]
assert_ok "interspect-status skills block reads CLAUDE_PROJECT_DIR when run separately" "$?"

out=$(
    cd "$EMPTY_CWD"
    export CLAUDE_PLUGIN_ROOT="$REPO_ROOT" HOME="$TEST_DIR/home"
    unset CLAUDE_PROJECT_DIR INTERSPECT_PRIVATE_DB
    bash -c "$STATUS_SKILLS_BLK"$'\necho "CALIB_FILE=${CALIB_FILE:-}"\necho "SKILL_SCORES=${SKILL_SCORES:-}"'
) 2>&1
[[ "$out" != *"/.clavain"* && "$out" == *"SKILL_SCORES="* ]]
assert_ok "interspect-status skills block never constructs /.clavain without root" "$?"

# 8d. interspect-status.md Active Overlays block (separate block!)
STATUS_OV_BLK=$(extract_bash_block "$REPO_ROOT/commands/interspect-status.md" "OVERLAY_DIR=")
out=$(
    cd "$REPO_B"
    export CLAUDE_PLUGIN_ROOT="$REPO_ROOT" CLAUDE_PROJECT_DIR="$REPO_A" HOME="$TEST_DIR/home"
    unset INTERSPECT_PRIVATE_DB
    bash -c "$STATUS_OV_BLK"$'\necho "OVERLAY_DIR=$OVERLAY_DIR"\necho "TOTAL_ACTIVE=$TOTAL_ACTIVE"'
) 2>/dev/null
[[ "$out" == *"OVERLAY_DIR=${REPO_A}/.clavain/interspect/overlays"* && "$out" == *"TOTAL_ACTIVE=1"* ]]
assert_ok "interspect-status overlays block reads CLAUDE_PROJECT_DIR when run separately" "$?"

out=$(
    cd "$EMPTY_CWD"
    export CLAUDE_PLUGIN_ROOT="$REPO_ROOT" HOME="$TEST_DIR/home"
    unset CLAUDE_PROJECT_DIR INTERSPECT_PRIVATE_DB
    bash -c "$STATUS_OV_BLK"$'\necho "OVERLAY_DIR=$OVERLAY_DIR"'
) 2>&1
[[ "$out" != *"/.clavain"* ]]
assert_ok "interspect-status overlays block never constructs /.clavain without root" "$?"

# 8e. delegation-status.md Plan->Execution block (separate block!)
DELEG_PE_BLK=$(extract_bash_block "$REPO_ROOT/commands/delegation-status.md" "plan-execution-calibration.json")
out=$(
    cd "$REPO_B"
    export CLAUDE_PLUGIN_ROOT="$REPO_ROOT" CLAUDE_PROJECT_DIR="$REPO_A" HOME="$TEST_DIR/home"
    unset INTERSPECT_PRIVATE_DB
    bash -c "$DELEG_PE_BLK"
) 2>/dev/null
[[ "$out" == *"cell-a"* && "$out" != *"cell-b"* ]]
assert_ok "delegation-status plan-execution block reads CLAUDE_PROJECT_DIR when run separately" "$?"

out=$(
    cd "$EMPTY_CWD"
    export CLAUDE_PLUGIN_ROOT="$REPO_ROOT" HOME="$TEST_DIR/home"
    unset CLAUDE_PROJECT_DIR INTERSPECT_PRIVATE_DB
    bash -c "$DELEG_PE_BLK"$'\necho "PE=$PE"'
) 2>&1
[[ "$out" != *"/.clavain"* && "$out" == *"No plan-execution calibration yet"* ]]
assert_ok "delegation-status plan-execution block never constructs /.clavain without root" "$?"

# 8f. interspect-override.md domain-cache block (separate block!)
OVR_DOM_BLK=$(extract_bash_block "$REPO_ROOT/commands/interspect-override.md" "domain-cache.json")
out=$(
    cd "$REPO_B"
    export CLAUDE_PLUGIN_ROOT="$REPO_ROOT" CLAUDE_PROJECT_DIR="$REPO_A" HOME="$TEST_DIR/home"
    unset INTERSPECT_PRIVATE_DB
    bash -c "$OVR_DOM_BLK"$'\necho "DOMAINS=${DETECTED_DOMAINS[*]}"'
) 2>/dev/null
assert_eq "interspect-override domain block reads CLAUDE_PROJECT_DIR when run separately" "$out" "DOMAINS=domain-a"

# 8g. interspect-revert.md List Active Overlays and Tool Remediations (separate blocks!)
REV_OV_BLK=$(extract_bash_block "$REPO_ROOT/commands/interspect-revert.md" "ACTIVE_OVERLAYS=()")
out=$(
    cd "$REPO_B"
    export CLAUDE_PLUGIN_ROOT="$REPO_ROOT" CLAUDE_PROJECT_DIR="$REPO_A" HOME="$TEST_DIR/home"
    unset INTERSPECT_PRIVATE_DB
    bash -c 'AGENT=fd-safety'$'\n'"$REV_OV_BLK"$'\necho "OV=${ACTIVE_OVERLAYS[*]}"'
) 2>/dev/null
[[ "$out" == *"ov-a|overlay from A"* && "$out" != *"ov-b"* ]]
assert_ok "interspect-revert overlays block reads CLAUDE_PROJECT_DIR when run separately" "$?"

rc=0
out=$(
    cd "$EMPTY_CWD"
    export CLAUDE_PLUGIN_ROOT="$REPO_ROOT" HOME="$TEST_DIR/home"
    unset CLAUDE_PROJECT_DIR INTERSPECT_PRIVATE_DB
    bash -c 'AGENT=fd-safety'$'\n'"$REV_OV_BLK" 2>&1
) || rc=$?
assert_fail "interspect-revert overlays block fails without project root" "$rc"
[[ "$out" != *"/.clavain"* ]]
assert_ok "interspect-revert overlays block never constructs /.clavain" "$?"

REV_TR_BLK=$(extract_bash_block "$REPO_ROOT/commands/interspect-revert.md" "ACTIVE_REMEDIATIONS=()")
out=$(
    cd "$REPO_B"
    export CLAUDE_PLUGIN_ROOT="$REPO_ROOT" CLAUDE_PROJECT_DIR="$REPO_A" HOME="$TEST_DIR/home"
    unset INTERSPECT_PRIVATE_DB
    bash -c 'TOOL_SOURCE=Bash'$'\n'"$REV_TR_BLK"$'\necho "TR=${ACTIVE_REMEDIATIONS[*]}"'
) 2>/dev/null
[[ "$out" == *"tr-a|remediation from A"* && "$out" != *"tr-b"* ]]
assert_ok "interspect-revert tool-remediations block reads CLAUDE_PROJECT_DIR when run separately" "$?"

# 8h. interspect-reset.md Revert Active Routing Overrides block (separate block!)
RST_BLK=$(extract_bash_block "$REPO_ROOT/commands/interspect-reset.md" "OVERRIDE_COUNT=")
out=$(
    cd "$REPO_B"
    export CLAUDE_PLUGIN_ROOT="$REPO_ROOT" CLAUDE_PROJECT_DIR="$REPO_A" HOME="$TEST_DIR/home"
    unset INTERSPECT_PRIVATE_DB
    bash -c "$RST_BLK"$'\necho "FULLPATH=${FULLPATH:-}"\necho "COUNT=${OVERRIDE_COUNT:-}"'
) 2>/dev/null
[[ "$out" == *"FULLPATH=${REPO_A}/.claude/routing-overrides.json"* && "$out" == *"COUNT=2"* ]]
assert_ok "interspect-reset block reads CLAUDE_PROJECT_DIR when run separately" "$?"

out=$(
    cd "$EMPTY_CWD"
    export CLAUDE_PLUGIN_ROOT="$REPO_ROOT" HOME="$TEST_DIR/home"
    unset CLAUDE_PROJECT_DIR INTERSPECT_PRIVATE_DB
    bash -c "$RST_BLK"$'\necho "FULLPATH=${FULLPATH:-}"'
) 2>&1
[[ "$out" == "FULLPATH=" ]]
assert_ok "interspect-reset block does nothing without project root" "$?"

# 8i. interspect-correction.md Kernel Dual-Write block (separate block!)
CORR_IC_BLK=$(extract_bash_block "$REPO_ROOT/commands/interspect-correction.md" "ic interspect record")
IC_CORR_LOG="$TEST_DIR/ic-corr.log"
mkdir -p "$TEST_DIR/corr-bin"
cat > "$TEST_DIR/corr-bin/ic" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$IC_CORR_LOG"
exit 0
SH
chmod +x "$TEST_DIR/corr-bin/ic"
rm -f "$IC_CORR_LOG"
(
    cd "$REPO_B"
    export CLAUDE_PLUGIN_ROOT="$REPO_ROOT" CLAUDE_PROJECT_DIR="$REPO_A" HOME="$TEST_DIR/home"
    export IC_CORR_LOG="$IC_CORR_LOG" PATH="$TEST_DIR/corr-bin:$PATH"
    export AGENT_NAME="fd-safety" OVERRIDE_REASON="agent_wrong" CONTEXT="{}" CLAUDE_SESSION_ID="s1"
    unset INTERSPECT_PRIVATE_DB
    bash -c "$CORR_IC_BLK"
) >/dev/null 2>&1
grep -q -- "--project=${REPO_A}" "$IC_CORR_LOG"
assert_ok "interspect-correction kernel dual-write passes CLAUDE_PROJECT_DIR over CWD" "$?"
! grep -q -- "--project=${REPO_B}" "$IC_CORR_LOG"
assert_ok "interspect-correction kernel dual-write never passes CWD repo-b" "$?"

# 8j. calibrate-audit.md block refuses non-git CWD even with ancestor .clavain
AUD_BLK=$(extract_bash_block "$REPO_ROOT/commands/calibrate-audit.md" "calibrate-audit.py")
ANCESTOR_NONGIT="$TEST_DIR/ancestor-cal"
CHILD_NONGIT="$ANCESTOR_NONGIT/child"
mkdir -p "$ANCESTOR_NONGIT/.clavain/interspect" "$CHILD_NONGIT"
cat > "$ANCESTOR_NONGIT/.clavain/interspect/routing-calibration.json" <<'JSON'
{"schema_version":2,"agents":{}}
JSON
rc=0
out=$(
    cd "$CHILD_NONGIT"
    export CLAUDE_PLUGIN_ROOT="$REPO_ROOT" HOME="$TEST_DIR/home"
    unset CLAUDE_PROJECT_DIR INTERSPECT_PRIVATE_DB
    bash -c "$AUD_BLK" 2>&1
) || rc=$?
assert_fail "calibrate-audit command refuses non-git CWD with ancestor .clavain" "$rc"
[[ ! -e "$ANCESTOR_NONGIT/docs/research/interspect-audit" ]]
assert_ok "calibrate-audit command wrote no report into ancestor .clavain directory" "$?"

# 8i. No command markdown retains bare git rev-parse --show-toplevel
bad_cmds=$(grep -l 'git rev-parse --show-toplevel' "$REPO_ROOT"/commands/*.md 2>/dev/null || true)
assert_eq "no commands/*.md uses bare git rev-parse --show-toplevel" "$bad_cmds" ""

echo "=== 9. Session hook cross-repo isolation and private DB without root ==="
STUB_BIN="$TEST_DIR/stub-bin"
mkdir -p "$STUB_BIN"
IC_LOG="$TEST_DIR/ic-calls.log"
cat > "$STUB_BIN/ic" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$IC_LOG"
exit 1
SH
chmod +x "$STUB_BIN/ic"

# 9a. CLAUDE_PROJECT_DIR=repo-a, CWD=repo-b: session recorded in repo-a, ic gets --project=repo-a
rm -f "$IC_LOG"
rc=0
(
    cd "$REPO_B"
    export CLAUDE_PROJECT_DIR="$REPO_A"
    unset INTERSPECT_PRIVATE_DB
    export HOME="$TEST_DIR/home"
    export IC_LOG="$IC_LOG"
    export PATH="$STUB_BIN:$PATH"
    echo '{"session_id":"sess-hook-a"}' | bash "$REPO_ROOT/hooks/interspect-session.sh"
) >/dev/null 2>&1 || rc=$?
assert_ok "session hook succeeds with CLAUDE_PROJECT_DIR=repo-a and CWD=repo-b" "$rc"
HOOK_PROJ=$(sqlite3 "$DB_A" "SELECT project FROM sessions WHERE session_id='sess-hook-a';")
assert_eq "session hook records repo-a project" "$HOOK_PROJ" "repo-a"
grep -q -- "--project=${REPO_A}" "$IC_LOG"
assert_ok "session hook passes --project=repo-a to ic" "$?"
! grep -q -- "--project=${REPO_B}" "$IC_LOG"
assert_ok "session hook never passes CWD repo-b to ic" "$?"
# Wait briefly for any background subshells spawned by the hook before teardown
sleep 0.2

# 9b. INTERSPECT_PRIVATE_DB with no project root: never passes /nonexistent or records CWD
PRIV_DIR="$TEST_DIR/priv-state"
mkdir -p "$PRIV_DIR"
chmod 700 "$PRIV_DIR"
rm -f "$IC_LOG"
rc=0
(
    cd "$EMPTY_CWD"
    unset CLAUDE_PROJECT_DIR
    export INTERSPECT_PRIVATE_DB="$PRIV_DIR/interspect.db"
    export HOME="$TEST_DIR/home"
    export IC_LOG="$IC_LOG"
    export PATH="$STUB_BIN:$PATH"
    echo '{"session_id":"priv-no-root"}' | bash "$REPO_ROOT/hooks/interspect-session.sh"
) >/dev/null 2>&1 || rc=$?
assert_ok "session hook succeeds with INTERSPECT_PRIVATE_DB and no project root" "$rc"
if [[ -f "$PRIV_DIR/interspect.db" ]]; then
    PRIV_PROJ=$(sqlite3 "$PRIV_DIR/interspect.db" "SELECT project FROM sessions WHERE session_id='priv-no-root';")
    assert_eq "session hook records empty project (never CWD) when no project root exists" "$PRIV_PROJ" ""
fi
if [[ -f "$IC_LOG" ]]; then
    ! grep -q -- '--project=/nonexistent' "$IC_LOG"
    assert_ok "session hook never passes --project=/nonexistent to ic" "$?"
else
    assert_ok "session hook skipped ic run current without project root" 0
fi

echo "─────────────────────────"
echo "PASS: $PASS  FAIL: $FAIL"
echo "─────────────────────────"
[[ $FAIL -eq 0 ]]
