#!/usr/bin/env bash
# One project's files are never read or written as another's, and a position that
# cannot be read stops reading instead of starting again. Every case uses its own throwaway project.
set -uo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
TEST_DIR=$(mktemp -d)
TEST_DIR=$(cd "$TEST_DIR" && pwd -P)
# Tests point HOME inside this folder; restore it so removing the folder is
# not mistaken for removing the home folder.
REAL_HOME=$HOME
trap 'HOME=$REAL_HOME; rm -rf "${TEST_DIR:?}"' EXIT
export HOME="$TEST_DIR/home" INTERLAB_MUTATIONS_DB="$TEST_DIR/none.db"
mkdir -p "$HOME"
unset CLAUDE_PROJECT_DIR INTERSPECT_PRIVATE_DB INTERSPECT_DB INTERCORE_DB CLAUDE_PLUGIN_ROOT

PASS=0
FAIL=0
check() { # description, got, expected
    if [[ "$2" == "$3" ]]; then
        echo "  PASS: $1"; PASS=$((PASS + 1))
    else
        echo "  FAIL: $1 (got '$2', expected '$3')"; FAIL=$((FAIL + 1))
    fi
}
has() { # description, text, part
    if [[ "$2" == *"$3"* ]]; then check "$1" yes yes; else check "$1" "$2" "...$3..."; fi
}

if ! command -v ic >/dev/null 2>&1; then
    echo "SKIP: ic is not installed"
    exit 0
fi

STATE=.clavain/interspect
KERNEL=.clavain/intercore.db
P=""
bare() { P="$TEST_DIR/$1"; mkdir -p "$P"; git init -q "$P"; }
project() { bare "$1"; mkdir -p "$P/.clavain"; k init >/dev/null; }
k() { (cd -- "$P" && ic --db="$KERNEL" "$@"); }
lib() { # runs a script with the library loaded, with $P as the selected project
    (cd -- "$P" && CLAUDE_PROJECT_DIR="${ROOT:-$P}" bash -c \
        'source "$0/hooks/lib-interspect.sh"; eval "$1"' "$REPO_ROOT" "$1" 2>&1)
}
consume() { lib '_interspect_ensure_db; _interspect_consume_kernel_events s1; echo "rc=$?"'; }
run_with_session() { # script, session id
    (cd -- "$P" && printf '{"session_id":"%s"}' "$2" | CLAUDE_PROJECT_DIR="${ROOT:-$P}" \
        bash "$REPO_ROOT/$1" >/dev/null 2>&1)
}
hook() { run_with_session hooks/interspect-session.sh "$1"; }
# The intake steps the session hook ran before collection was frozen.
session() { run_with_session tests/shell/helpers/intake.sh "$1"; }
q() { sqlite3 -cmd '.timeout 10000' "$@"; }
rows() {
    [[ -f "$P/$STATE/interspect.db" ]] || { echo none; return; }
    q "$P/$STATE/interspect.db" "SELECT COUNT(*) FROM evidence WHERE ${1:-1}"
}
review() {
    k events emit --source=review --type=disagreement_resolved --session=s \
        --context='{"finding_id":"'"$1"'","agents":{"fd-safety":"high","fd-quality":"low"},"resolution":"discarded","dismissal_reason":"agent_wrong","chosen_severity":"low","impact":"decision_changed"}' >/dev/null
}
position() { k state get "${1:-cursor}" "${2:-interspect-consumer}" 2>/dev/null; }

echo "=== 1. A project file with a link in its path, or a second hard link, is refused ==="
project other; OTHER="$P"
review from-other
lib _interspect_ensure_db >/dev/null
OTHER_BEFORE=$(q "$OTHER/$KERNEL" "SELECT COUNT(*) FROM state")
n=0
for how in 'ln "$OTHER/$KERNEL" "$P/$KERNEL"' 'ln -s "$OTHER/$KERNEL" "$P/$KERNEL"' \
    'ln -s ../../other/$KERNEL "$P/$KERNEL"' \
    'cp "$OTHER/$KERNEL" "$P/$KERNEL"; echo x > "$P/shared"; ln "$P/shared" "$P/$KERNEL-wal"'; do
    n=$((n + 1)); bare "kernel$n"; mkdir -p "$P/.clavain"; eval "$how"
    consume >/dev/null
    check "no event is stored: $how" "$(rows)" 0
    has "the reason is shown" "$(lib _interspect_kernel_report)" "refused"
    has "receipts are not counted" "$(lib _interspect_receipt_count)" "unavailable ("
done
check "the other project's positions are untouched" \
    "$(q "$OTHER/$KERNEL" "SELECT COUNT(*) FROM state")" "$OTHER_BEFORE"

n=0
mkdir -p "$TEST_DIR/holder"
echo keep > "$OTHER/file"
for how in 'mkdir "$P/.clavain"; ln -s "$OTHER/$STATE" "$P/$STATE"' \
    'mkdir -p "$P/$STATE"; ln -s "$OTHER/$STATE/interspect.db" "$P/$STATE/interspect.db"' \
    'mkdir -p "$P/$STATE"; ln "$OTHER/$STATE/interspect.db" "$P/$STATE/interspect.db"' \
    'ln -s "$OTHER/.clavain" "$P/.clavain"' \
    'mkdir -p "$P/$STATE"; ln -s "$TEST_DIR/holder/made-here" "$P/$STATE/interspect.db"' \
    'mkdir -p "$P/$STATE"; ln -s "$OTHER/file" "$P/$STATE/interspect.db.collect.lock"'; do
    n=$((n + 1)); bare "evidence$n"; eval "$how"
    hook "linked$n"; session "linked$n"
    check "no session is recorded elsewhere: $how" \
        "$(q "$OTHER/$STATE/interspect.db" "SELECT COUNT(*) FROM sessions WHERE session_id LIKE 'linked%'")" 0
done
check "nothing is created through a dangling link" "$(ls "$TEST_DIR/holder")" ""
check "a linked lock file does not empty its target" "$(cat "$OTHER/file")" keep

bare calibration; mkdir -p "$P/$STATE"
for file in routing-calibration.json delegation-calibration.json; do
    echo '{"from":"other"}' > "$OTHER/$STATE/$file"
    ln -s "$OTHER/$STATE/$file" "$P/$STATE/$file"
done
lib '_interspect_ensure_db; _interspect_write_routing_calibration; _interspect_write_delegation_calibration' >/dev/null
check "calibration is not written through a link" \
    "$(cat "$OTHER/$STATE/"*-calibration.json | sort -u)" '{"from":"other"}'
mkdir -p "$P/$STATE/overlays/fd-x" "$OTHER/$STATE/overlays/fd-x"
printf -- '---\nactive: true\n---\nother text\n' > "$OTHER/$STATE/overlays/fd-x/o.md"
ln "$OTHER/$STATE/overlays/fd-x/o.md" "$P/$STATE/overlays/fd-x/o.md"
check "a shared overlay is not read" "$(lib '_interspect_read_overlays fd-x 2>/dev/null')" ""

echo "=== 2. Deliberate storage elsewhere and an alias of the root keep working ==="
project real; review own; ln -s "$P" "$TEST_DIR/alias"
ROOT="$TEST_DIR/alias" session via-alias
check "an alias of the root stores the project's events" "$(rows "context LIKE '%own%'")" 2
bare private; mkdir -m 700 "$TEST_DIR/store"
INTERSPECT_PRIVATE_DB="$TEST_DIR/store/p.db" session private1
check "private storage is used" "$(q "$TEST_DIR/store/p.db" "SELECT COUNT(*) FROM sessions")" 1

echo "=== 3. A position is read byte by byte ==="
project bytes; review one; consume >/dev/null
SAVED=$(position); SEEN=$(rows)
check "the first pass stores the event" "$SEEN" 2
AT="key='cursor' AND scope_id='interspect-consumer'"
set_position() { q "$P/$KERNEL" "UPDATE state SET payload=$1 WHERE $AT"; }
hex() { q "$P/$KERNEL" "SELECT hex(payload) FROM state WHERE $AT"; }
for bad in "CAST('$SAVED' AS BLOB)||x'00'" "x'00'||CAST('$SAVED' AS BLOB)" "CAST('$SAVED' AS BLOB)||x'ff'" \
    "x'efbbbf'||CAST('$SAVED' AS BLOB)" "CAST(replace('$SAVED','phase','ph'||char(0)||'ase') AS BLOB)" \
    "'{\"phase\":0,\"dispatch\":0,\"review\":1,\"REVIEW\":0}'" "'{\"phase\":0,\"dispatch\":0,\"Review\":0}'" \
    "'{\"phase\":0,\"dispatch\":0,\"review\":1,\"review\":0}'" "'{\"phase\":0,\"dispatch\":0,\"\\u0052eview\":0}'" \
    "'{\"phase\":0,\"dispatch\":0,\"review\":1e0}'"; do
    set_position "$bad"; before=$(hex)
    consume >/dev/null
    has "paused at $bad" "$(lib _interspect_kernel_report)" "kernel events paused"
    check "nothing is stored again" "$(rows)" "$SEEN"
    check "its bytes are kept" "$(hex)" "$before"
done
set_position "'$SAVED'"; review two; consume >/dev/null
check "reading goes on once it is repaired" "$(rows)" 4
REVIEW_AT="key='interspect-disagreement-review-cursor'"
number() { lib '_interspect_kernel_cursor_get interspect-disagreement-review-cursor 2>/dev/null || echo refused'; }
for value in 1000000000000000000 9223372036854775806 9223372036854775807; do
    q "$P/$KERNEL" "UPDATE state SET payload='$value' WHERE $REVIEW_AT"
    check "$value is accepted" "$(number)" "$value"
done
for value in 9223372036854775808 99999999999999999999 -1 1.0 1e3 01 '"5"' true; do
    q "$P/$KERNEL" "UPDATE state SET payload='$value' WHERE $REVIEW_AT"
    check "$value is refused" "$(number)" refused
done

echo "=== 4. A linked history folder is neither pruned nor added to ==="
project hist-other; HIST="$P/$STATE/calibration-history"; mkdir -p "$HIST"
echo '{}' > "$HIST/old.json"; touch -d '2 years ago' "$HIST/old.json" 2>/dev/null || touch -t 202001010000 "$HIST/old.json"
write_scores() { # project folder
    (cd "$TEST_DIR" && python3 - "$REPO_ROOT/scripts" "$1/$STATE" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from routing_calibration_writer import _archive_best_effort
_archive_best_effort(Path(sys.argv[2]) / "routing-calibration.json", b"{}")
PY
    )
}
project hist-linked; mkdir -p "$P/$STATE"; ln -s "$HIST" "$P/$STATE/calibration-history"
write_scores "$P"
check "the other project's history is unchanged" "$(ls "$HIST")" old.json
bare elsewhere; ELSEWHERE="$P"; P="$TEST_DIR/hist-linked"
# The hooks no longer score, so the hook makes the database and the scorer is run directly.
(cd "$ELSEWHERE" && export CLAUDE_PROJECT_DIR="$P" \
    && printf '{"session_id":"h1"}' | bash "$REPO_ROOT/hooks/interspect-session.sh" >/dev/null 2>&1
    python3 "$REPO_ROOT/scripts/score-skills.py" --db "$P/$STATE/interspect.db" >/dev/null 2>&1)
check "scoring started elsewhere wrote to the selected project" "$([[ -s "$P/$STATE/routing-calibration.json" ]] && echo yes)" yes
check "and left the other project's history alone" "$(ls "$HIST")" old.json
write_scores "$TEST_DIR/hist-other"
check "a project's own history is still pruned and added to" "$(ls "$HIST" | grep -c old.json) $(ls "$HIST" | wc -l | tr -d ' ')" "0 1"

echo "=== 5. Receipts that cannot be counted are 'unavailable', not 0 ==="
receipts() { lib _interspect_receipt_count; }
project receipts
TABLE=$(q "$P/$KERNEL" "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE '%receipt%' LIMIT 1")
check "the kernel has a receipts table" "${TABLE:+yes}" yes
check "an empty table counts 0" "$(receipts)" 0
for dir in no-ic no-sqlite; do
    mkdir -p "$TEST_DIR/$dir"
    for tool in bash git python3 sqlite3 jq find dirname basename cat grep sed tr head mkdir date; do
        [[ "$dir/$tool" == no-sqlite/sqlite3 ]] || ln -s "$(command -v "$tool")" "$TEST_DIR/$dir/$tool"
    done
done
has "without ic, status says so" "$(PATH="$TEST_DIR/no-ic" lib _interspect_kernel_report)" "ic"
has "without sqlite3 the count is unavailable" "$(PATH="$TEST_DIR/no-sqlite" receipts)" "unavailable ("
q "$P/$KERNEL" "ALTER TABLE $TABLE RENAME TO moved"
has "no receipts table" "$(receipts)" "unavailable ("
q "$P/$KERNEL" "CREATE TABLE $TABLE (other TEXT)"
has "a table of another shape" "$(receipts)" "unavailable ("
echo "not a database, but long enough to be read as a header by sqlite" > "$P/$KERNEL"
has "a damaged kernel" "$(receipts)" "unavailable ("
: > "$P/$KERNEL"
has "an empty kernel file" "$(receipts)" "unavailable ("
bare no-kernel
has "no kernel" "$(receipts)" "unavailable ("

block() { # the bash block of a command that holds a text
    awk -v t="$2" '/^```bash/ { b = ""; on = 1; next }
        /^```/ { if (on && index(b, t)) printf "%s", b; on = 0 }
        on { b = b $0 "\n" }' "$REPO_ROOT/commands/$1.md"
}
corrections() { lib "$(block interspect KERNEL_COUNT=)" | grep '^Kernel corrections:'; }
check "corrections without a kernel" "$(corrections)" "Kernel corrections: unavailable"
project corrections
check "no corrections yet" "$(corrections)" "Kernel corrections: 0"
k interspect record --agent=fd-safety --type=correction --reason=$'two\nlines' >/dev/null
check "one correction" "$(corrections)" "Kernel corrections: 1"
q "$P/$KERNEL" "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<200)
    INSERT INTO interspect_events (agent_name, event_type) SELECT 'fd-safety','correction' FROM n"
check "more corrections than are read" "$(corrections)" "Kernel corrections: more than 200"
q "$P/$KERNEL" "ALTER TABLE interspect_events RENAME TO moved"
check "corrections that cannot be read" "$(corrections)" "Kernel corrections: unavailable"
for command in "interspect-reset SESSION_COUNT=" "interspect-status CANARY_COUNT="; do
    read -r name text <<< "$command"
    show='; for v in EVIDENCE_COUNT CANARY_COUNT; do [[ -z "${!v+x}" ]] || printf "%s " "${!v}"; done'
    script="_interspect_ensure_db; DB=\$(_interspect_db_path); $(block "$name" "$text" | grep '_COUNT=')$show"
    has "$name counts an empty table as 0" "$(lib "$script")" "0 "
    script="${script/DB=/DB=/dev/null; X=}"
    has "$name does not call an unreadable database empty" "$(lib "$script")" "unavailable "
done

echo "=== 6. A session finds its run however the project is spelled ==="
project "run  x "; RUN=$(k run create --project="$P" --goal=x); RUN_P="$P"
ln -s "$P" "$TEST_DIR/run-alias"
n=0
for spelling in "$P" "$TEST_DIR/run-alias" "$P/." "$P/" "$TEST_DIR/run-alias/./" "$P/.clavain/.."; do
    n=$((n + 1)); ROOT="$spelling" session "run$n"
    check "run found for $spelling" \
        "$(q "$P/$STATE/interspect.db" "SELECT run_id FROM sessions WHERE session_id='run$n'")" "$RUN"
done
project "run x"; k run create --project="$RUN_P" --goal=x >/dev/null; session other-folder
check "a run of a folder that differs only by spaces is not used" \
    "$(q "$P/$STATE/interspect.db" "SELECT '[' || COALESCE(run_id,'') || ']' FROM sessions WHERE session_id='other-folder'")" "[]"

echo "─────────────────────────"
echo "PASS: $PASS  FAIL: $FAIL"
echo "─────────────────────────"
[[ $FAIL -eq 0 ]]
