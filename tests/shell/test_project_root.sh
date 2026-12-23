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

# Kernel checks use the installed ic, always on a disposable database (--db).
# Left to itself, ic would use a database in a folder above the current one.
HAVE_IC=0
if command -v ic >/dev/null 2>&1; then
    HAVE_IC=1
else
    echo "SKIP: every check that needs a kernel database, because ic is not installed"
fi

kernel() {
    local project="$1"
    shift
    (cd -- "$project" && ic --db=.clavain/intercore.db "$@")
}

kernel_init() {
    [[ -f "$1/.clavain/intercore.db" ]] && return 0
    mkdir -p "$1/.clavain"
    kernel "$1" init >/dev/null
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

echo "=== 7. Git metadata & project identity come from selected root, never CWD ==="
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

echo "=== 8. Command markdown shell blocks run separately and honor project root ==="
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
if (( HAVE_IC )); then
    kernel_init "$REPO_A"; kernel_init "$REPO_B"
    (
        cd "$REPO_B"
        export CLAUDE_PLUGIN_ROOT="$REPO_ROOT" CLAUDE_PROJECT_DIR="$REPO_A" HOME="$TEST_DIR/home"
        export AGENT_NAME="fd-safety" OVERRIDE_REASON="agent_wrong" CONTEXT="{}" CLAUDE_SESSION_ID="s1"
        unset INTERSPECT_PRIVATE_DB
        bash -c "$CORR_IC_BLK"
    ) >/dev/null 2>&1
    assert_eq "interspect-correction kernel dual-write goes to repo-a's kernel" "$(kernel "$REPO_A" interspect query | grep -c fd-safety)" "1"
    assert_eq "interspect-correction kernel dual-write leaves repo-b's kernel alone" "$(kernel "$REPO_B" interspect query | grep -c fd-safety)" "0"

    kernel "$REPO_B" interspect record --agent=only-in-b --type=correction >/dev/null 2>&1
    QUERY_BLK=$(extract_bash_block "$REPO_ROOT/commands/interspect.md" "interspect query --limit")
    out=$(
        cd "$REPO_B"
        export CLAUDE_PROJECT_DIR="$REPO_A" HOME="$TEST_DIR/home"
        unset INTERSPECT_PRIVATE_DB
        source "$REPO_ROOT/hooks/lib-interspect.sh"
        eval "$QUERY_BLK" >/dev/null 2>&1
        printf '%s' "${KERNEL_EVENTS:-}"
    )
    [[ "$out" == *fd-safety* && "$out" != *only-in-b* ]]
    assert_ok "interspect command reads repo-a's kernel events, not repo-b's" "$?"
fi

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
# 9a. CLAUDE_PROJECT_DIR=repo-a, CWD=repo-b: session recorded in repo-a
rc=0
(
    cd "$REPO_B"
    export CLAUDE_PROJECT_DIR="$REPO_A" HOME="$TEST_DIR/home"
    unset INTERSPECT_PRIVATE_DB
    echo '{"session_id":"sess-hook-a"}' | bash "$REPO_ROOT/hooks/interspect-session.sh"
) >/dev/null 2>&1 || rc=$?
assert_ok "session hook succeeds with CLAUDE_PROJECT_DIR=repo-a and CWD=repo-b" "$rc"
HOOK_PROJ=$(sqlite3 -cmd ".timeout 10000" "$DB_A" "SELECT project FROM sessions WHERE session_id='sess-hook-a';")
assert_eq "session hook records repo-a project" "$HOOK_PROJ" "repo-a"
# Wait briefly for any background subshells spawned by the hook before teardown
sleep 0.2

# 9b. INTERSPECT_PRIVATE_DB with no project root: never passes /nonexistent or records CWD
PRIV_DIR="$TEST_DIR/priv-state"
mkdir -p "$PRIV_DIR"
chmod 700 "$PRIV_DIR"
rc=0
(
    cd "$EMPTY_CWD"
    unset CLAUDE_PROJECT_DIR
    export INTERSPECT_PRIVATE_DB="$PRIV_DIR/interspect.db"
    export HOME="$TEST_DIR/home"
    echo '{"session_id":"priv-no-root"}' | bash "$REPO_ROOT/hooks/interspect-session.sh"
) >/dev/null 2>&1 || rc=$?
assert_ok "session hook succeeds with INTERSPECT_PRIVATE_DB and no project root" "$rc"
if [[ -f "$PRIV_DIR/interspect.db" ]]; then
    PRIV_PROJ=$(sqlite3 -cmd ".timeout 10000" "$PRIV_DIR/interspect.db" "SELECT project FROM sessions WHERE session_id='priv-no-root';")
    assert_eq "session hook records empty project (never CWD) when no project root exists" "$PRIV_PROJ" ""
fi
make_repo() {
    git init -q -b main "$1"
    printf '%s\n' "$2" > "$1/file.txt"
    git -C "$1" add file.txt
    git -C "$1" -c user.name=Test -c user.email=test@example.com commit -qm "$2"
}

# Reads evidence that the hook's background collectors may be writing.
read_db() { sqlite3 -cmd ".timeout 10000" "$1" "$2"; }

# Runs the session hook from folder $1 with CLAUDE_PROJECT_DIR=$2 ("" = unset).
# Extra VAR=value arguments go into its environment. Keeps stderr in $HOOK_ERR.
HOOK_ERR="$TEST_DIR/hook.err"
session_hook() {
    local cwd="$1" project="$2" sid="$3"
    shift 3
    (
        cd -- "$cwd"
        unset CLAUDE_PROJECT_DIR INTERSPECT_PRIVATE_DB
        [[ -z "$project" ]] || export CLAUDE_PROJECT_DIR="$project"
        printf '{"session_id":"%s"}' "$sid" |
            env HOME="$TEST_DIR/home" INTERLAB_MUTATIONS_DB="$TEST_DIR/none.db" "$@" \
                bash "$REPO_ROOT/hooks/interspect-session.sh"
    ) >/dev/null 2>"$HOOK_ERR"
}

echo "=== 10. Inherited Git variables never redirect the project ==="
GA="$TEST_DIR/git-a"; GB="$TEST_DIR/git-b"
make_repo "$GA" a; make_repo "$GB" b
GA_SHA=$(git -C "$GA" rev-parse --short HEAD)
git -C "$GA" worktree add -q "$TEST_DIR/git-a-linked" -b linked
for vars in "GIT_DIR=$GB/.git GIT_WORK_TREE=$GB" "GIT_DIR=$GB/.git" "GIT_WORK_TREE=$GB" \
    "GIT_COMMON_DIR=$GB/.git" "GIT_OBJECT_DIRECTORY=$GB/.git/objects" "GIT_DIR=/nonexistent"; do
    for where in "$GA" "$TEST_DIR/git-a-linked"; do
        # shellcheck disable=SC2086
        got=$(
            cd "$where"
            unset CLAUDE_PROJECT_DIR INTERSPECT_PRIVATE_DB
            source "$REPO_ROOT/hooks/lib-interspect.sh"
            export $vars
            printf '%s ' "$(_interspect_project_root)" "$(_interspect_project_commit_short)"
            cd "$GB"
            export CLAUDE_PROJECT_DIR="$where"
            printf '%s ' "$(_interspect_project_name)" "$(_interspect_project_commit_short)"
        )
        assert_eq "${where##*/} stays selected with ${vars//$TEST_DIR/}" "$got" "$where $GA_SHA ${where##*/} $GA_SHA "
    done
done

rc=0
(
    cd "$GB"
    export CLAUDE_PROJECT_DIR="$GA" HOME="$TEST_DIR/home" GIT_DIR="$GB/.git" GIT_WORK_TREE="$GB"
    unset INTERSPECT_PRIVATE_DB
    source "$REPO_ROOT/hooks/lib-interspect.sh"
    _interspect_ensure_db
    _interspect_insert_evidence "git-env" "fd-safety" "agent_dispatch" "" '{}' "interspect-evidence" "" "" "" "agent"
) >/dev/null 2>&1 || rc=$?
assert_ok "evidence insert works with GIT_DIR and GIT_WORK_TREE from another project" "$rc"
assert_eq "evidence stores the selected project's name and commit" \
    "$(sqlite3 "$GA/.clavain/interspect/interspect.db" "SELECT project || ' ' || source_version FROM evidence WHERE session_id='git-env';")" "git-a $GA_SHA"

INDEX_B=$(cksum < "$GB/.git/index")
(
    source "$REPO_ROOT/hooks/lib-interspect.sh"
    export GIT_INDEX_FILE="$GB/.git/index"
    echo change > "$GA/file.txt"
    _interspect_git -C "$GA" add file.txt
)
assert_eq "git add leaves the index named by GIT_INDEX_FILE alone" "$(cksum < "$GB/.git/index")" "$INDEX_B"
assert_eq "git add stages in the selected project" "$(git -C "$GA" diff --cached --name-only)" "file.txt"

rc=0
(
    cd "$GA"
    unset CLAUDE_PROJECT_DIR
    source "$REPO_ROOT/hooks/lib-interspect.sh"
    git() { [[ "$*" != *--local-env-vars* ]] && command git "$@"; }
    _interspect_project_root
) >/dev/null 2>&1 || rc=$?
assert_fail "project root is refused when Git cannot list its variables" "$rc"

echo "=== 11. Project folder names are kept exactly, or refused ==="
mkdir -p "$TEST_DIR/names"
for name in "x" "x " "x  " $'x\t' $'x\r' " x" "x..y"; do
    git init -q "$TEST_DIR/names/$name"
done
for name in "x " "x  " $'x\t' $'x\r' " x" "x..y"; do
    got=$(
        cd "$TEST_DIR/names/$name"
        unset CLAUDE_PROJECT_DIR
        source "$REPO_ROOT/hooks/lib-interspect.sh"
        _interspect_project_root
    )
    assert_eq "$(printf 'shell keeps folder name %q' "$name")" "$got" "$TEST_DIR/names/$name"
done
git init -q "$TEST_DIR/names/"$'x\n'
for project in "" "$TEST_DIR/names/"$'x\n' "names/x"; do
    rc=0
    got=$(
        cd "$TEST_DIR/names/"$'x\n'
        export CLAUDE_PROJECT_DIR="$project"
        [[ "$project" != names/x ]] || cd "$TEST_DIR"
        source "$REPO_ROOT/hooks/lib-interspect.sh"
        _interspect_project_root
    ) || rc=$?
    assert_fail "$(printf 'shell refuses newline or relative root (CLAUDE_PROJECT_DIR=%q)' "${project##*/names/}")" "$rc"
    assert_eq "refused root prints nothing" "$got" ""
done

# The kernel follows a link before "..", while a plain `cd` drops the link's name.
# For B/link/.. (link -> A/sub) the first gives A and the second gives B.
DA="$TEST_DIR/dots-a"; DB_="$TEST_DIR/dots-b"
make_repo "$DA" a; make_repo "$DB_" b
mkdir -p "$DA/sub"; ln -s "$DA/sub" "$DB_/link"
root_of() {
    (
        cd "$DB_"
        export CLAUDE_PROJECT_DIR="$1"
        source "$REPO_ROOT/hooks/lib-interspect.sh"
        _interspect_project_root && _interspect_project_name
    )
}
py_root_of() {
    (cd "$DB_" && CLAUDE_PROJECT_DIR="$1" PYTHONPATH="$REPO_ROOT/scripts" \
        python3 -c 'import project_root; print(project_root.resolve_project_root())' 2>/dev/null)
}
assert_eq "a link followed by .. gives the folder that files are read from" "$(root_of "$DB_/link/..")" "$DA"$'\n'"dots-a"
assert_eq "Python gives the same folder" "$(py_root_of "$DB_/link/..")" "$DA"
ln -s /tmp "$DB_/tmp-link"
mkdir -p "$TEST_DIR/dots-x"
for project in "$DB_/tmp-link/." "$DB_/missing/.."; do
    rc=0; root_of "$project" >/dev/null || rc=$?
    assert_fail "shell refuses ${project##*/dots-b/}" "$rc"
    rc=0; py_root_of "$project" >/dev/null || rc=$?
    assert_fail "Python refuses ${project##*/dots-b/}" "$rc"
done

echo "=== 11b. Session end calibrates only the selected project ==="
mkdir -p "$TEST_DIR/fake-bin"
cat > "$TEST_DIR/fake-bin/clavain-cli" <<'SH'
#!/usr/bin/env bash
printf '%s|%s\n' "${CLAVAIN_DIR-unset}" "$*" >> "$CALIBRATE_LOG"
SH
chmod +x "$TEST_DIR/fake-bin/clavain-cli"
export CALIBRATE_LOG="$TEST_DIR/calibrate.log"
calibrate() {
    : > "$CALIBRATE_LOG"
    (
        cd "$1"
        unset INTERSPECT_PRIVATE_DB CLAUDE_PROJECT_DIR
        [[ -z "$2" ]] || export CLAUDE_PROJECT_DIR="$2"
        [[ -z "${3:-}" ]] || export INTERSPECT_PRIVATE_DB="$3"
        export CLAVAIN_DIR="$DB_/.clavain" HOME="$TEST_DIR/home" PATH="$TEST_DIR/fake-bin:$PATH"
        source "$REPO_ROOT/hooks/lib-interspect.sh"
        _interspect_auto_calibrate
    ) >/dev/null 2>&1
    cat "$CALIBRATE_LOG"
}
assert_eq "calibration reads and writes the selected project, not an inherited CLAVAIN_DIR" \
    "$(calibrate "$DB_" "$DA")" "$DA/.clavain|interspect-calibrate-thresholds --window-days=30"
mkdir -p "$TEST_DIR/no-project"
assert_eq "without a project nothing is calibrated" "$(calibrate "$TEST_DIR/no-project" "")" ""
assert_eq "a private database is not calibrated" "$(calibrate "$DB_" "$DA" "$TEST_DIR/private.db")" ""

if (( HAVE_IC )); then
    echo "=== 12. The session hook uses only the selected project's kernel ==="
    CURSOR=interspect-consumer
    REVIEW_CURSOR=interspect-disagreement-review-cursor

    # One phase event and one review event, both naming the project.
    kernel_project() {
        [[ -d "$1/.git" ]] || make_repo "$1" "$2"
        kernel_init "$1"
        local run
        run=$(kernel "$1" run create --project="$1" --goal="$2")
        kernel "$1" run advance "$run" >/dev/null 2>&1
        kernel "$1" events emit --source=review --type=disagreement_resolved \
            --context='{"finding_id":"'"$2"'","agents":{"fd-safety":"high","fd-quality":"low"},"resolution":"discarded","dismissal_reason":"agent_wrong","chosen_severity":"low","impact":"decision_changed"}' >/dev/null
        printf '%s\n' "$run"
    }
    evidence() { read_db "$1/.clavain/interspect/interspect.db" "SELECT COUNT(*) FROM evidence WHERE $2;"; }
    cursors() { kernel "$1" events cursor list; kernel "$1" state get "$REVIEW_CURSOR" global 2>/dev/null; }

    KA="$TEST_DIR/kern-a"; KB="$TEST_DIR/kern-b"
    RUN_A=$(kernel_project "$KA" find-a); RUN_B=$(kernel_project "$KB" find-b)
    [[ -n "$RUN_A" && -n "$RUN_B" ]]
    assert_ok "disposable kernels hold one run each" "$?"

    rc=0; session_hook "$KB" "$KA" k1 || rc=$?
    assert_ok "hook selecting A from B exits 0" "$rc"
    assert_eq "A gets its own phase event" "$(evidence "$KA" "source='kernel-phase' AND context LIKE '%$RUN_A%'")" "1"
    assert_eq "A gets its own review event" "$(evidence "$KA" "source='kernel-review' AND context LIKE '%find-a%'")" "1"
    assert_eq "A gets nothing from B's kernel" "$(evidence "$KA" "context LIKE '%$RUN_B%' OR context LIKE '%find-b%'")" "0"
    assert_eq "A's session is linked to A's run" "$(read_db "$KA/.clavain/interspect/interspect.db" "SELECT run_id FROM sessions WHERE session_id='k1';")" "$RUN_A"
    [[ "$(cursors "$KA")" == *"$CURSOR"*'"phase":1'* ]]
    assert_ok "A's cursor is registered and advanced" "$?"
    assert_eq "A's review cursor advanced" "$(kernel "$KA" state get "$REVIEW_CURSOR" global)" "1"
    assert_eq "B's kernel has no interspect cursor" "$(cursors "$KB")" ""

    before=$(evidence "$KA" 1=1)
    session_hook "$KB" "$KA" k2 "GIT_DIR=$KB/.git" "GIT_WORK_TREE=$KB"
    assert_eq "a second session ingests nothing twice, even with B's Git variables" "$(evidence "$KA" 1=1)" "$before"
    assert_eq "B's kernel still has no interspect cursor" "$(cursors "$KB")" ""

    mkdir -p "$KB/sub/dir"
    session_hook "$KB/sub/dir" "" k3
    assert_eq "from a subfolder, the project's own kernel is read" "$(evidence "$KB" "context LIKE '%$RUN_B%'")" "1"
    assert_eq "from a subfolder, nothing comes from A" "$(evidence "$KB" "context LIKE '%$RUN_A%'")" "0"

    KC="$TEST_DIR/kern-c"; make_repo "$KC" c
    kernel "$KB" run advance "$RUN_B" >/dev/null 2>&1
    before=$(cursors "$KB")
    rc=0; session_hook "$KB" "$KC" k4 || rc=$?
    assert_ok "hook exits 0 when the selected project has no kernel database" "$rc"
    assert_eq "no kernel database means no kernel evidence" "$(evidence "$KC" 1=1)" "0"
    assert_eq "B's cursors do not move for that session" "$(cursors "$KB")" "$before"
    [[ ! -e "$KC/.clavain/intercore.db" ]]
    assert_ok "the hook creates no kernel database" "$?"
    assert_eq "the hook stays silent" "$(cat "$HOOK_ERR")" ""
    STATUS_ERR=$(
        cd "$KB"
        export CLAUDE_PROJECT_DIR="$KC" HOME="$TEST_DIR/home"
        unset INTERSPECT_PRIVATE_DB INTERCORE_DB
        source "$REPO_ROOT/hooks/lib-interspect.sh"
        _interspect_ensure_db
        DB=$(_interspect_db_path)
        eval "$(extract_bash_block "$REPO_ROOT/commands/interspect-status.md" "SIGNED_RECEIPTS=")" 2>&1 >/dev/null
    )
    [[ "$STATUS_ERR" == *"kernel evidence skipped: the selected project has no .clavain/intercore.db"* ]]
    assert_ok "interspect-status says why the kernel was skipped" "$?"

    PARENT="$TEST_DIR/kern-parent"; kernel_project "$PARENT" find-parent >/dev/null
    make_repo "$PARENT/child" child
    session_hook "$PARENT/child" "" k5
    assert_eq "a kernel in a folder above the project is not read" "$(evidence "$PARENT/child" 1=1)" "0"
    assert_eq "a kernel in a folder above the project gets no cursor" "$(cursors "$PARENT")" ""

    mkdir -p "$PARENT/plain" "$TEST_DIR/priv-kern"
    chmod 700 "$TEST_DIR/priv-kern"
    session_hook "$PARENT/plain" "" k6 "GIT_CEILING_DIRECTORIES=$PARENT" "INTERSPECT_PRIVATE_DB=$TEST_DIR/priv-kern/interspect.db"
    assert_eq "a private database without a project reads no kernel" "$(read_db "$TEST_DIR/priv-kern/interspect.db" "SELECT COUNT(*) FROM evidence;")" "0"
    assert_eq "a private database without a project registers no cursor" "$(cursors "$PARENT")" ""

    SPACE="$TEST_DIR/kern-a "
    RUN_S=$(kernel_project "$SPACE" find-space)
    session_hook "$KA" "$SPACE" k7
    assert_eq "a folder name ending in a space gets its own events" "$(evidence "$SPACE" "context LIKE '%$RUN_S%'")" "1"
    assert_eq "a folder name ending in a space gets none of its neighbour's" "$(evidence "$SPACE" "context LIKE '%$RUN_A%'")" "0"

    KD="$TEST_DIR/kern-d"; make_repo "$KD" d; mkdir -p "$KD/.clavain"
    echo "not a database" > "$KD/.clavain/intercore.db"
    rc=0; session_hook "$KB" "$KD" k8 || rc=$?
    assert_ok "hook exits 0 when the kernel database is unreadable" "$rc"
    assert_eq "an unreadable kernel gives no evidence" "$(evidence "$KD" 1=1)" "0"
    assert_eq "an unreadable kernel file is left as it was" "$(cat "$KD/.clavain/intercore.db")" "not a database"

    # What /interspect:interspect-status prints about the kernel, and its receipt count.
    status_err() {
        (
            cd "$KB"
            export CLAUDE_PROJECT_DIR="$1" HOME="$TEST_DIR/home" INTERCORE_DB="${2:-}"
            unset INTERSPECT_PRIVATE_DB
            source "$REPO_ROOT/hooks/lib-interspect.sh"
            _interspect_ensure_db
            DB=$(_interspect_db_path)
            eval "$(extract_bash_block "$REPO_ROOT/commands/interspect-status.md" "SIGNED_RECEIPTS=")" >/dev/null
            printf 'receipts=%s\n' "$SIGNED_RECEIPTS" >&2
        ) 2>&1 >/dev/null
    }

    session_hook "$KB" "$DB_/link/.." k-dots
    assert_eq "a root through a link and .. never uses the kernel beside the link" "$(cursors "$DB_" 2>/dev/null)" ""
    RUN_DA=$(kernel_project "$DA" find-da); RUN_DB=$(kernel_project "$DB_" find-db)
    session_hook "$DB_" "$DB_/link/.." k-dots2
    assert_eq "that root gets its own kernel events" "$(evidence "$DA" "context LIKE '%$RUN_DA%'")" "1"
    assert_eq "that root gets none of the other project's" "$(evidence "$DA" "context LIKE '%$RUN_DB%' OR context LIKE '%find-db%'")" "0"
    assert_eq "the other project's cursors do not move" "$(cursors "$DB_")" ""

    # A kernel reached through a link belongs to another project.
    KL="$TEST_DIR/kern-link"; KM="$TEST_DIR/kern-linked-dir"
    make_repo "$KL" l; make_repo "$KM" m
    mkdir -p "$KL/.clavain"; ln -s "$DB_/.clavain/intercore.db" "$KL/.clavain/intercore.db"
    ln -s "$DB_/.clavain" "$KM/.clavain"
    for project in "$KL" "$KM"; do
        session_hook "$project" "$project" k-link
        assert_eq "no cursor is set through ${project##*/}" "$(cursors "$DB_")" ""
        if [[ "$project" == "$KM" ]]; then
            # The whole folder is linked: no evidence database may be made in it.
            got=$(find "$DB_/.clavain/" -name interspect | wc -l)
        else
            got=$(evidence "$project" "context LIKE '%$RUN_DB%' OR context LIKE '%find-db%'")
        fi
        assert_eq "no event is read through ${project##*/}" "$got" "0"
        [[ "$(status_err "$project")" == *"kernel evidence skipped"*"symbolic link"* ]]
        assert_ok "interspect-status says the kernel is linked (${project##*/})" "$?"
    done

    # Receipts are counted in the project's own kernel, whatever INTERCORE_DB says.
    RECEIPT_COLUMNS=$(sqlite3 "$KB/.clavain/intercore.db" "SELECT COUNT(*) FROM pragma_table_info('action_receipts');")
    if [[ "$RECEIPT_COLUMNS" == 0 ]]; then
        sqlite3 "$KB/.clavain/intercore.db" "CREATE TABLE action_receipts (agent_id TEXT);"
        sqlite3 "$KB/.clavain/intercore.db" "INSERT INTO action_receipts VALUES ('sylveste://agent/interspect');"
        FOREIGN="$KB/.clavain/intercore.db"
    else
        FOREIGN="$TEST_DIR/receipts.db"
        sqlite3 "$FOREIGN" "CREATE TABLE action_receipts (agent_id TEXT); INSERT INTO action_receipts VALUES ('sylveste://agent/interspect');"
    fi
    [[ "$(status_err "$KA" "$FOREIGN")" == *"receipts=0"* ]]
    assert_ok "receipts from another kernel are not counted" "$?"
    [[ "$(status_err "$KL" "$FOREIGN")" == *"receipts=unavailable ("*"symbolic link"* ]]
    assert_ok "receipts are not counted through a linked kernel" "$?"

    [[ "$(status_err "$KA")" != *"paused"* ]]
    assert_ok "interspect-status reports no pause for healthy cursors" "$?"

    # A position that ic cannot read makes it start again from 0, which repeats rows.
    KDB="$KA/.clavain/intercore.db"
    set_event_cursor() { sqlite3 "$KDB" "UPDATE state SET payload='$1' WHERE scope_id='$CURSOR';"; }
    get_event_cursor() { sqlite3 "$KDB" "SELECT payload FROM state WHERE scope_id='$CURSOR';"; }
    GOOD_CURSOR=$(get_event_cursor)
    before=$(evidence "$KA" "source LIKE 'kernel-%'")
    n=0
    for bad in 'garbage' '[]' 'null' '{}' '{"phase":0}' '{"phase":1,"dispatch":"oops"}' '{"phase":0.5,"dispatch":0}' \
        '{"phase":1.0,"dispatch":0}' '{"phase":-1,"dispatch":0}' '{"phase":1,"dispatch":true}' \
        '{"phase":1,"dispatch":null}' '{"phase":9223372036854775808,"dispatch":0}' \
        '{"phase":1,"dispatch":0,"review":"x"}' '{"phase":1,"PHASE":-1,"dispatch":0}' \
        '{"phase":1,"phase":"x","phase":1,"dispatch":0}' '{"phase":1,"dispatch":0,"other":NaN}' \
        $'{"phase":1,\n"dispatch":"x"}'; do
        set_event_cursor "$bad"
        session_hook "$KA" "$KA" "k-bad$((++n))"
        assert_eq "position $bad ingests nothing again" "$(evidence "$KA" "source LIKE 'kernel-%'")" "$before"
        assert_eq "position $bad is kept" "$(get_event_cursor)" "$bad"
    done
    [[ "$(status_err "$KA")" == *"kernel events paused"*"$CURSOR"* ]]
    assert_ok "interspect-status says that event reading is paused" "$?"
    assert_eq "interspect-status leaves the position alone" "$(get_event_cursor)" "$bad"

    # Review events and interlab results are read after the event stream, so they wait too.
    emit_review() {
        kernel "$KA" events emit --source=review --type=disagreement_resolved \
            --context='{"finding_id":"'"$1"'","agents":{"fd-safety":"high","fd-quality":"low"},"resolution":"discarded","dismissal_reason":"agent_wrong","chosen_severity":"low","impact":"decision_changed"}' >/dev/null
    }
    MUT="$TEST_DIR/mutations.db"
    sqlite3 "$MUT" "CREATE TABLE mutations (id INTEGER PRIMARY KEY, task_type TEXT, hypothesis TEXT, quality_signal REAL, campaign_id TEXT, created_at TEXT, is_new_best INTEGER);
        INSERT INTO mutations VALUES (1,'speed','h1',0.5,'c','2026-01-01',1);"
    emit_review find-late
    session_hook "$KA" "$KA" k-indep "INTERLAB_MUTATIONS_DB=$MUT"
    assert_eq "review events wait while the event position is unreadable" "$(evidence "$KA" "context LIKE '%find-late%'")" "0"
    assert_eq "interlab results wait while the event position is unreadable" "$(evidence "$KA" "source='interlab:speed'")" "0"

    set_event_cursor "$GOOD_CURSOR"
    session_hook "$KA" "$KA" k-drain "INTERLAB_MUTATIONS_DB=$MUT"
    assert_eq "a waiting review event is stored once for its agent" "$(evidence "$KA" "source_table='review_events' AND context LIKE '%find-late%'")" "1"
    assert_eq "a waiting interlab result is stored" "$(evidence "$KA" "source='interlab:speed'")" "1"
    sqlite3 "$MUT" "INSERT INTO mutations VALUES (2,'speed','h2',0.6,'c','2026-01-02',1);"
    # A review event also appears in the event stream, so count only its per-agent row.
    emit_review find-later
    session_hook "$KA" "$KA" k-review "INTERLAB_MUTATIONS_DB=$MUT"
    assert_eq "the next interlab result is stored with the next event" "$(evidence "$KA" "source='interlab:speed'")" "2"
    assert_eq "a review event is stored once for its agent" "$(evidence "$KA" "source_table='review_events' AND context LIKE '%find-later%'")" "1"

    # Cursors written before a kernel gained a new event source lack its field.
    set_event_cursor "$(jq -c '{phase,dispatch}' <<< "$GOOD_CURSOR")"
    before=$(evidence "$KA" 1=1)
    session_hook "$KA" "$KA" k-old
    [[ "$(status_err "$KA")" != *"paused"* ]]
    assert_ok "a position from an older kernel is accepted" "$?"

    for key in "$REVIEW_CURSOR" interspect-interlab-mutation-cursor; do
        saved=$(sqlite3 "$KDB" "SELECT payload FROM state WHERE key='$key';")
        sqlite3 "$KDB" "UPDATE state SET payload='\"oops\"' WHERE key='$key';"
        [[ "$(status_err "$KA")" == *"paused"*"$key"* ]]
        assert_ok "interspect-status names the unreadable $key" "$?"
        sqlite3 "$KDB" "UPDATE state SET payload='$saved' WHERE key='$key';"
    done

    before=$(evidence "$KA" 1=1)
    sqlite3 "$KA/.clavain/intercore.db" "ALTER TABLE state RENAME TO state_gone;"
    session_hook "$KA" "$KA" k10
    assert_eq "unreadable cursors ingest nothing again" "$(evidence "$KA" 1=1)" "$before"
fi

echo "─────────────────────────"
echo "PASS: $PASS  FAIL: $FAIL"
echo "─────────────────────────"
[[ $FAIL -eq 0 ]]
