#!/usr/bin/env bash
# Tests: interlab -> interspect mutation feedback loop.
#
# Verifies:
#   1. interspect-interlab-mutation hook_id is allowlisted
#   2. _interspect_consume_interlab_mutations ingests is_new_best mutations as
#      pattern-kind evidence (source=interlab:<task_type>, event=mutation_best)
#   3. Non-winning mutations (is_new_best=0) are NOT ingested
#   4. The cursor advances and the consumer is idempotent (re-run adds nothing)
#   5. A missing mutations.db is a clean no-op (exit 0, no error)
#   6. The ingested evidence is picked up by the pattern classifier (loop closed)

set -eo pipefail

TEST_DIR=$(mktemp -d)
trap 'rm -rf "$TEST_DIR"' EXIT
export CLAUDE_PROJECT_DIR="$TEST_DIR"
mkdir -p "$TEST_DIR/.clavain/interspect"
mkdir -p "$TEST_DIR/.claude"

# Point the consumer at a synthetic interlab mutation store (not the real one).
export INTERLAB_MUTATIONS_DB="$TEST_DIR/mutations.db"
# Quarantine off so ingested rows are immediately visible to the classifier.
export INTERSPECT_QUARANTINE_HOURS=0

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
source "$SCRIPT_DIR/hooks/lib-interspect.sh"
_interspect_ensure_db
DB=$(_interspect_db_path)

PASS=0
FAIL=0
assert_eq() {
    local desc="$1" got="$2" expected="$3"
    if [[ "$got" == "$expected" ]]; then
        echo "  PASS: $desc"; ((PASS++)) || true
    else
        echo "  FAIL: $desc (got '$got', expected '$expected')"; ((FAIL++)) || true
    fi
}
assert_contains() {
    local desc="$1" haystack="$2" needle="$3"
    if [[ "$haystack" == *"$needle"* ]]; then
        echo "  PASS: $desc"; ((PASS++)) || true
    else
        echo "  FAIL: $desc (no match for '$needle' in '$haystack')"; ((FAIL++)) || true
    fi
}

# `ic` is required for cursor persistence; skip gracefully if absent.
if ! command -v ic &>/dev/null; then
    echo "SKIP: ic not available — cursor persistence cannot be tested"
    exit 0
fi
CURSOR_KEY="interspect-interlab-mutation-cursor"
# The cursor lives in this test project's own disposable kernel database. --db
# keeps ic from finding a database in a folder above it.
kernel() { (cd "$TEST_DIR" && ic --db=.clavain/intercore.db "$@"); }
mkdir -p "$TEST_DIR/.clavain"
kernel init >/dev/null

echo "=== Allowlist ==="
if _interspect_validate_hook_id "interspect-interlab-mutation"; then
    echo "  PASS: interspect-interlab-mutation hook_id allowlisted"; ((PASS++)) || true
else
    echo "  FAIL: interspect-interlab-mutation hook_id not allowlisted"; ((FAIL++)) || true
fi

echo ""
echo "=== Missing mutations.db is a clean no-op ==="
rm -f "$INTERLAB_MUTATIONS_DB"
if _interspect_consume_interlab_mutations "sess-nodb"; then
    echo "  PASS: missing db returns 0"; ((PASS++)) || true
else
    echo "  FAIL: missing db returned non-zero"; ((FAIL++)) || true
fi
NODB_ROWS=$(sqlite3 "$DB" "SELECT COUNT(*) FROM evidence WHERE source LIKE 'interlab:%';")
assert_eq "no evidence ingested when db absent" "$NODB_ROWS" "0"

echo ""
echo "=== Build a synthetic interlab mutation store ==="
sqlite3 "$INTERLAB_MUTATIONS_DB" <<'SQL'
CREATE TABLE mutations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL DEFAULT '',
    campaign_id TEXT NOT NULL DEFAULT '',
    task_type TEXT NOT NULL,
    hypothesis TEXT NOT NULL,
    quality_signal REAL NOT NULL,
    is_new_best INTEGER NOT NULL DEFAULT 0,
    inspired_by TEXT NOT NULL DEFAULT '',
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
INSERT INTO mutations (task_type, hypothesis, quality_signal, is_new_best, campaign_id, created_at) VALUES
  ('routing-tune', 'Baseline approach',        2.0, 1, 'camp-a', '2026-06-01T00:00:00Z'),
  ('routing-tune', 'Tweaked decay - no gain',  2.0, 0, 'camp-a', '2026-06-01T01:00:00Z'),
  ('routing-tune', 'New best decay schedule',  5.0, 1, 'camp-a', '2026-06-01T02:00:00Z');
SQL

echo ""
echo "=== Consume: only is_new_best rows become pattern evidence ==="
_interspect_consume_interlab_mutations "sess-1"
WIN_ROWS=$(sqlite3 "$DB" "SELECT COUNT(*) FROM evidence WHERE source LIKE 'interlab:%';")
assert_eq "ingested 2 winning mutations (ids 1,3), skipped the non-winner" "$WIN_ROWS" "2"

SRC_KIND=$(sqlite3 "$DB" "SELECT DISTINCT source_kind FROM evidence WHERE source LIKE 'interlab:%';")
assert_eq "evidence is pattern-kind, not agent" "$SRC_KIND" "pattern"

SRC=$(sqlite3 "$DB" "SELECT DISTINCT source FROM evidence WHERE source LIKE 'interlab:%';")
assert_eq "source is interlab:<task_type>" "$SRC" "interlab:routing-tune"

EVT=$(sqlite3 "$DB" "SELECT DISTINCT event FROM evidence WHERE source LIKE 'interlab:%';")
assert_eq "event is mutation_best" "$EVT" "mutation_best"

IDS=$(sqlite3 "$DB" "SELECT GROUP_CONCAT(source_event_id) FROM evidence WHERE source LIKE 'interlab:%' ORDER BY source_event_id;")
assert_eq "ingested mutation ids 1 and 3 (skipped 2)" "$IDS" "1,3"

CTX=$(sqlite3 "$DB" "SELECT context FROM evidence WHERE source LIKE 'interlab:%' AND source_event_id='3';")
assert_contains "winning hypothesis carried in context" "$CTX" "New best decay schedule"

echo ""
echo "=== Idempotency: re-run ingests nothing new ==="
_interspect_consume_interlab_mutations "sess-2"
RERUN_ROWS=$(sqlite3 "$DB" "SELECT COUNT(*) FROM evidence WHERE source LIKE 'interlab:%';")
assert_eq "re-run did not duplicate (still 2)" "$RERUN_ROWS" "2"

echo ""
echo "=== Cursor advanced to the max mutation id ==="
CURSOR=$(kernel state get "$CURSOR_KEY" "global" 2>/dev/null)
assert_eq "cursor advanced to 3" "$CURSOR" "3"

echo ""
echo "=== Loop is closed: classifier surfaces the mutation pattern ==="
# Two winning routing-tune mutations → >=2 of same (source,event) → classified.
PATTERNS=$(_interspect_get_classified_patterns 2>/dev/null || true)
assert_contains "interlab pattern surfaced by classifier" "$PATTERNS" "interlab:routing-tune|mutation_best"

echo ""
echo "=== New winner after the cursor is picked up incrementally ==="
sqlite3 "$INTERLAB_MUTATIONS_DB" "INSERT INTO mutations (task_type, hypothesis, quality_signal, is_new_best, created_at) VALUES ('routing-tune', 'Even better', 9.0, 1, '2026-06-02T00:00:00Z');"
_interspect_consume_interlab_mutations "sess-3"
INCR_ROWS=$(sqlite3 "$DB" "SELECT COUNT(*) FROM evidence WHERE source LIKE 'interlab:%';")
assert_eq "incremental ingest picked up the new winner (now 3)" "$INCR_ROWS" "3"

echo ""
echo "=== A client with another kernel does not repeat recorded results ==="
rm -f "$TEST_DIR"/.clavain/intercore.db*
kernel init >/dev/null
_interspect_consume_interlab_mutations "sess-4"
assert_eq "lost cursor adds no repeats (still 3)" \
    "$(sqlite3 "$DB" "SELECT COUNT(*) FROM evidence WHERE source LIKE 'interlab:%';")" "3"
assert_eq "cursor still catches up" "$(kernel state get "$CURSOR_KEY" "global" 2>/dev/null)" "4"
# An older client inserts directly, without any check of its own.
COLS="ts, session_id, seq, source, event, context, project, source_event_id, source_kind"
sqlite3 "$DB" "INSERT INTO evidence ($COLS) SELECT ts, 'old-client', 1, source, event, context, project, source_event_id, source_kind FROM evidence WHERE source LIKE 'interlab:%';"
assert_eq "older client cannot repeat them either" \
    "$(sqlite3 "$DB" "SELECT COUNT(*) FROM evidence WHERE source LIKE 'interlab:%';")" "3"
# A replaced store starts its ids again; those are different results.
sqlite3 "$INTERLAB_MUTATIONS_DB" "UPDATE mutations SET created_at='2026-07-01T00:00:00Z' WHERE id=1;"
rm -f "$TEST_DIR"/.clavain/intercore.db*
kernel init >/dev/null
_interspect_consume_interlab_mutations "sess-5"
assert_eq "a different result with a reused id is kept" \
    "$(sqlite3 "$DB" "SELECT COUNT(*) FROM evidence WHERE source LIKE 'interlab:%';")" "4"

echo ""
echo "=== Long results that share their first 500 characters stay separate ==="
rows() { sqlite3 "$DB" "SELECT COUNT(*) FROM evidence WHERE source='interlab:$1';"; }
new_kernel() { rm -f "$TEST_DIR"/.clavain/intercore.db*; kernel init >/dev/null; }
LONG=$(printf 'x%.0s' {1..600})
store() {
    sqlite3 "$INTERLAB_MUTATIONS_DB" "DELETE FROM mutations; INSERT INTO mutations (id, task_type, hypothesis, quality_signal, is_new_best, created_at) VALUES (1, 'long', '$LONG$1', 1.0, 1, '$2');"
    new_kernel
}
store " first" "2026-08-01T00:00:00Z"; _interspect_consume_interlab_mutations "sess-l1"
new_kernel; _interspect_consume_interlab_mutations "sess-l2"
assert_eq "a long result is recorded once" "$(rows long)" "1"
store " second" "2026-08-01T00:00:00Z"; _interspect_consume_interlab_mutations "sess-l3"
assert_eq "a different ending is kept" "$(rows long)" "2"
store " second" "2026-08-02T00:00:00Z"; _interspect_consume_interlab_mutations "sess-l4"
assert_eq "a different time is kept" "$(rows long)" "3"
# An older client's cut context says too little to call it a repeat.
OLD="INSERT INTO evidence ($COLS) VALUES ('t', 's', 1, 'interlab:old', 'mutation_best', '{\"hypothesis\": \"$LONG', 'p', '1', 'pattern');"
sqlite3 "$DB" "$OLD"; sqlite3 "$DB" "$OLD"
assert_eq "an older client's cut result is never dropped" "$(rows old)" "2"

echo ""
echo "=== Opening a store installs the guard with nothing to import ==="
guard() { sqlite3 "$DB" "SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND name='evidence_mutation_once';"; }
sqlite3 "$DB" "DROP TRIGGER evidence_mutation_once;"
# An older client records a result, this version opens the store with nothing new
# to import, then the older client offers the result again from another kernel.
OLD="INSERT INTO evidence ($COLS) VALUES ('t', 's', 1, 'interlab:rollback', 'mutation_best', '{' || char(10) || '  \"created_at\": \"2026-08-01T00:00:00Z\"' || char(10) || '}', 'p', '9', 'pattern');"
sqlite3 "$DB" "$OLD"
_interspect_ensure_db
assert_eq "existing store" "$(guard)" "1"
sqlite3 "$DB" "$OLD"
assert_eq "an older client's repeat is refused after that" "$(rows rollback)" "1"
rm -f "$DB" "$DB"-*
_interspect_ensure_db
assert_eq "new store" "$(guard)" "1"

echo ""
echo "=== A result that cannot be stored is offered again ==="
sqlite3 "$INTERLAB_MUTATIONS_DB" "DELETE FROM mutations;
    INSERT INTO mutations (id, task_type, hypothesis, quality_signal, is_new_best, created_at) VALUES
    (1, 'retry', 'first', 1.0, 1, '2026-08-01T00:00:00Z'),
    (2, 'retry', 'second', 1.0, 1, '2026-08-01T00:00:00Z'),
    (3, 'retry', 'third', 1.0, 1, '2026-08-01T00:00:00Z');"
new_kernel
sqlite3 "$DB" "CREATE TRIGGER refuse_second BEFORE INSERT ON evidence WHEN NEW.source_event_id = '2'
    BEGIN SELECT RAISE(ABORT, 'refused'); END;"
rc=0; _interspect_insert_evidence sess-r0 interlab:retry mutation_best "" "{}" interspect-interlab-mutation 2 mutations "" pattern 2>/dev/null || rc=$?
assert_eq "a failed write is reported" "$([[ $rc -ne 0 ]] && echo yes)" "yes"
WARNED=$(_interspect_consume_interlab_mutations "sess-r1" 2>&1)
assert_eq "it says which result is stuck" "$([[ "$WARNED" == *"interlab result 2 could not be stored"* ]] && echo yes)" "yes"
assert_eq "it stops at the result it could not store" "$(rows retry)" "1"
sqlite3 "$DB" "DROP TRIGGER refuse_second;"
_interspect_consume_interlab_mutations "sess-r2"
assert_eq "the next session stores the rest, once" "$(rows retry)" "3"

echo ""
echo "================================"
echo "PASS: $PASS  FAIL: $FAIL"
[[ "$FAIL" -eq 0 ]]
