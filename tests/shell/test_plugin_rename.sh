#!/usr/bin/env bash
# The interflux plugin was renamed to pollard. Evidence written under either
# name, with or without the review: segment, must count towards one agent.
set -eo pipefail

TEST_DIR=$(mktemp -d)
trap 'rm -rf "$TEST_DIR"' EXIT
export CLAUDE_PROJECT_DIR="$TEST_DIR" INTERSPECT_QUARANTINE_HOURS=0
mkdir -p "$TEST_DIR/.clavain/interspect" "$TEST_DIR/.claude"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
source "$SCRIPT_DIR/hooks/lib-interspect.sh"

FAIL=0
assert_eq() {
    if [[ "$2" == "$3" ]]; then echo "  PASS: $1"; else echo "  FAIL: $1 (got '$2', expected '$3')"; FAIL=1; fi
}

_interspect_ensure_db
DB=$(_interspect_db_path)
FORMS=("" pollard: pollard:review: interflux: interflux:review:)

for form in "${FORMS[@]}"; do
    assert_eq "normalize '${form}fd-safety'" "$(_interspect_normalize_agent_name "${form}fd-safety")" fd-safety
done
assert_eq "only one prefix is stripped" "$(_interspect_normalize_agent_name pollard:interflux:fd-x)" interflux:fd-x

seq=0
add() { # source reason; written directly so the stored name is exactly the given one
    seq=$((seq + 1))
    sqlite3 "$DB" "INSERT INTO evidence (ts, session_id, seq, source, event, override_reason, context, project, source_kind)
        VALUES ('2026-01-01T00:00:0${seq}Z', 'sess-${seq}', ${seq}, '$1', 'override', '$2', '{}', 'p${seq}', 'agent');"
}

for form in "${FORMS[@]}"; do add "${form}fd-safety" agent_wrong; done
row=$(_interspect_get_classified_patterns | awk -F'|' '$1 ~ /fd-safety/ {print $1 "|" $4}')
assert_eq "all five forms merge into one pattern" "$row" "fd-safety|5"
assert_eq "wrong under every name: eligible" "$(_interspect_is_routing_eligible fd-safety || true)" eligible

# One old "wrong" and one correct result under each new form: 33%, so not eligible.
# Ignoring the new names would read 100% and wrongly exclude the agent.
add interflux:fd-quality agent_wrong
add pollard:fd-quality deprioritized
add pollard:review:fd-quality deprioritized
case "$(_interspect_is_routing_eligible fd-quality || true)" in
    "not_eligible:agent_wrong_pct=33%"*) assert_eq "new names count in the total" ok ok ;;
    *) assert_eq "new names count in the total" "$(_interspect_is_routing_eligible fd-quality || true)" "not_eligible:agent_wrong_pct=33%..." ;;
esac

exit "$FAIL"
