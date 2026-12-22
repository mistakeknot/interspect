#!/usr/bin/env bash
# Regression test for _interspect_db_path / _interspect_ensure_db CWD & temp-root guards.
# Verifies that running from /tmp, /var/tmp, or a non-git CWD refuses to write into CWD.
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

echo "=== 2. CLAUDE_PROJECT_DIR=/tmp and /var/tmp must be refused ==="
for badroot in /tmp /var/tmp /; do
    rc=0
    (
        cd "$TEST_DIR"
        export CLAUDE_PROJECT_DIR="$badroot"
        unset INTERSPECT_PRIVATE_DB
        source "$REPO_ROOT/hooks/lib-interspect.sh"
        _interspect_db_path >/dev/null 2>&1
    ) || rc=$?
    assert_fail "CLAUDE_PROJECT_DIR=$badroot is rejected" "$rc"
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

echo "─────────────────────────"
echo "PASS: $PASS  FAIL: $FAIL"
echo "─────────────────────────"
[[ $FAIL -eq 0 ]]
