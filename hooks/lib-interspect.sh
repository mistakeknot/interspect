#!/usr/bin/env bash
# Shared library for Interspect evidence collection and storage.
#
# Usage:
#   source hooks/lib-interspect.sh
#   _interspect_ensure_db
#   _interspect_insert_evidence "$session_id" "fd-safety" "override" "agent_wrong" "$context_json" "interspect-correction"
#
# Provides:
#   _interspect_db_path       — path to SQLite DB
#   _interspect_ensure_db     — create DB + tables if missing
#   _interspect_project_name  — basename of git root
#   _interspect_next_seq      — next seq number for session
#   _interspect_insert_evidence — sanitize + insert evidence row
#   _interspect_sanitize      — strip ANSI, control chars, truncate, redact secrets, reject injection
#   _interspect_redact_secrets — detect and redact credential patterns
#   _interspect_validate_hook_id — allowlist hook IDs
#   _interspect_classify_pattern — counting-rule confidence gate
#   _interspect_get_classified_patterns — query + classify all patterns
#   _interspect_get_routing_eligible — agents eligible for routing override proposals (ready + >=80% wrong)
#   _interspect_get_overlay_eligible — agents eligible for overlay proposals (ready + 40-79% wrong)
#   _interspect_is_cross_cutting — check if agent is structural/cross-cutting
#   _interspect_apply_propose — write "propose" entry to routing-overrides.json
#   _interspect_rate_limit_exceeded — check global modification rate limit
#   _interspect_same_session_proposed — check if current session proposed the override
#   _interspect_reset          — wipe evidence/canary/modifications data
#   _interspect_flock_git     — serialized git operations via flock
#   _interspect_compute_delegation_stats — per-category delegation pass rates (B4)
#   _interspect_write_delegation_calibration — write delegation-calibration.json (B4)
#   _interspect_corroborate_evidence — lift a low-confidence gate once another judge/person corroborates
#   _interspect_low_confidence_gate_stats — flagged/corroborated/still-gated counts for the low-confidence gate

# Guard against re-parsing (same pattern as lib-signals.sh)
[[ -n "${_LIB_INTERSPECT_LOADED:-}" ]] && return 0
_LIB_INTERSPECT_LOADED=1
_INTERSPECT_GATE_MODULE="$(cd "$(dirname "${BASH_SOURCE[0]}")/../scripts" && pwd)/interspect_gate.py"

# Low-confidence gate sentinel (Option A): quarantine_until
# value used for evidence flagged context.low_confidence=true, so it never
# expires via the normal time-based decay — only explicit corroboration
# (see _interspect_insert_evidence, _interspect_corroborate_evidence) clears
# it. 4102444800 = 2100-01-01T00:00:00Z.
_INTERSPECT_LOW_CONFIDENCE_SENTINEL=4102444800

# ─── Path helpers ────────────────────────────────────────────────────────────

# Returns the path to the Interspect SQLite database.
# Priority: explicit $INTERSPECT_PRIVATE_DB > $CLAUDE_PROJECT_DIR > git root > fail (never the CWD)
# The hook CWD may be the plugin install dir, where git root resolves to the
# plugin repo — not the project. $CLAUDE_PROJECT_DIR is the reliable source.
_interspect_db_path() {
    local root=""

    # Opt-in external evidence storage for read-only projects. The caller owns
    # provisioning the private directory; an invalid override must never fall
    # back to writing into the project. All hooks and commands share this path.
    if [[ "${INTERSPECT_PRIVATE_DB+x}" == x ]]; then
        command -v python3 >/dev/null 2>&1 || { echo "interspect: private database validation requires python3" >&2; return 1; }
        python3 - "$INTERSPECT_PRIVATE_DB" "${1:-resolve}" <<'PRIVATE_DB'
import os
from pathlib import Path
import stat
import sys

try:
    raw = sys.argv[1]
    path = Path(raw)
    if (not path.is_absolute() or not path.name or str(path) != raw
            or raw.endswith("/") or any(ord(c) < 32 or ord(c) == 127 for c in raw)):
        raise ValueError("absolute database path required")
    parent = path.parent
    info = parent.stat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077
            or parent.resolve() != parent):
        raise ValueError("existing private real directory required")
    for candidate in (path, *(Path(raw + suffix) for suffix in ("-wal", "-shm", "-journal"))):
        if not candidate.exists() and not candidate.is_symlink():
            continue
        info = candidate.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise ValueError("owned regular database required")
    if sys.argv[2] == "create" and not path.exists():
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            raise ValueError("database appeared during creation; retry required")
        else:
            os.close(fd)
    print(path)
except (OSError, ValueError):
    print("interspect: rejected private database path", file=sys.stderr)
    sys.exit(1)
PRIVATE_DB
        return $?
    fi

    # No usable root: the caller fails open without writing to the CWD.
    if ! root=$(_interspect_project_root); then
        [[ "${INTERSPECT_DEBUG:-}" == "1" ]] && echo "[interspect-debug] _interspect_db_path: rejected/missing root (CLAUDE_PROJECT_DIR=${CLAUDE_PROJECT_DIR:-unset}, cwd=$(pwd))" >&2
        return 1
    fi

    [[ "${INTERSPECT_DEBUG:-}" == "1" ]] && echo "[interspect-debug] _interspect_db_path: root=$root" >&2
    _interspect_project_db ".clavain/interspect/interspect.db" "$root"
}

# Prints the full path of a project file or folder, named relative to the project
# root ($2, default: the selected project's). Every project file that Interspect
# reads or writes by default is resolved here. It fails, and says why, when the
# path could belong to another project as well: when any part below the root is a
# symbolic link, or when the file has more than one hard link. What does not exist
# yet is fine. The root itself may be an alias. Deliberate storage elsewhere is
# $INTERSPECT_PRIVATE_DB, which has its own checks.
_interspect_project_path() {
    local rel="${1:-}" root="${2:-}" at part rest problem=""
    if [[ -z "$root" ]]; then
        root=$(_interspect_project_root) || {
            echo "interspect: no project root: run inside a git repository or set CLAUDE_PROJECT_DIR" >&2
            return 1
        }
    fi
    case "/$rel/" in
        *//*|*/./*|*/../*|*$'\n'*)
            echo "interspect: refused a path that does not name a file inside the project" >&2
            return 1 ;;
    esac
    at="${root%/}"
    rest="$rel"
    while [[ -n "$rest" && -z "$problem" ]]; do
        part="${rest%%/*}"
        if [[ "$rest" == */* ]]; then rest="${rest#*/}"; else rest=""; fi
        at="$at/$part"
        if [[ -L "$at" ]]; then
            problem="is a symbolic link"
        elif [[ -d "$at" ]]; then
            [[ -z "$rest" || -x "$at" ]] || problem="cannot be searched"
        elif [[ ! -e "$at" ]]; then
            :
        elif [[ -n "$rest" ]]; then
            problem="is not a folder"
        elif [[ ! -f "$at" ]]; then
            problem="is not a regular file"
        elif [[ -z "$(find "$at" -prune -type f -links 1 2>/dev/null)" && -e "$at" ]]; then
            problem="has more than one hard link"
        fi
    done
    if [[ -n "$problem" ]]; then
        echo "interspect: refused $rel in the selected project: $part $problem" >&2
        return 1
    fi
    printf '%s\n' "${root%/}/$rel"
}

# Prints the full path of each file in project folder $1 whose name ends in $2,
# sorted, leaving out files that _interspect_project_path refuses. Fails when the
# folder itself is refused; prints nothing when it does not exist.
_interspect_project_files() {
    local dir file
    dir=$(_interspect_project_path "$1" "${3:-}") || return 1
    for file in "$dir"/*"$2"; do
        [[ -f "$file" ]] || continue
        _interspect_project_path "$1/${file##*/}" "${3:-}" || true
    done | LC_ALL=C sort
}

# Like _interspect_project_path, for an SQLite database and the files kept beside it.
_interspect_project_db() {
    local suffix
    for suffix in -wal -shm -journal .collect.lock .tokens-cache.json; do
        _interspect_project_path "$1$suffix" "${2:-}" >/dev/null || return 1
    done
    _interspect_project_path "$1" "${2:-}"
}

# Returns 0 if the candidate path is empty, non-directory, or a refused root
# (/, shared temporary directories, or symlinks to them). Pure bash so callers
# without external utilities on PATH still work.
_interspect_is_refused_root() {
    local raw="${1:-}" resolved=""
    # Empty or whitespace-only paths are never valid roots.
    [[ -n "${raw//[[:space:]]/}" ]] || return 0
    # `$(...)` drops trailing newlines, so such a path could name another project.
    [[ "$raw" != *$'\n'* ]] || return 0
    # Existing non-directories (regular files, sockets, FIFOs) cannot be roots.
    [[ ! -e "$raw" || -d "$raw" ]] || return 0

    local trimmed="$raw"
    while [[ "$trimmed" == */ && "$trimmed" != "/" ]]; do
        trimmed="${trimmed%/}"
    done

    # -P follows links before "..", as opening a file does.
    if resolved=$(CDPATH="" cd -P -- "$trimmed" 2>/dev/null && pwd -P); then
        :
    else
        resolved="$trimmed"
        while [[ "$resolved" == //* ]]; do
            resolved="${resolved#/}"
        done
        while [[ "$resolved" == */ && "$resolved" != "/" ]]; do
            resolved="${resolved%/}"
        done
    fi

    case "$resolved" in
        ""|"/"|"/tmp"|"/var/tmp"|"/private/tmp"|"/private/var/tmp"|"/dev/shm") return 0 ;;
    esac
    return 1
}

# Clears the variables that Git itself lists as local to one repository (GIT_DIR,
# GIT_WORK_TREE, GIT_INDEX_FILE, ...). They override `git -C`, so a value inherited
# from another repository would redirect the project. Fails if Git cannot supply
# the list. Call it only in a subshell.
_interspect_clear_git_env() {
    local var vars
    vars=$(git rev-parse --local-env-vars 2>/dev/null) || return 1
    [[ $'\n'"$vars"$'\n' == *$'\nGIT_DIR\n'* ]] || return 1
    while IFS= read -r var; do
        if [[ "$var" == GIT_* ]]; then unset "$var" || return 1; fi
    done <<< "$vars"
}

# Every Git call on a project goes through here.
_interspect_git() (
    _interspect_clear_git_env || exit 1
    git "$@"
)

# Returns the root of the repository containing $1 (default: CWD). Removes only
# the newline Git adds; spaces at the end of a name belong to it.
_interspect_git_toplevel() {
    local out
    out=$(_interspect_git -C "${1:-.}" rev-parse --show-toplevel 2>/dev/null && printf x) || return 1
    out="${out%x}"
    out="${out%$'\n'}"
    [[ -n "$out" && "$out" != *$'\n'* ]] || return 1
    printf '%s\n' "$out"
}

# Returns the project root: CLAUDE_PROJECT_DIR, else the git root. Fails when there
# is neither, or when it is a shared temp root or /, so that nothing falls back to
# the CWD. Every reader and writer of project files uses this one rule.
_interspect_project_root() {
    local root="${CLAUDE_PROJECT_DIR:-}"
    if [[ -z "$root" ]]; then
        root=$(_interspect_git_toplevel) || return 1
    fi
    # A relative path would select a project by the CWD.
    [[ "$root" == /* ]] || return 1
    _interspect_is_refused_root "$root" && return 1
    # After a link, ".." means one folder to a file read and another to a plain
    # `cd`. Settle on the one that file reads use.
    if [[ "$root/" == */../* ]]; then
        root=$(CDPATH="" cd -P -- "$root" 2>/dev/null && pwd -P && printf x) || return 1
        root="${root%$'\n'x}"
        [[ "$root" != *$'\n'* ]] || return 1
    fi
    # "/." at the end would become the project's name.
    while [[ "$root" == */ || "$root" == */. ]]; do
        root="${root%.}"
        root="${root%/}"
    done
    printf '%s\n' "$root"
}

# Returns the git repository root containing the selected project root.
# Refuses git repositories rooted at / or shared temp dirs (e.g. /tmp/.git).
_interspect_project_git_root() {
    local root="${1:-}" git_root=""
    if [[ -z "$root" ]]; then
        root=$(_interspect_project_root) || return 1
    fi
    [[ -d "$root" ]] || return 1
    git_root=$(_interspect_git_toplevel "$root") || return 1
    _interspect_is_refused_root "$git_root" && return 1
    printf '%s\n' "$git_root"
}

# Returns the short HEAD commit SHA for the selected project root, never CWD.
_interspect_project_commit_short() {
    local git_root=""
    git_root=$(_interspect_project_git_root "${1:-}") || return 1
    _interspect_git -C "$git_root" rev-parse --short HEAD 2>/dev/null
}

# Returns the project name (basename of the selected project root; never falls back to pwd).
_interspect_project_name() {
    local root=""
    root=$(_interspect_project_root) || return 1
    printf '%s\n' "${root##*/}"
}

# ─── Kernel (ic) access ─────────────────────────────────────────────────────

# Succeeds when `ic` can be bound to the selected project. Otherwise says why on
# stderr, unless there is neither an ic nor a kernel database.
_interspect_kernel_ready() {
    local root db
    if ! root=$(_interspect_project_root); then
        command -v ic &>/dev/null && echo "interspect: kernel evidence skipped: no project root" >&2
        return 1
    fi
    # A shared kernel is another project's: reading it would move that project's position.
    if ! db=$(_interspect_project_db ".clavain/intercore.db" "$root" 2>&1); then
        echo "interspect: kernel evidence skipped: ${db#interspect: }" >&2
        return 1
    fi
    if ! command -v ic &>/dev/null; then
        [[ -f "$db" ]] && echo "interspect: kernel evidence skipped: the ic command was not found" >&2
        return 1
    fi
    if [[ ! -f "$db" ]]; then
        echo "interspect: kernel evidence skipped: the selected project has no .clavain/intercore.db" >&2
        return 1
    fi
}

# Runs `ic` on the selected project's own kernel database, or not at all. Left to
# itself, ic uses the first .clavain/intercore.db at or above the CWD, which can
# belong to another project. It accepts only a --db below its CWD, hence the cd.
# Every ic call goes through here. It is silent when it cannot run ic: callers that
# should say so ask _interspect_kernel_ready first.
_interspect_ic() {
    local root
    _interspect_kernel_ready 2>/dev/null || return 125
    root=$(_interspect_project_root) || return 125
    (
        _interspect_clear_git_env || exit 125
        CDPATH="" cd -P -- "$root" >/dev/null 2>&1 || exit 125
        ic --db=.clavain/intercore.db "$@"
    )
}

# Prints the id of the active run in the selected project, whichever path to the
# folder the run was started with. Prints nothing when there is none.
_interspect_run_id() {
    local root project
    root=$(_interspect_project_root) || return 0
    project=$(_interspect_ic --json run list --active 2>/dev/null |
        python3 -c '
import json, os, sys

# ic compares paths as text and lists the newest run first.
for run in json.load(sys.stdin):
    path = run.get("project_dir")
    if (isinstance(path, str) and os.path.isabs(path) and "\n" not in path
            and os.path.isdir(path) and os.path.samefile(path, sys.argv[1])):
        print(path)
        sys.exit(0)
sys.exit(1)
' "$root" 2>/dev/null) || project="$root"
    _interspect_ic run current --project="$project" 2>/dev/null || true
}

# Prints how many signed receipts the selected project's kernel holds, or
# "unavailable" and the reason. It never prints 0 for a count it could not make.
_interspect_receipt_count() {
    local db count
    if ! db=$(_interspect_project_db ".clavain/intercore.db" 2>&1); then
        printf 'unavailable (%s)\n' "${db#interspect: }"
    elif [[ ! -f "$db" ]]; then
        printf 'unavailable (the selected project has no .clavain/intercore.db)\n'
    elif ! command -v sqlite3 &>/dev/null; then
        printf 'unavailable (the sqlite3 command was not found)\n'
    elif ! count=$(sqlite3 -readonly "$db" "SELECT COUNT(*) FROM sqlite_master WHERE name='action_receipts';" 2>/dev/null) ||
        [[ "$count" != [01] ]]; then
        printf 'unavailable (the kernel database cannot be read)\n'
    elif [[ "$count" == 0 ]]; then
        printf 'unavailable (the kernel database has no receipts table)\n'
    elif ! count=$(sqlite3 -readonly "$db" "SELECT COUNT(*) FROM action_receipts WHERE agent_id LIKE 'sylveste://agent/interspect%';" 2>/dev/null) ||
        [[ -z "$count" || "$count" == *[!0-9]* ]]; then
        printf 'unavailable (the receipts cannot be counted)\n'
    else
        printf '%s\n' "$count"
    fi
}

# Succeeds when ic can read the whole event position on stdin. If any part is
# invalid, ic silently starts every source again from 0. It takes whole numbers
# only, so 1.0 is invalid. It reads names without regard to case but writes them in
# lower case, so any other spelling was not written by ic and is refused. A source
# missing from an older position counts as 0, but phase and dispatch are always there.
_interspect_event_position_valid() {
    python3 -c '
import json, sys

SOURCES = {"phase", "dispatch", "interspect", "discovery", "review", "coordination"}

class Pairs(list):
    pass

def refuse(value):
    raise ValueError(value)

try:
    position = json.loads(sys.stdin.buffer.read().decode("utf-8"),
                          object_pairs_hook=Pairs, parse_constant=refuse)
except (ValueError, RecursionError):
    sys.exit(1)
if not isinstance(position, Pairs):
    sys.exit(1)
known = [(k.casefold(), v) for k, v in position if k.casefold() in SOURCES]
valid = all(type(v) is int and 0 <= v < 2**63 for _, v in known)
names = [k for k, _ in position if k.casefold() in SOURCES]
unique = len(names) == len(set(names))
sys.exit(0 if valid and unique and {"phase", "dispatch"} <= set(names) <= SOURCES else 1)
' 2>/dev/null
}

# Read-only. Returns 0 if the kernel event cursor is readable, 1 if it was never
# registered, 2 if it cannot be read or is invalid.
_interspect_event_cursor_state() {
    # Straight to the check: a shell variable would drop NUL bytes from it.
    (
        _interspect_ic state get cursor interspect-consumer 2>/dev/null | _interspect_event_position_valid
        rc=("${PIPESTATUS[@]}")
        [[ "${rc[0]}" -ne 1 ]] || exit 1
        [[ "${rc[0]}" -eq 0 && "${rc[1]}" -eq 0 ]] || exit 2
    )
}

# Registers the durable kernel event cursor if the project's kernel lacks it.
# Registering resets the position to 0, so an unreadable one must not trigger it.
# Fails when no registered cursor with a readable position can be confirmed.
_interspect_ensure_kernel_cursor() {
    local rc=0
    _interspect_event_cursor_state || rc=$?
    [[ "$rc" -eq 1 ]] || return "$rc"
    _interspect_ic events cursor register interspect-consumer --durable >/dev/null 2>&1
}

# Prints an `ic state` cursor, or 0 if it was never set. Fails when it cannot be
# read, because starting again from 0 would ingest old rows twice.
_interspect_kernel_cursor_get() {
    local value rc=0
    value=$(_interspect_ic state get "$1" "global" 2>/dev/null) || rc=$?
    [[ "$rc" -eq 1 ]] && { value=0; rc=0; }
    [[ "$rc" -eq 0 && "$value" =~ ^(0|[1-9][0-9]{0,18})$ ]] || return 1
    # The largest position ic can hold. Digits of equal length compare as text.
    [[ "${#value}" -lt 19 || ! "$value" > 9223372036854775807 ]] || return 1
    printf '%s\n' "$value"
}

# Prints on stderr why kernel evidence is not being read, if it is not. Read-only.
_interspect_kernel_report() {
    local rc=0 key
    _interspect_kernel_ready || return 0
    _interspect_event_cursor_state || rc=$?
    if [[ "$rc" -eq 2 ]]; then
        echo "interspect: kernel events paused, and with them review events and interlab results: the position 'interspect-consumer' cannot be read" >&2
    fi
    for key in interspect-disagreement-review-cursor interspect-interlab-mutation-cursor; do
        _interspect_kernel_cursor_get "$key" >/dev/null ||
            echo "interspect: evidence paused: the position '$key' cannot be read" >&2
    done
}

# ─── DB initialization ──────────────────────────────────────────────────────

# Refuse an interlab result that is already recorded. The evidence store is shared,
# but each kernel keeps its own cursor, so a client using another kernel can offer
# the same result again. The rule lives in the database so that it also covers older
# clients, and is installed whenever the store is opened, so it is there before one
# of them runs. Stored context is cut at 500 characters. A row is refused only when
# its context still identifies the result: it is complete (a line break inside JSON
# text is always escaped, so the ending cannot occur earlier), or it leads with the
# checksum. A cut row from an older client is kept, even if that repeats a result.
# Args: $1=db
_interspect_ensure_mutation_guard() {
    _interspect_sqlite_write "$1" "CREATE TRIGGER IF NOT EXISTS evidence_mutation_once
        BEFORE INSERT ON evidence
        WHEN NEW.event = 'mutation_best'
             AND (substr(NEW.context, -3) = char(34, 10, 125)
                  OR instr(NEW.context, '\"result_checksum\":') > 0)
        BEGIN
            SELECT RAISE(IGNORE) WHERE EXISTS (
                SELECT 1 FROM evidence
                WHERE source_event_id = NEW.source_event_id AND event = NEW.event
                  AND source = NEW.source AND context = NEW.context);
        END;" >/dev/null
}

# Ensure the database and all tables exist. Fast-path: skip if file exists.
# Sets global _INTERSPECT_DB to the resolved path for callers.
_interspect_ensure_db() {
    _INTERSPECT_DB=$(_interspect_db_path) || return 1

    # Fast path — DB already exists, but run migrations for new tables
    if [[ -s "$_INTERSPECT_DB" ]]; then
        # Reject unsupported schemas before any unrelated setup mutates them.
        _interspect_migrate_gate || return 1
        sqlite3 "$_INTERSPECT_DB" <<'MIGRATE'
CREATE TABLE IF NOT EXISTS blacklist (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pattern_key TEXT NOT NULL UNIQUE,
    blacklisted_at TEXT NOT NULL,
    reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_blacklist_key ON blacklist(pattern_key);
CREATE TABLE IF NOT EXISTS canary_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    canary_id INTEGER NOT NULL,
    session_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    override_rate REAL,
    fp_rate REAL,
    finding_density REAL,
    UNIQUE(canary_id, session_id)
);
CREATE INDEX IF NOT EXISTS idx_canary_samples_canary ON canary_samples(canary_id);
MIGRATE
        # Add run_id column to sessions (E4.3: session-to-run correlation)
        sqlite3 "$_INTERSPECT_DB" "ALTER TABLE sessions ADD COLUMN run_id TEXT;" 2>/dev/null || true
        # Add source column to sessions (calibration v2: source weighting)
        sqlite3 "$_INTERSPECT_DB" "ALTER TABLE sessions ADD COLUMN source TEXT DEFAULT 'normal';" 2>/dev/null || true
        # Add lineage columns to evidence
        sqlite3 "$_INTERSPECT_DB" "ALTER TABLE evidence ADD COLUMN source_event_id TEXT;" 2>/dev/null || true
        sqlite3 "$_INTERSPECT_DB" "ALTER TABLE evidence ADD COLUMN source_table TEXT;" 2>/dev/null || true
        sqlite3 "$_INTERSPECT_DB" "ALTER TABLE evidence ADD COLUMN raw_override_reason TEXT;" 2>/dev/null || true
        sqlite3 "$_INTERSPECT_DB" "CREATE INDEX IF NOT EXISTS idx_evidence_source_event_id ON evidence(source_event_id);" 2>/dev/null || true
        # Add source_kind discriminator (telemetry fusion)
        # Allowed values: agent | tool | pattern | skill (skill added later).
        # CHECK constraint can't be added by ALTER TABLE in SQLite — enforced at insert
        # time in _interspect_insert_evidence.
        sqlite3 "$_INTERSPECT_DB" "ALTER TABLE evidence ADD COLUMN source_kind TEXT NOT NULL DEFAULT 'agent';" 2>/dev/null || true
        sqlite3 "$_INTERSPECT_DB" "CREATE INDEX IF NOT EXISTS idx_evidence_source_kind ON evidence(source_kind, source);" 2>/dev/null || true
        # Skill-calibration schema: goals + signals + audit cursor
        sqlite3 "$_INTERSPECT_DB" "ALTER TABLE sessions ADD COLUMN last_skill_audit_ts TEXT;" 2>/dev/null || true
        sqlite3 "$_INTERSPECT_DB" <<'SKILLMIGRATE' 2>/dev/null || true
CREATE TABLE IF NOT EXISTS skill_goals (
    skill_name TEXT PRIMARY KEY,
    goal_weights TEXT NOT NULL,
    classified_from TEXT NOT NULL,
    classifier_version TEXT NOT NULL,
    classified_at TEXT NOT NULL,
    skill_md_hash TEXT
);
CREATE TABLE IF NOT EXISTS skill_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    skill_name TEXT NOT NULL,
    session_id TEXT NOT NULL,
    invocation_id TEXT NOT NULL,
    signal_kind TEXT NOT NULL,
    value REAL NOT NULL,
    raw_value REAL,
    observed_at TEXT NOT NULL,
    metadata TEXT,
    UNIQUE(invocation_id, signal_kind)
);
CREATE INDEX IF NOT EXISTS idx_skill_signals_name ON skill_signals(skill_name, signal_kind);
CREATE INDEX IF NOT EXISTS idx_skill_signals_session ON skill_signals(session_id);
CREATE TABLE IF NOT EXISTS skill_canary_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    modification_id INTEGER NOT NULL,
    skill_name TEXT NOT NULL,
    invocation_id TEXT NOT NULL,
    signal_kind TEXT NOT NULL,
    baseline_value REAL,
    canary_value REAL NOT NULL,
    per_signal_delta REAL NOT NULL,
    observed_at TEXT NOT NULL,
    UNIQUE(modification_id, invocation_id, signal_kind)
);
CREATE INDEX IF NOT EXISTS idx_skill_canary_mod ON skill_canary_samples(modification_id);
CREATE INDEX IF NOT EXISTS idx_skill_canary_skill ON skill_canary_samples(skill_name);
SKILLMIGRATE
        # Add tool-remediation baseline snapshot
        # Stores JSON map of event_type → count at canary creation time. NULL for agent canaries.
        sqlite3 "$_INTERSPECT_DB" "ALTER TABLE canary ADD COLUMN baseline_pattern_counts TEXT;" 2>/dev/null || true
        # Create sentinels table for TTL caching (og7m.19: system breaker)
        sqlite3 "$_INTERSPECT_DB" "CREATE TABLE IF NOT EXISTS sentinels (key TEXT PRIMARY KEY, value TEXT NOT NULL);" 2>/dev/null || true
        _interspect_ensure_mutation_guard "$_INTERSPECT_DB" || true
        # Ensure overlays directory exists (Type 1 modifications)
        mkdir -p "$(dirname "$_INTERSPECT_DB")/overlays" 2>/dev/null || true
        # Ensure durable cursor for kernel event consumer (E4.2/E4.5)
        _interspect_ensure_kernel_cursor || true
        return 0
    fi

    # Ensure directory exists (including overlays subdirectory for Type 1 modifications)
    if [[ "${INTERSPECT_PRIVATE_DB+x}" == x ]]; then
        _interspect_db_path create >/dev/null || return 1
    fi
    mkdir -p "$(dirname "$_INTERSPECT_DB")" 2>/dev/null || return 1
    mkdir -p "$(dirname "$_INTERSPECT_DB")/overlays" 2>/dev/null || true

    # Create tables + indexes + WAL mode
    sqlite3 "$_INTERSPECT_DB" <<'SQL' >/dev/null
PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=5000;

CREATE TABLE IF NOT EXISTS evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    session_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    source TEXT NOT NULL,
    source_version TEXT,
    event TEXT NOT NULL,
    override_reason TEXT,
    context TEXT NOT NULL,
    project TEXT NOT NULL,
    project_lang TEXT,
    project_type TEXT,
    source_kind TEXT NOT NULL DEFAULT 'agent' CHECK (source_kind IN ('agent','tool','pattern','skill'))
);

-- Lineage columns (added later): trace evidence back to kernel events
ALTER TABLE evidence ADD COLUMN source_event_id TEXT;
ALTER TABLE evidence ADD COLUMN source_table TEXT;
ALTER TABLE evidence ADD COLUMN raw_override_reason TEXT;
CREATE INDEX IF NOT EXISTS idx_evidence_source_event_id ON evidence(source_event_id);

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    start_ts TEXT NOT NULL,
    end_ts TEXT,
    project TEXT,
    run_id TEXT,
    source TEXT DEFAULT 'normal',
    last_skill_audit_ts TEXT
);

CREATE TABLE IF NOT EXISTS canary (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file TEXT NOT NULL,
    commit_sha TEXT NOT NULL,
    group_id TEXT,
    applied_at TEXT NOT NULL,
    window_uses INTEGER NOT NULL DEFAULT 20,
    uses_so_far INTEGER NOT NULL DEFAULT 0,
    window_expires_at TEXT,
    baseline_override_rate REAL,
    baseline_fp_rate REAL,
    baseline_finding_density REAL,
    baseline_window TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    verdict_reason TEXT,
    -- Tool-remediation baseline: JSON map of event_type → count
    -- at canary creation. NULL for agent canaries.
    baseline_pattern_counts TEXT
);

CREATE TABLE IF NOT EXISTS modifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    tier TEXT NOT NULL DEFAULT 'persistent',
    mod_type TEXT NOT NULL,
    target_file TEXT NOT NULL,
    commit_sha TEXT,
    confidence REAL NOT NULL,
    evidence_summary TEXT,
    status TEXT NOT NULL DEFAULT 'applied'
);

CREATE INDEX IF NOT EXISTS idx_evidence_session ON evidence(session_id);
CREATE INDEX IF NOT EXISTS idx_evidence_session_source ON evidence(session_id, source);
CREATE INDEX IF NOT EXISTS idx_evidence_source ON evidence(source);
CREATE INDEX IF NOT EXISTS idx_evidence_source_kind ON evidence(source_kind, source);
CREATE INDEX IF NOT EXISTS idx_evidence_project ON evidence(project);
CREATE INDEX IF NOT EXISTS idx_evidence_event ON evidence(event);
CREATE INDEX IF NOT EXISTS idx_evidence_ts ON evidence(ts);
CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions(project);
CREATE INDEX IF NOT EXISTS idx_canary_status ON canary(status);
CREATE INDEX IF NOT EXISTS idx_canary_file ON canary(file);
CREATE INDEX IF NOT EXISTS idx_canary_group_status ON canary(group_id, status);
CREATE INDEX IF NOT EXISTS idx_modifications_group ON modifications(group_id);
CREATE INDEX IF NOT EXISTS idx_modifications_status ON modifications(status);
CREATE INDEX IF NOT EXISTS idx_modifications_target ON modifications(target_file);

CREATE TABLE IF NOT EXISTS blacklist (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pattern_key TEXT NOT NULL UNIQUE,
    blacklisted_at TEXT NOT NULL,
    reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_blacklist_key ON blacklist(pattern_key);

CREATE TABLE IF NOT EXISTS canary_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    canary_id INTEGER NOT NULL,
    session_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    override_rate REAL,
    fp_rate REAL,
    finding_density REAL,
    UNIQUE(canary_id, session_id)
);
CREATE INDEX IF NOT EXISTS idx_canary_samples_canary ON canary_samples(canary_id);

CREATE TABLE IF NOT EXISTS skill_goals (
    skill_name TEXT PRIMARY KEY,
    goal_weights TEXT NOT NULL,
    classified_from TEXT NOT NULL,
    classifier_version TEXT NOT NULL,
    classified_at TEXT NOT NULL,
    skill_md_hash TEXT
);
CREATE TABLE IF NOT EXISTS skill_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    skill_name TEXT NOT NULL,
    session_id TEXT NOT NULL,
    invocation_id TEXT NOT NULL,
    signal_kind TEXT NOT NULL,
    value REAL NOT NULL,
    raw_value REAL,
    observed_at TEXT NOT NULL,
    metadata TEXT,
    UNIQUE(invocation_id, signal_kind)
);
CREATE INDEX IF NOT EXISTS idx_skill_signals_name ON skill_signals(skill_name, signal_kind);
CREATE INDEX IF NOT EXISTS idx_skill_signals_session ON skill_signals(session_id);

-- Skill canary samples: per-invocation per-signal deltas vs.
-- the pre-overlay baseline, keyed by the modifications.id that applied the
-- overlay. Deliberately SEPARATE from canary_samples (which is agent/tool-shaped:
-- override_rate/fp_rate/finding_density keyed by canary_id). per_signal_delta =
-- canary_value - baseline_value; negative = regression.
CREATE TABLE IF NOT EXISTS skill_canary_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    modification_id INTEGER NOT NULL,
    skill_name TEXT NOT NULL,
    invocation_id TEXT NOT NULL,
    signal_kind TEXT NOT NULL,
    baseline_value REAL,
    canary_value REAL NOT NULL,
    per_signal_delta REAL NOT NULL,
    observed_at TEXT NOT NULL,
    UNIQUE(modification_id, invocation_id, signal_kind)
);
CREATE INDEX IF NOT EXISTS idx_skill_canary_mod ON skill_canary_samples(modification_id);
CREATE INDEX IF NOT EXISTS idx_skill_canary_skill ON skill_canary_samples(skill_name);

CREATE TABLE IF NOT EXISTS sentinels (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
SQL
    _interspect_migrate_gate || return 1
    # Migration: add cohort columns to canary table
    # Uses $_INTERSPECT_DB (the function-scoped DB var); $db is local to *other* functions
    # and unset here. Bug fix.
    sqlite3 "$_INTERSPECT_DB" "ALTER TABLE canary ADD COLUMN project TEXT DEFAULT '';" 2>/dev/null || true
    sqlite3 "$_INTERSPECT_DB" "ALTER TABLE canary ADD COLUMN cohort_key TEXT DEFAULT '';" 2>/dev/null || true
    _interspect_ensure_mutation_guard "$_INTERSPECT_DB" || true

    # Ensure durable cursor for kernel event consumer (E4.2/E4.5)
    _interspect_ensure_kernel_cursor || true
}

# ─── Durable write helper ─────────────────────────────────────────────────────

# _interspect_sqlite_write db sql [args...]
# Wraps sqlite3 with retry on SQLITE_BUSY. 3 attempts with exponential backoff.
# Logs failures to stderr instead of silently swallowing them.
_interspect_sqlite_write() {
    local db="$1"; shift
    local sql="$1"; shift
    local attempt=0
    local max_attempts=3
    local delays=(1 2 4)
    local output=""
    local rc=0

    while [[ $attempt -lt $max_attempts ]]; do
        output=$(sqlite3 -cmd "PRAGMA busy_timeout=5000;" "$db" "$sql" "$@" 2>&1)
        rc=$?
        # Some sqlite3 builds (macOS ships one) echo the -cmd PRAGMA value as
        # a leading "5000" line — strip it so callers' stdout stays clean.
        output="${output#5000$'\n'}"
        [[ "$output" == "5000" ]] && output=""
        if [[ $rc -eq 0 ]]; then
            [[ -n "$output" ]] && echo "$output"
            return 0
        fi
        if echo "$output" | grep -qi "locked\|busy"; then
            attempt=$((attempt + 1))
            if [[ $attempt -lt $max_attempts ]]; then
                sleep "${delays[$((attempt-1))]:-4}"
            fi
        else
            # Non-contention error — don't retry
            echo "[interspect] sqlite write failed: $output (sql: ${sql:0:80})" >&2
            return "$rc"
        fi
    done

    echo "[interspect] sqlite write failed after $max_attempts attempts (BUSY): ${sql:0:80}" >&2
    return 5
}

# ─── Protected paths enforcement ─────────────────────────────────────────────

# Path to the protected-paths manifest. Relative to repo root.
_INTERSPECT_MANIFEST=".clavain/interspect/protected-paths.json"

# Load the protected-paths manifest and cache the arrays.
# Sets: _INTERSPECT_PROTECTED_PATHS, _INTERSPECT_ALLOW_LIST, _INTERSPECT_ALWAYS_PROPOSE
_interspect_load_manifest() {
    # Cache: only parse once per process
    [[ -n "${_INTERSPECT_MANIFEST_LOADED:-}" ]] && return 0
    _INTERSPECT_MANIFEST_LOADED=1

    local root
    root=$(_interspect_project_root) || {
        _INTERSPECT_PROTECTED_PATHS=()
        _INTERSPECT_ALLOW_LIST=()
        _INTERSPECT_ALWAYS_PROPOSE=()
        return 1
    }
    _INTERSPECT_PROTECTED_PATHS=()
    _INTERSPECT_ALLOW_LIST=()
    _INTERSPECT_ALWAYS_PROPOSE=()

    local manifest
    manifest=$(_interspect_project_path "$_INTERSPECT_MANIFEST" "$root") || return 1

    if [[ ! -f "$manifest" ]]; then
        echo "WARN: interspect manifest not found at ${manifest}" >&2
        return 1
    fi

    # Parse JSON arrays with jq — one pattern per line
    local line
    while IFS= read -r line; do
        [[ -n "$line" ]] && _INTERSPECT_PROTECTED_PATHS+=("$line")
    done < <(jq -r '.protected_paths[]? // empty' "$manifest" 2>/dev/null)

    while IFS= read -r line; do
        [[ -n "$line" ]] && _INTERSPECT_ALLOW_LIST+=("$line")
    done < <(jq -r '.modification_allow_list[]? // empty' "$manifest" 2>/dev/null)

    while IFS= read -r line; do
        [[ -n "$line" ]] && _INTERSPECT_ALWAYS_PROPOSE+=("$line")
    done < <(jq -r '.always_propose[]? // empty' "$manifest" 2>/dev/null)

    return 0
}

# Check if a file path matches any pattern in a glob array.
# Uses bash extended globbing for ** support.
# Args: $1 = file path (relative to repo root), $2... = glob patterns
# Returns: 0 if matches, 1 if not
_interspect_matches_any() {
    local filepath="$1"
    shift

    # Enable extended globbing for ** patterns
    local prev_extglob
    prev_extglob=$(shopt -p extglob 2>/dev/null || true)
    shopt -s extglob 2>/dev/null || true

    local pattern
    for pattern in "$@"; do
        # Convert glob pattern to a regex-like check using bash [[ == ]]
        # The [[ $str == $pattern ]] does glob matching natively
        # shellcheck disable=SC2053
        if [[ "$filepath" == $pattern ]]; then
            eval "$prev_extglob" 2>/dev/null || true
            return 0
        fi
    done

    eval "$prev_extglob" 2>/dev/null || true
    return 1
}

# Check if a path is protected (interspect CANNOT modify it).
# Args: $1 = file path relative to repo root
# Returns: 0 if protected, 1 if not
_interspect_is_protected() {
    _interspect_load_manifest || return 1
    _interspect_matches_any "$1" "${_INTERSPECT_PROTECTED_PATHS[@]}"
}

# Check if a path is in the modification allow-list (interspect CAN modify it).
# Args: $1 = file path relative to repo root
# Returns: 0 if allowed, 1 if not
_interspect_is_allowed() {
    _interspect_load_manifest || return 1
    _interspect_matches_any "$1" "${_INTERSPECT_ALLOW_LIST[@]}"
}

# Check if a path requires propose mode (even in autonomous mode).
# Args: $1 = file path relative to repo root
# Returns: 0 if always-propose, 1 if not
_interspect_is_always_propose() {
    _interspect_load_manifest || return 1
    _interspect_matches_any "$1" "${_INTERSPECT_ALWAYS_PROPOSE[@]}"
}

# Validate a target path for interspect modification.
# Must be allowed AND not protected. Prints reason on rejection.
# Args: $1 = file path relative to repo root
# Returns: 0 if valid target, 1 if rejected
_interspect_validate_target() {
    local filepath="$1"

    _interspect_load_manifest || {
        echo "REJECT: manifest not found" >&2
        return 1
    }

    # Check protected first (hard block)
    if _interspect_matches_any "$filepath" "${_INTERSPECT_PROTECTED_PATHS[@]}"; then
        echo "REJECT: ${filepath} is a protected path" >&2
        return 1
    fi

    # Check allow-list
    if ! _interspect_matches_any "$filepath" "${_INTERSPECT_ALLOW_LIST[@]}"; then
        echo "REJECT: ${filepath} is not in the modification allow-list" >&2
        return 1
    fi

    return 0
}

# ─── Evidence helpers ────────────────────────────────────────────────────────

# Next sequence number for a session.
# Args: $1 = session_id
_interspect_next_seq() {
    local session_id="$1"
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    local escaped="${session_id//\'/\'\'}"
    sqlite3 "$db" "SELECT COALESCE(MAX(seq), 0) + 1 FROM evidence WHERE session_id = '${escaped}';"
}

# ─── Confidence Gate (Counting Rules) ───────────────────────────────────────

_INTERSPECT_CONFIDENCE_JSON=".clavain/interspect/confidence.json"

# Load confidence thresholds from config. Defaults if file missing.
_interspect_load_confidence() {
    [[ -n "${_INTERSPECT_CONFIDENCE_LOADED:-}" ]] && return 0
    _INTERSPECT_CONFIDENCE_LOADED=1

    local conf=""
    if _interspect_project_root >/dev/null; then
        conf=$(_interspect_project_path "$_INTERSPECT_CONFIDENCE_JSON") || conf=""
    fi

    # Defaults from design §3.3
    _INTERSPECT_MIN_SESSIONS=3
    _INTERSPECT_MIN_DIVERSITY=2   # projects OR languages
    _INTERSPECT_MIN_EVENTS=5
    _INTERSPECT_MIN_AGENT_WRONG_PCT=80

    # Canary monitoring defaults
    _INTERSPECT_CANARY_WINDOW_USES=20
    _INTERSPECT_CANARY_WINDOW_DAYS=14
    _INTERSPECT_CANARY_MIN_BASELINE=15
    _INTERSPECT_CANARY_ALERT_PCT=20
    _INTERSPECT_CANARY_NOISE_FLOOR="0.1"

    # Autonomy mode (F6): default off — propose mode
    _INTERSPECT_AUTONOMY=false
    # Circuit breaker: max reverts before disabling autonomy for a target
    _INTERSPECT_CIRCUIT_BREAKER_MAX=3
    _INTERSPECT_CIRCUIT_BREAKER_DAYS=30
    # Rate limiter: max modifications per rolling window
    _INTERSPECT_RATE_LIMIT_MAX=5
    _INTERSPECT_RATE_LIMIT_HOURS=24

    if [[ -f "$conf" ]]; then
        _INTERSPECT_MIN_SESSIONS=$(jq -r '.min_sessions // 3' "$conf")
        _INTERSPECT_MIN_DIVERSITY=$(jq -r '.min_diversity // 2' "$conf")
        _INTERSPECT_MIN_EVENTS=$(jq -r '.min_events // 5' "$conf")
        _INTERSPECT_MIN_AGENT_WRONG_PCT=$(jq -r '.min_agent_wrong_pct // 80' "$conf")

        # Canary monitoring thresholds (§canary PRD F5)
        _INTERSPECT_CANARY_WINDOW_USES=$(jq -r '.canary_window_uses // 20' "$conf")
        _INTERSPECT_CANARY_WINDOW_DAYS=$(jq -r '.canary_window_days // 14' "$conf")
        _INTERSPECT_CANARY_MIN_BASELINE=$(jq -r '.canary_min_baseline // 15' "$conf")
        _INTERSPECT_CANARY_ALERT_PCT=$(jq -r '.canary_alert_pct // 20' "$conf")
        _INTERSPECT_CANARY_NOISE_FLOOR=$(jq -r '.canary_noise_floor // 0.1' "$conf")

        # Autonomy mode (F6)
        local autonomy_val
        autonomy_val=$(jq -r '.autonomy // false' "$conf")
        [[ "$autonomy_val" == "true" ]] && _INTERSPECT_AUTONOMY=true || _INTERSPECT_AUTONOMY=false

        # Circuit breaker thresholds (F6)
        _INTERSPECT_CIRCUIT_BREAKER_MAX=$(jq -r '.circuit_breaker_max // 3' "$conf")
        _INTERSPECT_CIRCUIT_BREAKER_DAYS=$(jq -r '.circuit_breaker_days // 30' "$conf")

        # Rate limiter
        _INTERSPECT_RATE_LIMIT_MAX=$(jq -r '.rate_limit_max // 5' "$conf")
        _INTERSPECT_RATE_LIMIT_HOURS=$(jq -r '.rate_limit_hours // 24' "$conf")
    fi

    # Bounds-check canary config (review P0-3: prevent unbounded SQL LIMIT values)
    _interspect_clamp_int() {
        local val="$1" lo="$2" hi="$3" default="$4"
        # Non-numeric → default
        [[ "$val" =~ ^[0-9]+$ ]] || { printf '%s' "$default"; return; }
        (( val < lo )) && val=$lo
        (( val > hi )) && val=$hi
        printf '%s' "$val"
    }
    _INTERSPECT_CANARY_WINDOW_USES=$(_interspect_clamp_int "${_INTERSPECT_CANARY_WINDOW_USES:-20}" 1 1000 20)
    _INTERSPECT_CANARY_WINDOW_DAYS=$(_interspect_clamp_int "${_INTERSPECT_CANARY_WINDOW_DAYS:-14}" 1 365 14)
    _INTERSPECT_CANARY_MIN_BASELINE=$(_interspect_clamp_int "${_INTERSPECT_CANARY_MIN_BASELINE:-15}" 1 1000 15)
    _INTERSPECT_CANARY_ALERT_PCT=$(_interspect_clamp_int "${_INTERSPECT_CANARY_ALERT_PCT:-20}" 1 100 20)
    # Noise floor is a float — validate with awk
    if ! awk "BEGIN{v=${_INTERSPECT_CANARY_NOISE_FLOOR:-0.1}+0; exit (v>0 && v<10)?0:1}" 2>/dev/null; then
        _INTERSPECT_CANARY_NOISE_FLOOR="0.1"
    fi

    # Circuit breaker bounds (F6)
    _INTERSPECT_CIRCUIT_BREAKER_MAX=$(_interspect_clamp_int "${_INTERSPECT_CIRCUIT_BREAKER_MAX:-3}" 1 100 3)
    _INTERSPECT_CIRCUIT_BREAKER_DAYS=$(_interspect_clamp_int "${_INTERSPECT_CIRCUIT_BREAKER_DAYS:-30}" 1 365 30)

    # Rate limiter bounds
    _INTERSPECT_RATE_LIMIT_MAX=$(_interspect_clamp_int "${_INTERSPECT_RATE_LIMIT_MAX:-5}" 1 50 5)
    _INTERSPECT_RATE_LIMIT_HOURS=$(_interspect_clamp_int "${_INTERSPECT_RATE_LIMIT_HOURS:-24}" 1 168 24)
}

# Classify a pattern. Args: $1=event_count $2=session_count $3=project_count
# Output: "ready", "growing", or "emerging"
_interspect_classify_pattern() {
    _interspect_load_confidence
    local events="$1" sessions="$2" projects="$3"
    local met=0

    (( sessions >= _INTERSPECT_MIN_SESSIONS )) && (( met++ ))
    (( projects >= _INTERSPECT_MIN_DIVERSITY )) && (( met++ ))
    (( events >= _INTERSPECT_MIN_EVENTS )) && (( met++ ))

    if (( met == 3 )); then echo "ready"
    elif (( met >= 1 )); then echo "growing"
    else echo "emerging"
    fi
}

# Shared eligibility predicate for routing, calibration, overlays and baselines.
# Optional SQL alias is internal, never a caller-supplied identity.
_interspect_eligible_sql() {
    local p="${1:-}"
    [[ -z "$p" || "$p" =~ ^[a-zA-Z_][a-zA-Z0-9_]*$ ]] || return 1
    [[ -z "$p" ]] || p="${p}."
    printf "(COALESCE(%squarantine_until,0) <= CAST(strftime('%%s','now') AS INTEGER) AND (%slow_confidence=0 OR (%slow_confidence=1 AND %sgate_version=2 AND %scorroborated_at>0 AND %squarantine_until=0)))" "$p" "$p" "$p" "$p" "$p" "$p"
}

# Finished-session sampling runs before ordinary time quarantine expires.
# It may count normal telemetry, but never a held low-confidence finding.
_interspect_sample_eligible_sql() {
    printf '(low_confidence=0 OR (low_confidence=1 AND gate_version=2 AND corroborated_at>0 AND quarantine_until=0))'
}

# A derived signal needs the same eligible invocation, skill AND session.
# Keep byte-identical to Python skill_signal_eligible_sql; alias is internal.
_interspect_skill_signal_eligible_sql() {
    local s="${1:-s}"
    [[ "$s" =~ ^[a-zA-Z_][a-zA-Z0-9_]*$ ]] || return 1
    printf "EXISTS (SELECT 1 FROM evidence e WHERE e.source_event_id=%s.invocation_id AND e.source=%s.skill_name AND e.session_id=%s.session_id AND e.source_kind='skill' AND e.event='skill_invocation' AND %s)" "$s" "$s" "$s" "$(_interspect_eligible_sql e)"
}

# Samples have no session column: recover it from the matching collected
# signal, then require that signal's complete eligible invocation tuple.
_interspect_skill_canary_eligible_sql() {
    local c="${1:-c}"
    [[ "$c" =~ ^[a-zA-Z_][a-zA-Z0-9_]*$ ]] || return 1
    printf "EXISTS (SELECT 1 FROM skill_signals ss WHERE ss.invocation_id=%s.invocation_id AND ss.skill_name=%s.skill_name AND ss.signal_kind=%s.signal_kind AND %s)" "$c" "$c" "$c" "$(_interspect_skill_signal_eligible_sql ss)"
}

# Query all patterns and classify. Output: pipe-delimited rows.
# Format: source|event|override_reason|event_count|session_count|project_count|classification
_interspect_get_classified_patterns() {
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    [[ -f "$db" ]] || return 1
    _interspect_load_confidence

    # Query with normalization: merge interflux:fd-X and interflux:review:fd-X
    # into fd-X for routing-eligible patterns. Non-fd-* sources pass through unchanged.
    # Quarantine filter: exclude evidence still within quarantine period (rsj.1.4).
    sqlite3 -separator '|' "$db" "
        SELECT
            CASE
                WHEN gate_version = 2 THEN gate_source
                WHEN source LIKE 'interflux:review:fd-%' THEN SUBSTR(source, 19)
                WHEN source LIKE 'interflux:fd-%' THEN SUBSTR(source, 11)
                ELSE source
            END as norm_source,
            event, COALESCE(override_reason,''),
            COUNT(*) as ec, COUNT(DISTINCT COALESCE(gate_session, session_id)) as sc,
            COUNT(DISTINCT project) as pc
        FROM evidence
        WHERE $(_interspect_eligible_sql)
        GROUP BY norm_source, event, override_reason
        HAVING COUNT(*) >= 2 ORDER BY ec DESC;
    " | while IFS='|' read -r src evt reason ec sc pc; do
        local cls
        cls=$(_interspect_classify_pattern "$ec" "$sc" "$pc")
        echo "${src}|${evt}|${reason}|${ec}|${sc}|${pc}|${cls}"
    done
}

# ─── Agent Name Normalization ────────────────────────────────────────────────

# Normalize agent source names to canonical fd-* format for routing.
# Strips interflux: and interflux:review: prefixes.
# Non-fd-* names pass through unchanged.
# Args: $1=source_name
# Output: normalized name on stdout
_interspect_normalize_agent_name() {
    local name="$1"
    # Strip interflux:review: prefix first (more specific)
    name="${name#interflux:review:}"
    # Strip interflux: prefix
    name="${name#interflux:}"
    printf '%s' "$name"
}

# ─── SQL Safety Helpers ──────────────────────────────────────────────────────

# Escape a string for safe use in sqlite3 single-quoted values.
# Handles single quotes, backslashes, and strips control characters.
# All SQL queries in routing override code MUST use this helper.
_interspect_sql_escape() {
    local val="$1"
    val="${val//\\/\\\\}"           # Escape backslashes first
    val="${val//\'/\'\'}"           # Then single quotes
    printf '%s' "$val" | tr -d '\000-\037\177'  # Strip control chars
}

# Validate agent name format. Rejects anything that isn't fd-<lowercase-name>.
# Args: $1=agent_name
# Returns: 0 if valid, 1 if not
_interspect_validate_agent_name() {
    local agent="$1"
    if [[ ! "$agent" =~ ^fd-[a-z][a-z0-9-]*$ ]]; then
        echo "ERROR: Invalid agent name '${agent}'. Must match fd-<name> (lowercase, hyphens only)." >&2
        return 1
    fi
    return 0
}

# ─── Routing Override Helpers ────────────────────────────────────────────────

# Check if a pattern is routing-eligible (for exclusion proposals).
# Args: $1=agent_name
# Returns: 0 if routing-eligible, 1 if not
# Output: "eligible" or "not_eligible:<reason>"
_interspect_is_routing_eligible() {
    _interspect_load_confidence
    local agent="$1"
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"

    # Normalize agent name (accept interflux:fd-* format, convert to fd-*)
    agent=$(_interspect_normalize_agent_name "$agent")

    # Validate normalized agent name format
    if ! _interspect_validate_agent_name "$agent"; then
        echo "not_eligible:invalid_agent_name"
        return 1
    fi

    local escaped
    escaped=$(_interspect_sql_escape "$agent")

    # Validate config loaded
    if [[ -z "${_INTERSPECT_MIN_AGENT_WRONG_PCT:-}" ]]; then
        echo "not_eligible:config_load_failed"
        return 1
    fi

    # Check blacklist
    local blacklisted
    blacklisted=$(sqlite3 "$db" "SELECT COUNT(*) FROM blacklist WHERE pattern_key = '${escaped}';")
    if (( blacklisted > 0 )); then
        echo "not_eligible:blacklisted"
        return 1
    fi

    # Get agent_wrong percentage — query all name variants (fd-X, interflux:fd-X, interflux:review:fd-X)
    # Include both manual overrides and disagreement-pipeline overrides
    # Quarantine filter: exclude evidence still within quarantine period (rsj.1.4)
    local total wrong pct
    local _qf="AND $(_interspect_eligible_sql) AND source_kind = 'agent'"
    total=$(sqlite3 "$db" "SELECT COUNT(*) FROM evidence WHERE (COALESCE(gate_source, source) = '${escaped}' OR source = 'interflux:${escaped}' OR source = 'interflux:review:${escaped}') AND event IN ('override', 'disagreement_override') ${_qf};")
    wrong=$(sqlite3 "$db" "SELECT COUNT(*) FROM evidence WHERE (COALESCE(gate_source, source) = '${escaped}' OR source = 'interflux:${escaped}' OR source = 'interflux:review:${escaped}') AND event IN ('override', 'disagreement_override') AND override_reason IN ('agent_wrong', 'severity_miscalibrated') ${_qf};")

    if (( total == 0 )); then
        echo "not_eligible:no_override_events"
        return 1
    fi

    pct=$(( wrong * 100 / total ))
    if (( pct < _INTERSPECT_MIN_AGENT_WRONG_PCT )); then
        echo "not_eligible:agent_wrong_pct=${pct}%<${_INTERSPECT_MIN_AGENT_WRONG_PCT}%"
        return 1
    fi

    echo "eligible"
    return 0
}

# Get agents eligible for routing override proposals.
# Filters classified patterns for: ready + routing-eligible + not already overridden.
# Output: pipe-delimited rows: agent|event_count|session_count|project_count|agent_wrong_pct
# Note: _interspect_is_routing_eligible handles multi-variant source names
#       (fd-X, interflux:fd-X, interflux:review:fd-X) so pct is always correct.
_interspect_get_routing_eligible() {
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    [[ -f "$db" ]] || return 0

    _interspect_load_confidence

    local -A seen_agents
    _interspect_get_classified_patterns | while IFS='|' read -r src evt reason ec sc pc cls; do
        # Only "ready" patterns with override/agent_wrong events
        [[ "$cls" == "ready" ]] || continue
        [[ "$evt" == "override" ]] || continue
        [[ "$reason" == "agent_wrong" ]] || continue

        # Dedup: only emit each agent once (first ready+agent_wrong row wins)
        [[ -z "${seen_agents[$src]+x}" ]] || continue
        seen_agents[$src]=1

        # Must be a valid fd-* agent
        _interspect_validate_agent_name "$src" 2>/dev/null || continue

        # Check routing eligibility (blacklist + >=80% wrong via multi-variant query)
        local eligible_result
        eligible_result=$(_interspect_is_routing_eligible "$src")
        [[ "$eligible_result" == "eligible" ]] || continue

        # Skip if already overridden (exclude or propose)
        if _interspect_override_exists "$src"; then
            continue
        fi

        # Get pct from multi-variant query (same as _interspect_is_routing_eligible uses)
        # Quarantine filter: exclude evidence still within quarantine period (rsj.1.4)
        local escaped
        escaped=$(_interspect_sql_escape "$src")
        local total wrong pct
        local _qf="AND $(_interspect_eligible_sql) AND source_kind = 'agent'"
        total=$(sqlite3 "$db" "SELECT COUNT(*) FROM evidence WHERE (COALESCE(gate_source, source) = '${escaped}' OR source = 'interflux:${escaped}' OR source = 'interflux:review:${escaped}') AND event IN ('override', 'disagreement_override') ${_qf};")
        wrong=$(sqlite3 "$db" "SELECT COUNT(*) FROM evidence WHERE (COALESCE(gate_source, source) = '${escaped}' OR source = 'interflux:${escaped}' OR source = 'interflux:review:${escaped}') AND event IN ('override', 'disagreement_override') AND override_reason IN ('agent_wrong', 'severity_miscalibrated') ${_qf};")
        pct=$(( total > 0 ? wrong * 100 / total : 0 ))

        echo "${src}|${ec}|${sc}|${pc}|${pct}"
    done
}

# Get agents eligible for prompt tuning overlay proposals.
# Filters for: has at least one "ready" row + 40-<routing_threshold>% agent_wrong + not overlaid.
# Accumulates ALL override rows (not just "ready") for correct pct denominator.
# Output: pipe-delimited rows: agent|event_count|session_count|project_count|agent_wrong_pct
_interspect_get_overlay_eligible() {
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    [[ -f "$db" ]] || return 0

    _interspect_load_confidence

    # Accumulate ALL override events per agent (not just "ready"),
    # but track which agents have at least one "ready" row.
    local -A agent_total agent_wrong agent_sessions agent_projects agent_has_ready
    while IFS='|' read -r src evt reason ec sc pc cls; do
        [[ "$evt" == "override" ]] || continue
        _interspect_validate_agent_name "$src" 2>/dev/null || continue

        # Accumulate totals using +=
        agent_total[$src]=$(( ${agent_total[$src]:-0} + ec ))
        if [[ "$reason" == "agent_wrong" ]]; then
            agent_wrong[$src]=$(( ${agent_wrong[$src]:-0} + ec ))
        fi
        # Track max sessions/projects across rows
        if (( sc > ${agent_sessions[$src]:-0} )); then
            agent_sessions[$src]=$sc
        fi
        if (( pc > ${agent_projects[$src]:-0} )); then
            agent_projects[$src]=$pc
        fi
        # Track if any row for this agent is "ready"
        if [[ "$cls" == "ready" ]]; then
            agent_has_ready[$src]=1
        fi
    done < <(_interspect_get_classified_patterns)

    local src
    for src in "${!agent_total[@]}"; do
        # Must have at least one "ready"-classified row
        [[ "${agent_has_ready[$src]:-}" == "1" ]] || continue

        local total=${agent_total[$src]}
        local wrong=${agent_wrong[$src]:-0}
        (( total > 0 )) || continue

        local pct=$(( wrong * 100 / total ))

        # Overlay band: 40% to below routing threshold (config-driven)
        (( pct >= 40 && pct < _INTERSPECT_MIN_AGENT_WRONG_PCT )) || continue

        # Skip if already has routing override
        if _interspect_override_exists "$src"; then
            continue
        fi

        echo "${src}|${agent_total[$src]}|${agent_sessions[$src]}|${agent_projects[$src]}|${pct}"
    done
}

# Check if an agent is cross-cutting (structural coverage agents).
# Cross-cutting agents get extra safety gates in the propose flow —
# they provide foundational review coverage that should not be silently excluded.
# This list is intentionally static and NOT derived from the agent registry or DB.
# Source of truth: the plugin docs "7 core review agents" — these 4 are the
# structural subset (architecture, quality, safety, correctness) vs domain-specific
# (user-product, performance, game-design).
# When adding or reclassifying agents, update this list AND the /interspect:interspect-propose
# command spec (os/clavain/commands/interspect-propose.md).
# Args: $1=agent_name
# Returns: 0 if cross-cutting, 1 if not
_interspect_is_cross_cutting() {
    local agent="$1"
    case "$agent" in
        fd-architecture|fd-quality|fd-safety|fd-correctness) return 0 ;;
        *) return 1 ;;
    esac
}

# Validate FLUX_ROUTING_OVERRIDES_PATH is safe (relative, no traversal).
# Returns: 0 if safe, 1 if not
_interspect_validate_overrides_path() {
    local filepath="$1"
    if [[ "$filepath" == /* ]]; then
        echo "ERROR: FLUX_ROUTING_OVERRIDES_PATH must be relative (got: ${filepath})" >&2
        return 1
    fi
    if [[ "$filepath" == *../* ]] || [[ "$filepath" == */../* ]] || [[ "$filepath" == .. ]]; then
        echo "ERROR: FLUX_ROUTING_OVERRIDES_PATH must not contain '..' (got: ${filepath})" >&2
        return 1
    fi
    # Without a project root no caller reads or writes the file.
    _interspect_project_root >/dev/null || return 0
    while [[ "$filepath" == ./* ]]; do filepath="${filepath#./}"; done
    _interspect_project_path "$filepath" >/dev/null
}

# Read routing-overrides.json. Returns JSON or empty structure.
# Uses optimistic locking: accepts TOCTOU race for reads (dedup at write time).
# Args: none (uses FLUX_ROUTING_OVERRIDES_PATH or default)
_interspect_read_routing_overrides() {
    local root
    root=$(_interspect_project_root) || {
        echo '{"version":1,"overrides":[]}'
        return 0
    }
    local filepath="${FLUX_ROUTING_OVERRIDES_PATH:-.claude/routing-overrides.json}"

    # Path traversal protection
    if ! _interspect_validate_overrides_path "$filepath"; then
        echo '{"version":1,"overrides":[]}'
        return 1
    fi

    local fullpath="${root}/${filepath}"

    if [[ ! -f "$fullpath" ]]; then
        echo '{"version":1,"overrides":[]}'
        return 0
    fi

    # Parse JSON
    local content
    if ! content=$(jq '.' "$fullpath" 2>/dev/null); then
        echo "WARN: ${filepath} is malformed JSON" >&2
        echo '{"version":1,"overrides":[]}'
        return 1
    fi

    # Validate version
    local version
    version=$(echo "$content" | jq -r '.version // empty')
    if [[ -z "$version" ]] || (( version > 1 )); then
        echo "WARN: ${filepath} has unsupported version (${version:-missing}), ignoring" >&2
        echo '{"version":1,"overrides":[]}'
        return 1
    fi

    # Validate overrides is array
    if ! echo "$content" | jq -e '.overrides | type == "array"' >/dev/null 2>&1; then
        echo "WARN: ${filepath} .overrides is not an array, ignoring" >&2
        echo '{"version":1,"overrides":[]}'
        return 1
    fi

    # Warn about entries missing required fields (non-blocking)
    local missing_count
    missing_count=$(echo "$content" | jq '[.overrides[] | select(.agent == null or .action == null)] | length')
    if (( missing_count > 0 )); then
        echo "WARN: ${filepath} has ${missing_count} override(s) missing agent or action field" >&2
    fi

    echo "$content"
}

# Read routing-overrides.json under shared flock (for status display).
# Prevents torn reads during concurrent apply operations.
_interspect_read_routing_overrides_locked() {
    local root
    root=$(_interspect_project_root) || {
        echo '{"version":1,"overrides":[]}'
        return 0
    }
    local lockfile
    lockfile=$(_interspect_project_path ".clavain/interspect/.git-lock" "$root") || {
        echo '{"version":1,"overrides":[]}'
        return 1
    }

    mkdir -p "${lockfile%/*}" 2>/dev/null || true

    if _interspect_have_flock; then
        (
            # Shared lock allows concurrent reads, blocks on exclusive write lock.
            # Timeout 1s: if lock unavailable, fall back to unlocked read.
            if ! flock -s -w 1 9; then
                echo "WARN: Override file locked (apply in progress). Showing latest available data." >&2
            fi
            _interspect_read_routing_overrides
        ) 9>"$lockfile"
    else
        # mkdir fallback has no shared mode: briefly take the exclusive lock,
        # degrading to an unlocked read after 1s (same posture as above).
        if _interspect_mkdir_lock_acquire "$lockfile" 1; then
            local rc=0
            ( _interspect_read_routing_overrides ) || rc=$?
            _interspect_mkdir_lock_release "$lockfile"
            return $rc
        fi
        echo "WARN: Override file locked (apply in progress). Showing latest available data." >&2
        _interspect_read_routing_overrides
    fi
}

# Write routing-overrides.json atomically (call inside _interspect_flock_git).
# Uses temp file + rename for crash safety.
# Args: $1=JSON content to write
_interspect_write_routing_overrides() {
    local content="$1"
    local root
    root=$(_interspect_project_root) || return 1
    local filepath="${FLUX_ROUTING_OVERRIDES_PATH:-.claude/routing-overrides.json}"

    if ! _interspect_validate_overrides_path "$filepath"; then
        return 1
    fi

    local fullpath="${root}/${filepath}"

    mkdir -p "$(dirname "$fullpath")" 2>/dev/null || true

    # Atomic write: temp file + rename
    local tmpfile="${fullpath}.tmp.$$"
    rm -f -- "$tmpfile"  # a link left here would redirect the write
    echo "$content" | jq '.' > "$tmpfile"

    # Validate before replacing
    if ! jq -e '.' "$tmpfile" >/dev/null 2>&1; then
        rm -f "$tmpfile"
        echo "ERROR: Write produced invalid JSON, aborted" >&2
        return 1
    fi

    mv "$tmpfile" "$fullpath"
}

# Check if an override exists for an agent.
# Args: $1=agent_name
# Returns: 0 if exists, 1 if not
_interspect_override_exists() {
    local agent="$1"
    local current
    current=$(_interspect_read_routing_overrides)
    echo "$current" | jq -e --arg agent "$agent" '.overrides[] | select(.agent == $agent)' >/dev/null 2>&1
}

# ─── Apply Routing Override ──────────────────────────────────────────────────

# Apply a routing override. Handles the full read-modify-write-commit-record flow.
# All operations (file write, git commit, DB inserts) run inside flock for atomicity.
# Args: $1=agent_name $2=reason $3=evidence_ids_json $4=created_by (default "interspect")
# Returns: 0 on success, 1 on failure
_interspect_apply_routing_override() {
    local agent="$1"
    local reason="$2"
    local evidence_ids="${3:-[]}"
    local created_by="${4:-interspect}"
    local scope_json="${5:-}"  # Optional JSON scope object (F5: manual override)

    # --- Pre-flock validation (fast-fail) ---

    # Validate agent name format (prevents injection + catches typos)
    if ! _interspect_validate_agent_name "$agent"; then
        return 1
    fi

    # Validate scope_json if provided
    if [[ -n "$scope_json" ]]; then
        if ! printf '%s\n' "$scope_json" | jq -e 'type == "object"' >/dev/null 2>&1; then
            echo "ERROR: scope must be a JSON object (got: ${scope_json})" >&2
            return 1
        fi
    fi

    # Validate evidence_ids is a JSON array
    if ! printf '%s\n' "$evidence_ids" | jq -e 'type == "array"' >/dev/null 2>&1; then
        echo "ERROR: evidence_ids must be a JSON array (got: ${evidence_ids})" >&2
        return 1
    fi

    local root
    root=$(_interspect_project_root) || return 1
    local filepath="${FLUX_ROUTING_OVERRIDES_PATH:-.claude/routing-overrides.json}"

    # Validate path (no traversal)
    if ! _interspect_validate_overrides_path "$filepath"; then
        return 1
    fi

    local fullpath="${root}/${filepath}"

    # Validate target path is in modification allow-list
    if ! _interspect_validate_target "$filepath"; then
        echo "ERROR: ${filepath} is not an allowed modification target" >&2
        return 1
    fi

    # --- Write commit message to temp file (avoids shell injection) ---

    local commit_msg_file
    commit_msg_file=$(mktemp)
    printf '[interspect] Exclude %s from flux-drive triage\n\nReason: %s\nEvidence: %s\nCreated-by: %s\n' \
        "$agent" "$reason" "$evidence_ids" "$created_by" > "$commit_msg_file"

    # --- DB path for use inside flock ---
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"

    # --- Entire read-modify-write-commit-record inside flock ---
    local flock_output
    flock_output=$(_interspect_flock_git _interspect_apply_override_locked \
        "$root" "$filepath" "$fullpath" "$agent" "$reason" \
        "$evidence_ids" "$created_by" "$commit_msg_file" "$db" "$scope_json")

    local exit_code=$?
    rm -f "$commit_msg_file"

    if (( exit_code != 0 )); then
        echo "ERROR: Could not apply routing override. Check git status and retry." >&2
        echo "$flock_output" >&2
        return 1
    fi

    # Parse output from locked function
    local commit_sha
    commit_sha=$(echo "$flock_output" | tail -1)

    echo "SUCCESS: Excluded ${agent}. Commit: ${commit_sha}"
    echo "Canary monitoring active. Run /interspect:interspect-status after 5-10 sessions to check impact."
    echo "To undo: /interspect:interspect-revert ${agent}"
    return 0
}

# Inner function called under flock. Do NOT call directly.
# All arguments are positional to avoid quote-nesting hell.
_interspect_apply_override_locked() {
    set -e
    local root="$1" filepath="$2" fullpath="$3" agent="$4"
    local reason="$5" evidence_ids="$6" created_by="$7"
    local commit_msg_file="$8" db="$9" scope_json="${10:-}"

    local created
    created=$(date -u +%Y-%m-%dT%H:%M:%SZ)

    # 1. Read current file
    local current
    if [[ -f "$fullpath" ]]; then
        current=$(jq '.' "$fullpath" 2>/dev/null || echo '{"version":1,"overrides":[]}')
    else
        current='{"version":1,"overrides":[]}'
    fi

    # 2. Dedup check (inside lock — TOCTOU-safe)
    local is_new=1
    if echo "$current" | jq -e --arg agent "$agent" '.overrides[] | select(.agent == $agent)' >/dev/null 2>&1; then
        echo "INFO: Override for ${agent} already exists, updating metadata." >&2
        is_new=0
    fi

    # 3. Compute confidence from evidence (inside lock — TOCTOU-safe)
    local escaped_agent
    escaped_agent=$(_interspect_sql_escape "$agent")
    _interspect_load_confidence
    local total wrong confidence
    total=$(sqlite3 "$db" "SELECT COUNT(*) FROM evidence WHERE COALESCE(gate_source, source) = '${escaped_agent}' AND source_kind = 'agent' AND event IN ('override', 'disagreement_override') AND $(_interspect_eligible_sql);")
    wrong=$(sqlite3 "$db" "SELECT COUNT(*) FROM evidence WHERE COALESCE(gate_source, source) = '${escaped_agent}' AND source_kind = 'agent' AND event IN ('override', 'disagreement_override') AND override_reason IN ('agent_wrong', 'severity_miscalibrated') AND $(_interspect_eligible_sql);")
    if (( total > 0 )); then
        confidence=$(awk -v w="$wrong" -v t="$total" 'BEGIN {printf "%.2f", w/t}')
    else
        confidence="1.0"
    fi

    # 4. Build canary snapshot for JSON (DB remains authoritative for live state)
    local canary_window_uses="${_INTERSPECT_CANARY_WINDOW_USES:-20}"
    local canary_expires_at
    canary_expires_at=$(date -u -d "+${_INTERSPECT_CANARY_WINDOW_DAYS:-14} days" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null \
        || date -u -v+"${_INTERSPECT_CANARY_WINDOW_DAYS:-14}"d +%Y-%m-%dT%H:%M:%SZ 2>/dev/null)

    local canary_json="null"
    if [[ -n "$canary_expires_at" ]]; then
        canary_json=$(jq -n \
            --arg status "active" \
            --argjson window_uses "$canary_window_uses" \
            --arg expires_at "$canary_expires_at" \
            '{status:$status,window_uses:$window_uses,expires_at:$expires_at}')
    fi

    # 5. Build new override using jq --arg (no shell interpolation)
    local scope_arg="null"
    [[ -n "$scope_json" ]] && scope_arg="$scope_json"

    local new_override
    new_override=$(jq -n \
        --arg agent "$agent" \
        --arg action "exclude" \
        --arg reason "$reason" \
        --argjson evidence_ids "$evidence_ids" \
        --arg created "$created" \
        --arg created_by "$created_by" \
        --argjson confidence "$confidence" \
        --argjson canary "$canary_json" \
        --argjson scope "$scope_arg" \
        '{agent:$agent,action:$action,reason:$reason,evidence_ids:$evidence_ids,created:$created,created_by:$created_by,confidence:$confidence} + (if $canary != null then {canary:$canary} else {} end) + (if $scope != null then {scope:$scope} else {} end)')

    # 6. Merge (unique_by deduplicates, last write wins for metadata)
    local merged
    merged=$(echo "$current" | jq --argjson override "$new_override" \
        '.overrides = (.overrides + [$override] | unique_by(.agent))')

    # 7. Atomic write (temp + rename)
    mkdir -p "$(dirname "$fullpath")" 2>/dev/null || true
    local tmpfile="${fullpath}.tmp.$$"
    echo "$merged" | jq '.' > "$tmpfile"

    if ! jq -e '.' "$tmpfile" >/dev/null 2>&1; then
        rm -f "$tmpfile"
        echo "ERROR: Write produced invalid JSON, aborted" >&2
        return 1
    fi
    mv "$tmpfile" "$fullpath"

    # 8. Git add + commit (using _interspect_git -C and -F for commit message — no cwd side effect or injection)
    _interspect_git -C "$root" add "$filepath"
    if ! _interspect_git -C "$root" commit --no-verify -F "$commit_msg_file"; then
        # Rollback: unstage THEN restore working tree
        _interspect_git -C "$root" reset HEAD -- "$filepath" 2>/dev/null || true
        _interspect_git -C "$root" restore "$filepath" 2>/dev/null || _interspect_git -C "$root" checkout -- "$filepath" 2>/dev/null || true
        echo "ERROR: Git commit failed. Override not applied." >&2
        return 1
    fi

    local commit_sha
    commit_sha=$(_interspect_git -C "$root" rev-parse HEAD)

    # 9. DB inserts INSIDE flock (atomicity with git commit)
    escaped_reason=$(_interspect_sql_escape "$reason")

    # Only insert modification + canary for genuinely NEW overrides
    if (( is_new == 1 )); then
        local ts
        ts=$(date -u +%Y-%m-%dT%H:%M:%SZ)

        # Check for overlapping canaries (cohort-scoped overlap blocking)
        local overlap_result
        overlap_result=$(_interspect_check_canary_overlap "$agent" "") || true
        case "${overlap_result%%|*}" in
            BLOCK)
                echo "ERROR: ${overlap_result#*|}" >&2
                return 1
                ;;
            WARN)
                echo "WARN: ${overlap_result#*|}" >&2
                ;;
            OK) ;;
            *)
                echo "WARN: Overlap check returned unexpected result: ${overlap_result}" >&2
                ;;
        esac

        # Modification record (confidence from evidence computation above)
        _interspect_sqlite_write "$db" "INSERT INTO modifications (group_id, ts, tier, mod_type, target_file, commit_sha, confidence, evidence_summary, status)
            VALUES ('${escaped_agent}', '${ts}', 'persistent', 'routing', '${filepath}', '${commit_sha}', ${confidence}, '${escaped_reason}', 'applied');"

        # Canary record — baseline + INSERT (agent-scoped)
        _interspect_create_canary_record "$db" "$filepath" "$escaped_agent" "$commit_sha" "$ts" "$agent" "$agent"
    else
        echo "INFO: Metadata updated for existing override. No new canary." >&2
    fi

    # 10. Output commit SHA (last line, captured by caller)
    echo "$commit_sha"
}

# ─── Propose Routing Override ────────────────────────────────────────────────

# Write a "propose" entry to routing-overrides.json.
# Proposals are informational — flux-drive shows them in triage but does NOT exclude.
# No canary monitoring or modification record (lighter than apply_routing_override).
# Args: $1=agent_name $2=reason $3=evidence_ids_json $4=created_by
# Returns: 0 on success (including dedup skip), 1 on failure
_interspect_apply_propose() {
    local agent="$1"
    local reason="$2"
    local evidence_ids="${3:-[]}"
    local created_by="${4:-interspect}"

    # Pre-flock validation
    if ! _interspect_validate_agent_name "$agent"; then
        return 1
    fi
    if ! printf '%s\n' "$evidence_ids" | jq -e 'type == "array"' >/dev/null 2>&1; then
        echo "ERROR: evidence_ids must be a JSON array (got: ${evidence_ids})" >&2
        return 1
    fi

    local root
    root=$(_interspect_project_root) || return 1
    local filepath="${FLUX_ROUTING_OVERRIDES_PATH:-.claude/routing-overrides.json}"

    if ! _interspect_validate_overrides_path "$filepath"; then
        return 1
    fi

    local fullpath="${root}/${filepath}"

    if ! _interspect_validate_target "$filepath"; then
        echo "ERROR: ${filepath} is not an allowed modification target" >&2
        return 1
    fi

    # Sanitize reason to prevent credential leakage and control chars in commit message
    local sanitized_reason
    sanitized_reason=$(_interspect_sanitize "$reason" 500)

    local commit_msg_file
    commit_msg_file=$(mktemp)
    printf '[interspect] Propose excluding %s from flux-drive triage\n\nReason: %s\nEvidence: %s\nCreated-by: %s\n' \
        "$agent" "$sanitized_reason" "$evidence_ids" "$created_by" > "$commit_msg_file"

    local flock_output
    flock_output=$(_interspect_flock_git _interspect_apply_propose_locked \
        "$root" "$filepath" "$fullpath" "$agent" "$sanitized_reason" \
        "$evidence_ids" "$created_by" "$commit_msg_file")

    local exit_code=$?
    rm -f "$commit_msg_file"

    # Exit code 2 = dedup skip (already exists), not an error
    if (( exit_code == 2 )); then
        echo "INFO: Override for ${agent} already exists. Skipping."
        return 0
    fi

    if (( exit_code != 0 )); then
        echo "ERROR: Could not write proposal. Check git status and retry." >&2
        echo "$flock_output" >&2
        return 1
    fi

    local commit_sha
    commit_sha=$(echo "$flock_output" | tail -1)

    echo "SUCCESS: Proposed excluding ${agent}. Commit: ${commit_sha}"
    echo "Visible in /interspect:interspect-status and flux-drive triage notes."
    echo "To apply: /interspect:interspect-approve ${agent} (or re-run /interspect:interspect-propose)"
    return 0
}

# Inner function called under flock. Do NOT call directly.
_interspect_apply_propose_locked() {
    set -e
    local root="$1" filepath="$2" fullpath="$3" agent="$4"
    local reason="$5" evidence_ids="$6" created_by="$7"
    local commit_msg_file="$8"

    local created
    created=$(date -u +%Y-%m-%dT%H:%M:%SZ)

    # 1. Read current file
    local current
    if [[ -f "$fullpath" ]]; then
        current=$(jq '.' "$fullpath" 2>/dev/null || echo '{"version":1,"overrides":[]}')
    else
        current='{"version":1,"overrides":[]}'
    fi

    # 2. Dedup check (inside lock — TOCTOU-safe)
    #    Exit code 2 = skip (already exists). Caller handles this distinctly from error (1).
    if echo "$current" | jq -e --arg agent "$agent" '.overrides[] | select(.agent == $agent)' >/dev/null 2>&1; then
        return 2
    fi

    # 3. Build new propose entry (no confidence or canary — proposals are informational)
    local new_override
    new_override=$(jq -n \
        --arg agent "$agent" \
        --arg action "propose" \
        --arg reason "$reason" \
        --argjson evidence_ids "$evidence_ids" \
        --arg created "$created" \
        --arg created_by "$created_by" \
        '{agent:$agent,action:$action,reason:$reason,evidence_ids:$evidence_ids,created:$created,created_by:$created_by}')

    # 4. Merge
    local merged
    merged=$(echo "$current" | jq --argjson override "$new_override" \
        '.overrides = (.overrides + [$override])')

    # 5. Atomic write
    mkdir -p "$(dirname "$fullpath")" 2>/dev/null || true
    local tmpfile="${fullpath}.tmp.$$"
    echo "$merged" | jq '.' > "$tmpfile"

    if ! jq -e '.' "$tmpfile" >/dev/null 2>&1; then
        rm -f "$tmpfile"
        echo "ERROR: Write produced invalid JSON, aborted" >&2
        return 1
    fi
    mv "$tmpfile" "$fullpath"

    # 6. Git add + commit (use _interspect_git -C to avoid cd side-effect under set -e)
    _interspect_git -C "$root" add "$filepath"
    if ! _interspect_git -C "$root" commit --no-verify -F "$commit_msg_file"; then
        _interspect_git -C "$root" reset HEAD -- "$filepath" 2>/dev/null || true
        _interspect_git -C "$root" restore "$filepath" 2>/dev/null || _interspect_git -C "$root" checkout -- "$filepath" 2>/dev/null || true
        echo "ERROR: Git commit failed. Proposal not applied." >&2
        return 1
    fi

    # No canary or modification records for proposals

    # 7. Output commit SHA
    _interspect_git -C "$root" rev-parse HEAD
}

# ─── Approve (Promote propose → exclude) ────────────────────────────────────

# Promote a "propose" entry to "exclude" in routing-overrides.json.
# In-place promotion: preserves original created/created_by/evidence_ids,
# adds confidence, canary snapshot, approved timestamp.
# Handles full read-modify-write-commit-record flow under flock.
# Args: $1=agent_name
# Returns: 0 on success (including idempotent skip), 1 on failure
_interspect_approve_override() {
    local agent="$1"

    # --- Pre-flock validation (fast-fail) ---

    if ! _interspect_validate_agent_name "$agent"; then
        return 1
    fi

    local root
    root=$(_interspect_project_root) || return 1
    local filepath="${FLUX_ROUTING_OVERRIDES_PATH:-.claude/routing-overrides.json}"

    if ! _interspect_validate_overrides_path "$filepath"; then
        return 1
    fi

    local fullpath="${root}/${filepath}"

    if ! _interspect_validate_target "$filepath"; then
        echo "ERROR: ${filepath} is not an allowed modification target" >&2
        return 1
    fi

    # Pre-check: verify a propose entry exists (fast-fail before flock)
    if [[ -f "$fullpath" ]]; then
        if ! jq -e --arg agent "$agent" '.overrides[] | select(.agent == $agent and .action == "propose")' "$fullpath" >/dev/null 2>&1; then
            # Check if already excluded (idempotent)
            if jq -e --arg agent "$agent" '.overrides[] | select(.agent == $agent and .action == "exclude")' "$fullpath" >/dev/null 2>&1; then
                echo "INFO: ${agent} is already excluded. Nothing to approve."
                return 0
            fi
            echo "ERROR: No proposal found for ${agent}. Run /interspect:interspect-propose first." >&2
            return 1
        fi
    else
        echo "ERROR: ${fullpath} does not exist. No proposals to approve." >&2
        return 1
    fi

    # --- Privilege separation: block same-session approve ---
    if _interspect_same_session_proposed "$agent"; then
        echo "WARNING: This session proposed the override for ${agent}. Approving your own proposal is allowed but noted for audit." >&2
        echo "For stronger separation, approve from a different session." >&2
    fi

    # --- Write commit message to temp file (avoids shell injection) ---

    local commit_msg_file
    commit_msg_file=$(mktemp)
    printf '[interspect] Approve: exclude %s from flux-drive triage\n\nPromoted from proposal to active exclusion.\nAgent: %s\nApproved-by: %s\n' \
        "$agent" "$agent" "${CLAUDE_SESSION_ID:-unknown}" > "$commit_msg_file"

    # --- DB path for use inside flock ---
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"

    # --- Entire promote-write-commit-record inside flock ---
    local flock_output
    flock_output=$(_interspect_flock_git _interspect_approve_override_locked \
        "$root" "$filepath" "$fullpath" "$agent" "$commit_msg_file" "$db")

    local exit_code=$?
    rm -f "$commit_msg_file"

    # Exit code 2 = already excluded (idempotent)
    if (( exit_code == 2 )); then
        echo "INFO: ${agent} is already excluded. Nothing to approve."
        return 0
    fi

    if (( exit_code != 0 )); then
        echo "ERROR: Could not approve override. Check git status and retry." >&2
        echo "$flock_output" >&2
        return 1
    fi

    # Parse output from locked function
    local commit_sha
    commit_sha=$(echo "$flock_output" | tail -1)

    echo "SUCCESS: Approved exclusion for ${agent}. Commit: ${commit_sha}"
    echo "Canary monitoring active. Run /interspect:interspect-status after 5-10 sessions to check impact."
    echo "To undo: /interspect:interspect-revert ${agent}"
    return 0
}

# Inner function called under flock. Do NOT call directly.
# All arguments are positional to avoid quote-nesting hell.
_interspect_approve_override_locked() {
    set -e
    local root="$1" filepath="$2" fullpath="$3" agent="$4"
    local commit_msg_file="$5" db="$6"

    local approved_at
    approved_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)

    # 1. Read current file
    local current
    if [[ -f "$fullpath" ]]; then
        current=$(jq '.' "$fullpath" 2>/dev/null || echo '{"version":1,"overrides":[]}')
    else
        echo "ERROR: routing-overrides.json does not exist" >&2
        return 1
    fi

    # 2. Find propose entry (inside lock — TOCTOU-safe)
    if ! echo "$current" | jq -e --arg agent "$agent" '.overrides[] | select(.agent == $agent and .action == "propose")' >/dev/null 2>&1; then
        # Check if already excluded (race: another session approved between our pre-check and flock)
        if echo "$current" | jq -e --arg agent "$agent" '.overrides[] | select(.agent == $agent and .action == "exclude")' >/dev/null 2>&1; then
            return 2
        fi
        echo "ERROR: No proposal for ${agent} in routing-overrides.json" >&2
        return 1
    fi

    # 3. Compute confidence from evidence (inside lock — TOCTOU-safe)
    #    Query all name variants: fd-X, interflux:fd-X, interflux:review:fd-X
    #    Evidence is recorded under prefixed names; routing uses short fd-X format.
    local escaped_agent
    escaped_agent=$(_interspect_sql_escape "$agent")
    local escaped_prefixed escaped_review_prefixed
    escaped_prefixed=$(_interspect_sql_escape "interflux:${agent}")
    escaped_review_prefixed=$(_interspect_sql_escape "interflux:review:${agent}")
    _interspect_load_confidence
    local total wrong confidence
    total=$(sqlite3 "$db" "SELECT COUNT(*) FROM evidence WHERE COALESCE(gate_source, source) IN ('${escaped_agent}', '${escaped_prefixed}', '${escaped_review_prefixed}') AND source_kind = 'agent' AND event IN ('override', 'disagreement_override') AND $(_interspect_eligible_sql);")
    wrong=$(sqlite3 "$db" "SELECT COUNT(*) FROM evidence WHERE COALESCE(gate_source, source) IN ('${escaped_agent}', '${escaped_prefixed}', '${escaped_review_prefixed}') AND source_kind = 'agent' AND event IN ('override', 'disagreement_override') AND override_reason IN ('agent_wrong', 'severity_miscalibrated') AND $(_interspect_eligible_sql);")
    if (( total > 0 )); then
        confidence=$(awk -v w="$wrong" -v t="$total" 'BEGIN {printf "%.2f", w/t}')
    else
        confidence="1.0"
    fi

    # 4. Build canary snapshot for JSON (DB remains authoritative for live state)
    local canary_window_uses="${_INTERSPECT_CANARY_WINDOW_USES:-20}"
    local canary_expires_at
    canary_expires_at=$(date -u -d "+${_INTERSPECT_CANARY_WINDOW_DAYS:-14} days" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null \
        || date -u -v+"${_INTERSPECT_CANARY_WINDOW_DAYS:-14}"d +%Y-%m-%dT%H:%M:%SZ 2>/dev/null)

    local canary_json="null"
    if [[ -n "$canary_expires_at" ]]; then
        canary_json=$(jq -n \
            --arg status "active" \
            --argjson window_uses "$canary_window_uses" \
            --arg expires_at "$canary_expires_at" \
            '{status:$status,window_uses:$window_uses,expires_at:$expires_at}')
    fi

    # 5. In-place promote: action→exclude, add confidence, canary, approved timestamp
    local merged
    merged=$(echo "$current" | jq \
        --arg agent "$agent" \
        --arg approved "$approved_at" \
        --argjson confidence "$confidence" \
        --argjson canary "$canary_json" \
        '(.overrides |= map(
            if .agent == $agent and .action == "propose" then
                .action = "exclude"
                | .approved = $approved
                | .confidence = $confidence
                | (if $canary != null then .canary = $canary else . end)
            else . end
        ))')

    # 6. Atomic write (temp + rename)
    mkdir -p "$(dirname "$fullpath")" 2>/dev/null || true
    local tmpfile="${fullpath}.tmp.$$"
    echo "$merged" | jq '.' > "$tmpfile"

    if ! jq -e '.' "$tmpfile" >/dev/null 2>&1; then
        rm -f "$tmpfile"
        echo "ERROR: Write produced invalid JSON, aborted" >&2
        return 1
    fi
    mv "$tmpfile" "$fullpath"

    # 7. Git add + commit (using _interspect_git -C to avoid cd side-effect under set -e)
    _interspect_git -C "$root" add "$filepath"
    if ! _interspect_git -C "$root" commit --no-verify -F "$commit_msg_file"; then
        _interspect_git -C "$root" reset HEAD -- "$filepath" 2>/dev/null || true
        _interspect_git -C "$root" restore "$filepath" 2>/dev/null || _interspect_git -C "$root" checkout -- "$filepath" 2>/dev/null || true
        echo "ERROR: Git commit failed. Approval not applied." >&2
        return 1
    fi

    local commit_sha
    commit_sha=$(_interspect_git -C "$root" rev-parse HEAD)

    # 8. DB inserts INSIDE flock (atomicity with git commit)
    local ts
    ts=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    local escaped_reason
    escaped_reason=$(_interspect_sql_escape "Promoted from proposal to active exclusion")
    local escaped_filepath
    escaped_filepath=$(_interspect_sql_escape "$filepath")

    # Modification record (guarded — git commit already succeeded, DB failure is non-fatal)
    if ! _interspect_sqlite_write "$db" "INSERT INTO modifications (group_id, ts, tier, mod_type, target_file, commit_sha, confidence, evidence_summary, status)
        VALUES ('${escaped_agent}', '${ts}', 'persistent', 'routing', '${escaped_filepath}', '${commit_sha}', ${confidence}, '${escaped_reason}', 'applied');"; then
        echo "WARN: Modification record insert failed — override is active but untracked." >&2
    fi

    # 9. Overlap check
    local overlap_result
    overlap_result=$(_interspect_check_canary_overlap "$agent" "") || true
    case "${overlap_result%%|*}" in
        BLOCK)
            echo "ERROR: ${overlap_result#*|}" >&2
            return 1
            ;;
        WARN)
            echo "WARN: ${overlap_result#*|}" >&2
            ;;
        OK) ;;
        *)
            echo "WARN: Overlap check returned unexpected result: ${overlap_result}" >&2
            ;;
    esac

    # 10. Canary record — baseline + INSERT (agent-scoped)
    _interspect_create_canary_record "$db" "$escaped_filepath" "$escaped_agent" "$commit_sha" "$ts" "$agent" "$agent"

    # 11. Output commit SHA (last line, captured by caller)
    echo "$commit_sha"
}

# ─── Revert Routing Override ─────────────────────────────────────────────────

# Revert a routing override. Handles the full read-modify-write-commit-record flow.
# All operations (file write, git commit, DB updates) run inside flock for atomicity.
# Args: $1=agent_name
# Returns: 0 on success, 1 on failure
_interspect_revert_routing_override() {
    local agent="$1"

    # --- Pre-flock validation (fast-fail) ---

    if ! _interspect_validate_agent_name "$agent"; then
        return 1
    fi

    local root
    root=$(_interspect_project_root) || return 1
    local filepath="${FLUX_ROUTING_OVERRIDES_PATH:-.claude/routing-overrides.json}"

    if ! _interspect_validate_overrides_path "$filepath"; then
        return 1
    fi

    local fullpath="${root}/${filepath}"

    # Idempotency check: verify override exists
    if ! _interspect_override_exists "$agent"; then
        echo "INFO: Override for ${agent} not found. Already removed or never existed." >&2
        return 0
    fi

    # --- Write commit message to temp file (avoids shell injection) ---

    local commit_msg_file
    commit_msg_file=$(mktemp)
    printf '[interspect] Revert routing override for %s\n\nReason: User requested revert via /interspect:interspect-revert\n' \
        "$agent" > "$commit_msg_file"

    # --- DB path for use inside flock ---
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"

    # --- Entire read-modify-write-commit-record inside flock ---
    local flock_output
    flock_output=$(_interspect_flock_git _interspect_revert_override_locked \
        "$root" "$filepath" "$fullpath" "$agent" "$commit_msg_file" "$db")

    local exit_code=$?
    rm -f "$commit_msg_file"

    if (( exit_code != 0 )); then
        echo "ERROR: Could not revert routing override. Check git status and retry." >&2
        echo "$flock_output" >&2
        return 1
    fi

    echo "SUCCESS: Reverted routing override for ${agent}."
    return 0
}

# Inner function called under flock. Do NOT call directly.
_interspect_revert_override_locked() {
    set -e
    local root="$1" filepath="$2" fullpath="$3" agent="$4"
    local commit_msg_file="$5" db="$6"

    # Re-check inside flock (TOCTOU-safe)
    if [[ ! -f "$fullpath" ]]; then
        echo "INFO: Override file does not exist (concurrent removal)" >&2
        return 0
    fi

    local current
    current=$(jq '.' "$fullpath" 2>/dev/null || echo '{"version":1,"overrides":[]}')

    if ! echo "$current" | jq -e --arg agent "$agent" '.overrides[] | select(.agent == $agent)' >/dev/null 2>&1; then
        echo "INFO: Override for ${agent} already removed (concurrent revert)" >&2
        return 0
    fi

    # Remove the override entry
    local updated
    updated=$(echo "$current" | jq --arg agent "$agent" 'del(.overrides[] | select(.agent == $agent))')
    echo "$updated" | jq '.' > "$fullpath"

    # Git add + commit (use _interspect_git -C to avoid cwd side-effect)
    _interspect_git -C "$root" add "$filepath"
    if ! _interspect_git -C "$root" commit --no-verify -F "$commit_msg_file"; then
        # Rollback: unstage + restore
        _interspect_git -C "$root" reset HEAD -- "$filepath" 2>/dev/null || true
        _interspect_git -C "$root" restore "$filepath" 2>/dev/null || _interspect_git -C "$root" checkout -- "$filepath" 2>/dev/null || true
        echo "ERROR: Git commit failed. Revert not applied." >&2
        return 1
    fi

    # Update DB records INSIDE flock
    local escaped_agent
    escaped_agent=$(_interspect_sql_escape "$agent")
    _interspect_sqlite_write "$db" "UPDATE canary SET status = 'reverted' WHERE group_id = '${escaped_agent}' AND status IN ('active', 'needs_review');"
    _interspect_sqlite_write "$db" "UPDATE modifications SET status = 'reverted' WHERE group_id = '${escaped_agent}' AND status = 'applied';"
}

# ─── Blacklist Management ────────────────────────────────────────────────────

# Add a pattern to the blacklist. Prevents interspect from re-proposing
# the same exclusion or overlay for this agent/pattern.
# Args: $1=pattern_key (agent name or agent/overlay_id), $2=reason
# Returns: 0 on success, 1 on failure
_interspect_blacklist_pattern() {
    local pattern_key="$1"
    local reason="${2:-User requested blacklist}"
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"

    local escaped_key escaped_reason
    escaped_key=$(_interspect_sql_escape "$pattern_key")
    escaped_reason=$(_interspect_sql_escape "$reason")

    local ts
    ts=$(date -u +%Y-%m-%dT%H:%M:%SZ)

    _interspect_sqlite_write "$db" "INSERT OR REPLACE INTO blacklist (pattern_key, blacklisted_at, reason) VALUES ('${escaped_key}', '${ts}', '${escaped_reason}');"
}

# Remove a pattern from the blacklist.
# Args: $1=pattern_key
# Returns: 0 on success (even if not found)
_interspect_unblacklist_pattern() {
    local pattern_key="$1"
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"

    local escaped_key
    escaped_key=$(_interspect_sql_escape "$pattern_key")

    sqlite3 "$db" "DELETE FROM blacklist WHERE pattern_key = '${escaped_key}';"
}

# ─── Autonomy Mode (F6) ────────────────────────────────────────────────────

# Check if autonomous mode is enabled.
# Returns: 0 if autonomous, 1 if propose mode (default)
_interspect_is_autonomous() {
    _interspect_load_confidence
    [[ "${_INTERSPECT_AUTONOMY:-false}" == "true" ]]
}

# Set autonomy mode. Writes to confidence.json (human-owned, protected).
# Args: $1=true|false
# Returns: 0 on success, 1 on failure
_interspect_set_autonomy() {
    local enabled="$1"
    if [[ "$enabled" != "true" && "$enabled" != "false" ]]; then
        echo "ERROR: autonomy must be 'true' or 'false' (got: ${enabled})" >&2
        return 1
    fi

    local root
    root=$(_interspect_project_root) || {
        echo "ERROR: no project root: run inside a git repository or set CLAUDE_PROJECT_DIR" >&2
        return 1
    }
    local conf
    conf=$(_interspect_project_path "$_INTERSPECT_CONFIDENCE_JSON" "$root") || return 1

    if [[ ! -f "$conf" ]]; then
        echo "ERROR: confidence.json not found at ${conf}" >&2
        return 1
    fi

    # Update the JSON file
    local updated
    updated=$(jq --argjson val "$enabled" '.autonomy = $val' "$conf")
    echo "$updated" | jq '.' > "$conf"

    # Reset loaded flag so next load picks up the change
    unset _INTERSPECT_CONFIDENCE_LOADED
    _INTERSPECT_AUTONOMY="$enabled"

    return 0
}

# Check circuit breaker: has a target been reverted too many times recently?
# If a target is reverted >= circuit_breaker_max times within circuit_breaker_days,
# autonomous modifications are blocked for that target.
# Args: $1=group_id (agent name or agent/overlay_id)
# Returns: 0 if circuit breaker TRIPPED (should block), 1 if clear
_interspect_circuit_breaker_tripped() {
    _interspect_load_confidence
    local group_id="$1"
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"

    local escaped_group
    escaped_group=$(_interspect_sql_escape "$group_id")
    local max_reverts="${_INTERSPECT_CIRCUIT_BREAKER_MAX:-3}"
    local days="${_INTERSPECT_CIRCUIT_BREAKER_DAYS:-30}"

    local revert_count
    revert_count=$(sqlite3 "$db" "SELECT COUNT(*) FROM modifications WHERE group_id = '${escaped_group}' AND status = 'reverted' AND ts > datetime('now', '-${days} days');" 2>/dev/null || echo "0")

    (( revert_count >= max_reverts ))
}

# System-level circuit breaker: auto-disable autonomy when >=50% of agents
# with evidence have tripped their per-agent circuit breakers.
# Returns: 0 if system breaker should fire, 1 if system is healthy.
# Uses 60-second TTL cache to avoid cross-agent table scan per call.
_interspect_system_breaker_check() {
    local db="${_INTERSPECT_DB:-}"
    [[ -z "$db" || ! -f "$db" ]] && return 1

    # TTL cache: check sentinel
    local sentinel_key="system_breaker_check"
    local now; now=$(date +%s)
    local last_check
    last_check=$(sqlite3 "$db" "SELECT CAST(value AS INTEGER) FROM sentinels WHERE key='$sentinel_key' LIMIT 1" 2>/dev/null) || last_check=0
    if [[ $((now - last_check)) -lt 60 ]]; then
        # Use cached result
        local cached
        cached=$(sqlite3 "$db" "SELECT value FROM sentinels WHERE key='system_breaker_result' LIMIT 1" 2>/dev/null) || cached="healthy"
        [[ "$cached" == "tripped" ]] && return 0
        return 1
    fi

    # Count agents with evidence
    local total_agents tripped_agents
    total_agents=$(sqlite3 "$db" "SELECT COUNT(DISTINCT group_id) FROM modifications WHERE ts > datetime('now', '-30 days')" 2>/dev/null) || total_agents=0

    # Minimum 3-agent floor
    if [[ $total_agents -lt 3 ]]; then
        _interspect_sqlite_write "$db" "INSERT OR REPLACE INTO sentinels(key,value) VALUES('$sentinel_key','$now'),('system_breaker_result','healthy')"
        return 1
    fi

    # Count agents with >=3 reverts in 30 days (circuit breaker tripped)
    tripped_agents=$(sqlite3 "$db" "SELECT COUNT(DISTINCT group_id) FROM (
        SELECT group_id, COUNT(*) as revert_count
        FROM modifications
        WHERE status='reverted' AND ts > datetime('now', '-30 days')
        GROUP BY group_id
        HAVING revert_count >= 3
    )" 2>/dev/null) || tripped_agents=0

    # >=50% threshold
    local result="healthy"
    if [[ $total_agents -gt 0 ]] && (( tripped_agents * 2 >= total_agents )); then
        result="tripped"
    fi

    # Cache result
    _interspect_sqlite_write "$db" "INSERT OR REPLACE INTO sentinels(key,value) VALUES('$sentinel_key','$now'),('system_breaker_result','$result')"

    [[ "$result" == "tripped" ]] && return 0
    return 1
}

# ─── Rate Limiter ──────────────────────────────────────────────────

# Check global modification rate limit: too many modifications in rolling window?
# Prevents runaway autonomous modifications by capping total changes system-wide.
# Returns: 0 if rate limit EXCEEDED (should block), 1 if clear
_interspect_rate_limit_exceeded() {
    _interspect_load_confidence
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    local max_mods="${_INTERSPECT_RATE_LIMIT_MAX:-5}"
    local hours="${_INTERSPECT_RATE_LIMIT_HOURS:-24}"

    local mod_count
    mod_count=$(sqlite3 "$db" "SELECT COUNT(*) FROM modifications WHERE status IN ('applied', 'proposed') AND ts > datetime('now', '-${hours} hours');" 2>/dev/null || echo "0")

    (( mod_count >= max_mods ))
}

# ─── Privilege Separation ──────────────────────────────────────────

# Check if current session proposed the override (same-session approve is blocked).
# Proposals should be reviewed by a different session to prevent self-approval.
# Args: $1=agent_name
# Returns: 0 if same-session (should block), 1 if different session (clear)
_interspect_same_session_proposed() {
    local agent="$1"
    local current_session="${CLAUDE_SESSION_ID:-}"
    [[ -z "$current_session" ]] && return 1  # No session ID → can't check, allow

    local root
    root=$(_interspect_project_root) || return 1
    local filepath="${FLUX_ROUTING_OVERRIDES_PATH:-.claude/routing-overrides.json}"
    _interspect_validate_overrides_path "$filepath" || return 1
    local fullpath="${root}/${filepath}"
    [[ -f "$fullpath" ]] || return 1

    local proposer
    proposer=$(jq -r --arg agent "$agent" \
        '.overrides[] | select(.agent == $agent and .action == "propose") | .created_by // ""' \
        "$fullpath" 2>/dev/null) || return 1

    [[ "$proposer" == "$current_session" ]]
}

# Check if an override should auto-apply (autonomy mode + safety checks).
# This is the gateway function called by propose flow to decide propose vs apply.
# Args: $1=agent_name $2=mod_type ("routing" or "prompt_tuning")
# Returns: 0 if should auto-apply, 1 if should propose
_interspect_should_auto_apply() {
    local agent="$1"
    local mod_type="${2:-routing}"

    # Must be in autonomous mode
    if ! _interspect_is_autonomous; then
        return 1
    fi

    # System-level circuit breaker — auto-disable autonomy if fleet is degraded
    if _interspect_system_breaker_check; then
        echo "[interspect] System breaker tripped: >=50% of agents with evidence have circuit breaker active. Auto-disabling autonomy." >&2
        _interspect_set_autonomy "false"
        # Log to modifications table
        local db="${_INTERSPECT_DB:-}"
        [[ -n "$db" && -f "$db" ]] && _interspect_sqlite_write "$db" "INSERT INTO modifications(group_id,ts,tier,mod_type,target_file,status,confidence,evidence_summary) VALUES('_system','$(date -Iseconds)','persistent','system_breaker','.clavain/interspect/confidence.json','applied',0.0,'System breaker: >=50% agents tripped circuit breaker')"
        _INTERSPECT_AUTONOMY=false
        return 1  # Do not auto-apply
    fi

    # Type 3 (prompt tuning overlays) always require propose mode
    # Type 1-2 (routing, overlays with routing effect) can auto-apply
    # Per design: overlays are "always_propose" in protected-paths.json
    if [[ "$mod_type" == "prompt_tuning" ]]; then
        return 1
    fi

    # Rate limiter: too many modifications globally → force propose
    if _interspect_rate_limit_exceeded; then
        echo "INFO: Rate limit exceeded (${_INTERSPECT_RATE_LIMIT_MAX} mods/${_INTERSPECT_RATE_LIMIT_HOURS}h) — forcing propose mode." >&2
        return 1
    fi

    # Circuit breaker: too many reverts → force propose
    if _interspect_circuit_breaker_tripped "$agent"; then
        echo "INFO: Circuit breaker tripped for ${agent} — forcing propose mode." >&2
        return 1
    fi

    # Baseline check: need sufficient historical data for canary
    _interspect_load_confidence
    local min_baseline="${_INTERSPECT_CANARY_MIN_BASELINE:-15}"
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    local escaped_agent
    escaped_agent=$(_interspect_sql_escape "$agent")

    local session_count
    session_count=$(sqlite3 "$db" "SELECT COUNT(DISTINCT COALESCE(gate_session, lower(session_id))) FROM evidence WHERE COALESCE(gate_source, source) = '${escaped_agent}' AND source_kind = 'agent' AND $(_interspect_eligible_sql);" 2>/dev/null || echo "0")

    if (( session_count < min_baseline )); then
        echo "INFO: Insufficient baseline for ${agent} (${session_count}/${min_baseline} sessions) — forcing propose mode." >&2
        return 1
    fi

    return 0
}

# ─── Reset ─────────────────────────────────────────────────────────

# Reset interspect state: wipe evidence, modifications, canary tables.
# Preserves the sessions table and confidence.json (human-owned config).
# Does NOT touch routing-overrides.json — use /interspect:interspect-revert for that.
# Args: $1=scope ("evidence"|"canary"|"modifications"|"all")
# Returns: 0 on success, 1 on failure
_interspect_reset() {
    local scope="${1:-all}"
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    [[ -f "$db" ]] || { echo "ERROR: No interspect database found." >&2; return 1; }

    case "$scope" in
        evidence)
            sqlite3 "$db" "DELETE FROM evidence;" 2>/dev/null || return 1
            echo "Reset: evidence table cleared."
            ;;
        canary)
            sqlite3 "$db" "DELETE FROM canary; DELETE FROM canary_samples; DELETE FROM skill_canary_samples;" 2>/dev/null || return 1
            echo "Reset: canary tables cleared."
            ;;
        modifications)
            sqlite3 "$db" "DELETE FROM modifications;" 2>/dev/null || return 1
            echo "Reset: modifications table cleared."
            ;;
        all)
            sqlite3 "$db" "DELETE FROM evidence; DELETE FROM canary; DELETE FROM canary_samples; DELETE FROM skill_canary_samples; DELETE FROM modifications;" 2>/dev/null || return 1
            echo "Reset: all interspect data cleared (evidence, canary, modifications)."
            echo "Preserved: sessions table, confidence.json, routing-overrides.json."
            ;;
        *)
            echo "ERROR: Unknown reset scope '${scope}'. Use: evidence, canary, modifications, all." >&2
            return 1
            ;;
    esac

    return 0
}

# ─── Canary Monitoring ──────────────────────────────────────────────────────

# Create a canary record with baseline computation and INSERT.
# Consolidates the duplicated canary-creation block across override apply,
# promote, and overlay sites.
# Args: $1=db, $2=escaped_filepath, $3=escaped_group_id, $4=commit_sha,
#       $5=ts, $6=agent (for baseline scoping), $7=cohort_key_source (for cohort_key)
# Output: nothing on success; WARN on failure (non-fatal)
# Returns: 0 always (canary failure is non-fatal)
_interspect_create_canary_record() {
    local db="$1" escaped_filepath="$2" escaped_group_id="$3" commit_sha="$4"
    local ts="$5" agent="$6" cohort_key_source="$7"

    local baseline_json
    baseline_json=$(_interspect_compute_canary_baseline "$ts" "" "$agent" 2>/dev/null || echo "null")

    local b_override_rate b_fp_rate b_finding_density b_window
    if [[ "$baseline_json" != "null" ]]; then
        b_override_rate=$(echo "$baseline_json" | jq -r '.override_rate')
        b_fp_rate=$(echo "$baseline_json" | jq -r '.fp_rate')
        b_finding_density=$(echo "$baseline_json" | jq -r '.finding_density')
        b_window=$(echo "$baseline_json" | jq -r '.window')
    else
        b_override_rate="NULL"
        b_fp_rate="NULL"
        b_finding_density="NULL"
        b_window="NULL"
    fi

    local expires_at
    expires_at=$(date -u -d "+${_INTERSPECT_CANARY_WINDOW_DAYS:-14} days" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null \
        || date -u -v+"${_INTERSPECT_CANARY_WINDOW_DAYS:-14}"d +%Y-%m-%dT%H:%M:%SZ 2>/dev/null)
    if [[ -z "$expires_at" ]]; then
        echo "WARN: Cannot compute canary expiry — date command does not support relative dates" >&2
        return 0
    fi

    local baseline_values
    if [[ "$b_override_rate" == "NULL" ]]; then
        baseline_values="NULL, NULL, NULL, NULL"
    else
        local escaped_bwindow
        escaped_bwindow=$(_interspect_sql_escape "$b_window")
        baseline_values="${b_override_rate}, ${b_fp_rate}, ${b_finding_density}, '${escaped_bwindow}'"
    fi

    local cohort_key="${cohort_key_source}:*"
    local escaped_cohort_key
    escaped_cohort_key=$(_interspect_sql_escape "$cohort_key")

    if ! _interspect_sqlite_write "$db" "INSERT INTO canary (file, commit_sha, group_id, applied_at, window_uses, window_expires_at, baseline_override_rate, baseline_fp_rate, baseline_finding_density, baseline_window, status, project, cohort_key)
        VALUES ('${escaped_filepath}', '${commit_sha}', '${escaped_group_id}', '${ts}', ${_INTERSPECT_CANARY_WINDOW_USES:-20}, '${expires_at}', ${baseline_values}, 'active', '', '${escaped_cohort_key}');"; then
        _interspect_sqlite_write "$db" "UPDATE modifications SET status = 'applied-unmonitored' WHERE commit_sha = '${commit_sha}';"
        echo "WARN: Canary monitoring failed — active but unmonitored." >&2
    fi

    return 0
}

# Compute canary baseline metrics from historical evidence.
# Uses the last N sessions (configurable) before a given timestamp.
# Args: $1=before_ts (ISO 8601), $2=project (optional, filters by project),
#       $3=agent (optional, scopes to agent cohort via evidence.source)
# Output: JSON object with baseline metrics or "null" if insufficient data
_interspect_compute_canary_baseline() {
    _interspect_load_confidence
    local before_ts="$1"
    local project="${2:-}"
    local agent="${3:-}"
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    local min_baseline="${_INTERSPECT_CANARY_MIN_BASELINE:-15}"
    local window_size="${_INTERSPECT_CANARY_WINDOW_USES:-20}"

    # SQL-escape before_ts (review P0-1: prevent SQL injection)
    local escaped_ts
    escaped_ts=$(_interspect_sql_escape "$before_ts")

    # Build optional project filter
    local project_filter=""
    if [[ -n "$project" ]]; then
        local escaped_project
        escaped_project=$(_interspect_sql_escape "$project")
        project_filter="AND project = '${escaped_project}'"
    fi

    # Build optional agent filter (cohort-scoped baselines)
    local agent_filter=""
    local escaped_agent=""
    if [[ -n "$agent" ]]; then
        escaped_agent=$(_interspect_sql_escape "$agent")
        agent_filter="AND COALESCE(gate_source, source) = '${escaped_agent}'"
    fi

    # When agent-scoped: count sessions that have evidence from this agent
    # When global: count all sessions (backward compat)
    local session_count
    if [[ -n "$agent" ]]; then
        session_count=$(sqlite3 "$db" "SELECT COUNT(DISTINCT s.session_id) FROM sessions s
            INNER JOIN evidence e ON e.session_id = s.session_id
            WHERE s.start_ts < '${escaped_ts}' ${project_filter}
            AND COALESCE(e.gate_source, e.source) = '${escaped_agent}'
            AND $(_interspect_eligible_sql e);")
    else
        session_count=$(sqlite3 "$db" "SELECT COUNT(*) FROM sessions WHERE start_ts < '${escaped_ts}' ${project_filter};")
    fi

    if (( session_count < min_baseline )); then
        echo "null"
        return 0
    fi

    # Session IDs in the window (reused subquery)
    # Agent-scoped: only sessions where this agent produced evidence
    local session_ids_sql
    if [[ -n "$agent" ]]; then
        session_ids_sql="SELECT DISTINCT s.session_id FROM sessions s
            INNER JOIN evidence e ON e.session_id = s.session_id
            WHERE s.start_ts < '${escaped_ts}' ${project_filter}
            AND COALESCE(e.gate_source, e.source) = '${escaped_agent}'
            AND $(_interspect_eligible_sql e)
            ORDER BY s.start_ts DESC LIMIT ${window_size}"
    else
        session_ids_sql="SELECT session_id FROM sessions WHERE start_ts < '${escaped_ts}' ${project_filter} ORDER BY start_ts DESC LIMIT ${window_size}"
    fi

    # Window boundaries
    local window_start window_end
    window_end="$before_ts"
    if [[ -n "$agent" ]]; then
        window_start=$(sqlite3 "$db" "SELECT s.start_ts FROM sessions s
            INNER JOIN evidence e ON e.session_id = s.session_id
            WHERE s.start_ts < '${escaped_ts}' ${project_filter}
            AND COALESCE(e.gate_source, e.source) = '${escaped_agent}'
            AND $(_interspect_eligible_sql e)
            ORDER BY s.start_ts DESC LIMIT 1 OFFSET $((window_size - 1));" 2>/dev/null)
        [[ -z "$window_start" ]] && window_start=$(sqlite3 "$db" "SELECT MIN(s.start_ts) FROM sessions s
            INNER JOIN evidence e ON e.session_id = s.session_id
            WHERE s.start_ts < '${escaped_ts}' ${project_filter}
            AND COALESCE(e.gate_source, e.source) = '${escaped_agent}' AND $(_interspect_eligible_sql e);")
    else
        window_start=$(sqlite3 "$db" "SELECT start_ts FROM sessions WHERE start_ts < '${escaped_ts}' ${project_filter} ORDER BY start_ts DESC LIMIT 1 OFFSET $((window_size - 1));" 2>/dev/null)
        [[ -z "$window_start" ]] && window_start=$(sqlite3 "$db" "SELECT MIN(start_ts) FROM sessions WHERE start_ts < '${escaped_ts}' ${project_filter};")
    fi
    # Guard: if window_start is still empty (shouldn't happen given session_count >= min_baseline), bail
    [[ -z "$window_start" ]] && { echo "null"; return 0; }

    # Count sessions actually in window
    local total_sessions_in_window
    total_sessions_in_window=$(sqlite3 "$db" "SELECT COUNT(*) FROM (${session_ids_sql});")
    if (( total_sessions_in_window == 0 )); then
        echo "null"
        return 0
    fi

    # Override rate: overrides per session (agent-scoped when filtering)
    local total_overrides override_rate
    total_overrides=$(sqlite3 "$db" "SELECT COUNT(*) FROM evidence WHERE event IN ('override', 'disagreement_override') ${agent_filter} AND session_id IN (${session_ids_sql}) AND $(_interspect_eligible_sql);")
    override_rate=$(awk "BEGIN {printf \"%.4f\", ${total_overrides} / ${total_sessions_in_window}}")

    # FP rate: agent_wrong / total overrides
    local agent_wrong_count fp_rate
    agent_wrong_count=$(sqlite3 "$db" "SELECT COUNT(*) FROM evidence WHERE event IN ('override', 'disagreement_override') AND override_reason = 'agent_wrong' ${agent_filter} AND session_id IN (${session_ids_sql}) AND $(_interspect_eligible_sql);")
    if (( total_overrides == 0 )); then
        fp_rate="0.0000"
    else
        fp_rate=$(awk "BEGIN {printf \"%.4f\", ${agent_wrong_count} / ${total_overrides}}")
    fi

    # Finding density: evidence events per session (agent-scoped when filtering)
    local total_evidence finding_density
    total_evidence=$(sqlite3 "$db" "SELECT COUNT(*) FROM evidence WHERE session_id IN (${session_ids_sql}) ${agent_filter} AND $(_interspect_eligible_sql);")
    finding_density=$(awk "BEGIN {printf \"%.4f\", ${total_evidence} / ${total_sessions_in_window}}")

    # Output as JSON
    jq -n \
        --argjson override_rate "$override_rate" \
        --argjson fp_rate "$fp_rate" \
        --argjson finding_density "$finding_density" \
        --arg window "${window_start}..${window_end}" \
        --argjson session_count "$total_sessions_in_window" \
        '{override_rate:$override_rate,fp_rate:$fp_rate,finding_density:$finding_density,window:$window,session_count:$session_count}'
}

# Record a canary sample for the current session.
# Computes per-session metrics and stores them in canary_samples.
# Args: $1=session_id
# Returns: 0 on success (or no work to do), 1 on error
_interspect_record_canary_sample() {
    local session_id="$1"
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    local escaped_sid
    escaped_sid=$(_interspect_sql_escape "$(printf '%s' "$session_id" | LC_ALL=C tr '[:upper:]' '[:lower:]')")

    # Skip sessions with no evidence events (not a flux-drive "use")
    local event_count
    event_count=$(sqlite3 "$db" "SELECT COUNT(*) FROM evidence WHERE COALESCE(gate_session, lower(session_id)) = '${escaped_sid}' AND $(_interspect_sample_eligible_sql);")
    if (( event_count == 0 )); then
        return 0
    fi

    # Get active canaries with their agent (group_id)
    local canary_rows
    canary_rows=$(sqlite3 -separator '|' "$db" "SELECT id, group_id FROM canary WHERE status = 'active';")
    [[ -z "$canary_rows" ]] && return 0

    local ts
    ts=$(date -u +%Y-%m-%dT%H:%M:%SZ)

    # Insert sample for each active canary — agent-scoped
    local row canary_id canary_agent
    while IFS= read -r row; do
        [[ -z "$row" ]] && continue
        canary_id="${row%%|*}"
        canary_agent="${row#*|}"

        # Build source filter: agent-scoped when canary has group_id, global otherwise
        local source_filter="" density_base
        if [[ -n "$canary_agent" ]]; then
            local escaped_agent
            escaped_agent=$(_interspect_sql_escape "$canary_agent")
            source_filter="AND COALESCE(gate_source, source) = '${escaped_agent}'"
        fi

        # Single query: total events, overrides, and agent_wrong in one sqlite3 call
        local metrics_row
        metrics_row=$(sqlite3 -separator '|' "$db" "SELECT
            COUNT(*),
            SUM(CASE WHEN event IN ('override','disagreement_override') THEN 1 ELSE 0 END),
            SUM(CASE WHEN event IN ('override','disagreement_override') AND override_reason IN ('agent_wrong','severity_miscalibrated') THEN 1 ELSE 0 END)
            FROM evidence WHERE COALESCE(gate_session, lower(session_id)) = '${escaped_sid}' ${source_filter}
            AND $(_interspect_sample_eligible_sql);")

        local total_events override_count agent_wrong_count
        IFS='|' read -r total_events override_count agent_wrong_count <<< "$metrics_row"
        total_events="${total_events:-0}"
        override_count="${override_count:-0}"
        agent_wrong_count="${agent_wrong_count:-0}"

        # Agent-scoped: skip if session has no evidence from this agent
        if [[ -n "$canary_agent" ]] && (( total_events == 0 )); then
            continue  # Session is outside this canary's cohort
        fi

        local override_rate fp_rate finding_density
        override_rate=$(awk "BEGIN {printf \"%.4f\", ${override_count} + 0}")
        if (( override_count == 0 )); then
            fp_rate="0.0000"
        else
            fp_rate=$(awk "BEGIN {printf \"%.4f\", ${agent_wrong_count} / ${override_count}}")
        fi
        finding_density=$(awk "BEGIN {printf \"%.4f\", ${total_events} + 0}")

        # Dedup: INSERT OR IGNORE + conditional increment in single transaction (review P1: TOCTOU fix)
        # changes() must be checked in same sqlite3 invocation as the INSERT
        _interspect_sqlite_write "$db" "
            INSERT OR IGNORE INTO canary_samples (canary_id, session_id, ts, override_rate, fp_rate, finding_density)
                SELECT ${canary_id}, '${escaped_sid}', '${ts}', ${override_rate}, ${fp_rate}, ${finding_density}
                WHERE NOT EXISTS (SELECT 1 FROM canary_samples WHERE canary_id=${canary_id} AND lower(session_id)='${escaped_sid}');
            UPDATE canary SET uses_so_far = uses_so_far + 1 WHERE id = ${canary_id} AND changes() > 0;
        "
    done <<< "$canary_rows"

    return 0
}

# Check for overlapping active canaries before creating a new one.
# Same agent + active canary → BLOCK (cannot attribute effect).
# Different agent, same project → WARN (advisory, not blocking).
# Args: $1=agent, $2=project (optional)
# Output: "OK", "WARN|reason", or "BLOCK|reason"
# Returns: 0 on OK/WARN, 1 on BLOCK
_interspect_check_canary_overlap() {
    local agent="$1"
    local project="${2:-}"
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"

    local escaped_agent
    escaped_agent=$(_interspect_sql_escape "$agent")

    # Single query: get all active canary group_ids, classify in-shell
    local active_rows
    active_rows=$(sqlite3 -separator '|' "$db" \
        "SELECT id, group_id FROM canary WHERE status = 'active';" 2>/dev/null) || true

    [[ -z "$active_rows" ]] && { echo "OK"; return 0; }

    local same_agent_id="" other_agents="" other_count=0
    local row row_id row_group
    while IFS= read -r row; do
        [[ -z "$row" ]] && continue
        row_id="${row%%|*}"
        row_group="${row#*|}"
        if [[ "$row_group" == "$escaped_agent" || "$row_group" == "$agent" ]]; then
            same_agent_id="$row_id"
        else
            (( other_count++ ))
            [[ -n "$other_agents" ]] && other_agents+=", "
            other_agents+="$row_group"
        fi
    done <<< "$active_rows"

    if [[ -n "$same_agent_id" ]]; then
        echo "BLOCK|Canary #${same_agent_id} already active for ${agent}. Resolve or revert it before applying a new override."
        return 1
    fi

    if (( other_count > 0 )); then
        echo "WARN|${other_count} other canary(ies) active (${other_agents}). Verdicts may have reduced confidence."
        return 0
    fi

    echo "OK"
    return 0
}

# Evaluate a single canary — compare samples against baseline.
# Args: $1=canary_id
# Output: JSON object with verdict
_interspect_evaluate_canary() {
    _interspect_load_confidence
    local canary_id="$1"
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    local alert_pct="${_INTERSPECT_CANARY_ALERT_PCT:-20}"
    local noise_floor="${_INTERSPECT_CANARY_NOISE_FLOOR:-0.1}"

    # Get canary record
    local canary_row
    canary_row=$(sqlite3 -separator '|' "$db" "SELECT group_id, baseline_override_rate, baseline_fp_rate, baseline_finding_density, uses_so_far, window_uses, status, COALESCE(cohort_key, '') FROM canary WHERE id = ${canary_id};")
    [[ -z "$canary_row" ]] && { echo '{"error":"canary_not_found"}'; return 1; }

    local agent b_or b_fp b_fd uses_so_far window_uses current_status cohort_key
    IFS='|' read -r agent b_or b_fp b_fd uses_so_far window_uses current_status cohort_key <<< "$canary_row"
    [[ -z "$cohort_key" ]] && cohort_key="${agent}:*"

    # Migration invalidates the complete aggregate (including its baseline).
    # Do not produce a pass/alert from samples retained by older writers.
    if [[ "$current_status" == "needs_review" ]]; then
        jq -n --argjson id "$canary_id" --arg agent "$agent" \
            '{canary_id:$id,agent:$agent,status:"needs_review",reason:"Backing evidence re-quarantined by migration",sample_count:0}'
        return 0
    fi

    # Already resolved
    if [[ "$current_status" != "active" ]]; then
        jq -n --argjson id "$canary_id" --arg agent "$agent" --arg status "$current_status" --arg reason "Already resolved" \
            '{canary_id:$id,agent:$agent,status:$status,reason:$reason}'
        return 0
    fi

    # Insufficient baseline (NULL columns come through as empty strings from sqlite3)
    if [[ -z "$b_or" ]]; then
        jq -n --argjson id "$canary_id" --arg agent "$agent" --argjson uses "$uses_so_far" --argjson window "$window_uses" \
            '{canary_id:$id,agent:$agent,status:"monitoring",reason:"Insufficient baseline — collecting data",uses_so_far:$uses,window_uses:$window}'
        return 0
    fi

    # Not enough samples yet — check time-based expiry
    if (( uses_so_far < window_uses )); then
        local expires_at now
        expires_at=$(sqlite3 "$db" "SELECT window_expires_at FROM canary WHERE id = ${canary_id};")
        now=$(date -u +%Y-%m-%dT%H:%M:%SZ)
        if [[ "$now" < "$expires_at" ]]; then
            jq -n --argjson id "$canary_id" --arg agent "$agent" --argjson uses "$uses_so_far" --argjson window "$window_uses" \
                --arg reason "${uses_so_far}/${window_uses} uses" \
                '{canary_id:$id,agent:$agent,status:"monitoring",reason:$reason,uses_so_far:$uses,window_uses:$window}'
            return 0
        fi
        # Time expired — evaluate with what we have
    fi

    # No samples collected (expired unused)
    local sample_count
    sample_count=$(sqlite3 "$db" "SELECT COUNT(*) FROM canary_samples WHERE canary_id = ${canary_id};")
    if (( sample_count == 0 )); then
        _interspect_sqlite_write "$db" "UPDATE canary SET status = 'expired_unused', verdict_reason = 'No sessions during monitoring window' WHERE id = ${canary_id};"
        jq -n --argjson id "$canary_id" --arg agent "$agent" \
            '{canary_id:$id,agent:$agent,status:"expired_unused",reason:"No sessions during monitoring window"}'
        return 0
    fi

    # Compute averages from samples
    local avg_or avg_fp avg_fd
    avg_or=$(sqlite3 "$db" "SELECT printf('%.4f', AVG(override_rate)) FROM canary_samples WHERE canary_id = ${canary_id};")
    avg_fp=$(sqlite3 "$db" "SELECT printf('%.4f', AVG(fp_rate)) FROM canary_samples WHERE canary_id = ${canary_id};")
    avg_fd=$(sqlite3 "$db" "SELECT printf('%.4f', AVG(finding_density)) FROM canary_samples WHERE canary_id = ${canary_id};")

    # Compare each metric against baseline
    local verdict="passed"
    local reasons=""

    # Helper: check if metric degraded beyond threshold
    # For override_rate and fp_rate: INCREASE = degradation
    # For finding_density: DECREASE = degradation
    _canary_check_metric() {
        local metric_name="$1" baseline="$2" current="$3" direction="$4"
        local abs_diff threshold

        abs_diff=$(awk "BEGIN {d = ${current} - ${baseline}; if (d < 0) d = -d; printf \"%.4f\", d}")

        # Below noise floor — ignore
        if awk "BEGIN {exit (${abs_diff} < ${noise_floor}) ? 0 : 1}" 2>/dev/null; then
            return 0  # no degradation
        fi

        # Compute threshold
        threshold=$(awk "BEGIN {printf \"%.4f\", ${baseline} * ${alert_pct} / 100}")

        if [[ "$direction" == "increase" ]]; then
            # Alert if current > baseline + threshold
            if awk "BEGIN {exit (${current} > ${baseline} + ${threshold}) ? 0 : 1}" 2>/dev/null; then
                local pct_change
                pct_change=$(awk "BEGIN {if (${baseline} > 0) printf \"%.0f\", (${current} - ${baseline}) / ${baseline} * 100; else print \"inf\"}")
                reasons="${reasons}${metric_name}: ${baseline} -> ${current} (+${pct_change}%); "
                return 1  # degradation detected
            fi
        else
            # Alert if current < baseline - threshold
            if awk "BEGIN {exit (${current} < ${baseline} - ${threshold}) ? 0 : 1}" 2>/dev/null; then
                local pct_change
                pct_change=$(awk "BEGIN {if (${baseline} > 0) printf \"%.0f\", (${current} - ${baseline}) / ${baseline} * 100; else print \"-inf\"}")
                reasons="${reasons}${metric_name}: ${baseline} -> ${current} (${pct_change}%); "
                return 1  # degradation detected
            fi
        fi

        return 0  # no degradation
    }

    if ! _canary_check_metric "override_rate" "$b_or" "$avg_or" "increase"; then
        verdict="alert"
    fi
    if ! _canary_check_metric "fp_rate" "$b_fp" "$avg_fp" "increase"; then
        verdict="alert"
    fi
    if ! _canary_check_metric "finding_density" "$b_fd" "$avg_fd" "decrease"; then
        verdict="alert"
    fi

    # Store verdict
    local verdict_reason
    if [[ "$verdict" == "passed" ]]; then
        verdict_reason="All metrics within threshold (${alert_pct}% tolerance, ${noise_floor} floor)"
    else
        verdict_reason="${reasons}"
    fi

    local escaped_verdict_reason
    escaped_verdict_reason=$(_interspect_sql_escape "$verdict_reason")
    _interspect_sqlite_write "$db" "UPDATE canary SET status = '${verdict}', verdict_reason = '${escaped_verdict_reason}' WHERE id = ${canary_id};"

    # Check for multiple active canaries — list specific agents
    local active_count overlap_note=""
    active_count=$(sqlite3 "$db" "SELECT COUNT(*) FROM canary WHERE status = 'active' AND id != ${canary_id};")
    if (( active_count > 0 )); then
        local overlap_agents
        overlap_agents=$(sqlite3 "$db" "SELECT DISTINCT group_id FROM canary WHERE status = 'active' AND id != ${canary_id};")
        overlap_note=" Note: ${active_count} other canary(ies) active (${overlap_agents//$'\n'/, }) — verdicts may have reduced confidence."
        verdict_reason="${verdict_reason}${overlap_note}"
    fi

    jq -n \
        --argjson canary_id "$canary_id" \
        --arg agent "$agent" \
        --arg status "$verdict" \
        --arg reason "$verdict_reason" \
        --arg cohort_key "$cohort_key" \
        --argjson baseline_or "$b_or" \
        --argjson baseline_fp "$b_fp" \
        --argjson baseline_fd "$b_fd" \
        --argjson current_or "$avg_or" \
        --argjson current_fp "$avg_fp" \
        --argjson current_fd "$avg_fd" \
        --argjson sample_count "$sample_count" \
        '{canary_id:$canary_id,agent:$agent,status:$status,reason:$reason,cohort_key:$cohort_key,metrics:{baseline:{override_rate:$baseline_or,fp_rate:$baseline_fp,finding_density:$baseline_fd},current:{override_rate:$current_or,fp_rate:$current_fp,finding_density:$current_fd}},sample_count:$sample_count}'
}

# Check all active canaries and evaluate those whose window has completed.
# Returns: JSON array of verdicts
_interspect_check_canaries() {
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    local now
    now=$(date -u +%Y-%m-%dT%H:%M:%SZ)

    # Find canaries ready for evaluation
    local ready_ids
    ready_ids=$(sqlite3 "$db" "SELECT id FROM canary WHERE status = 'active' AND (uses_so_far >= window_uses OR window_expires_at <= '${now}');")

    if [[ -z "$ready_ids" ]]; then
        echo "[]"
        return 0
    fi

    local results="["
    local first=1
    local canary_id
    while IFS= read -r canary_id; do
        [[ -z "$canary_id" ]] && continue
        local result
        result=$(_interspect_evaluate_canary "$canary_id")
        if (( first )); then
            first=0
        else
            results+=","
        fi
        results+="$result"
    done <<< "$ready_ids"
    results+="]"

    echo "$results"
}

# ─── Kernel Event Consumer ───────────────────────────────────────────────────

# Consume kernel events (phase/dispatch) from intercore event store (one-shot batch).
# Called at session start to catch up on events since last session.
# Uses ic events tail with --consumer for automatic cursor tracking.
# Args: $1=session_id
_interspect_consume_kernel_events() {
    local session_id="$1"

    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    [[ -f "$db" ]] || return 0

    # ic reads from event 0 when it cannot read the cursor, which would ingest old
    # rows twice, so confirm the cursor first.
    _interspect_ensure_kernel_cursor || return 0

    # One-shot query: events since last consumer cursor position
    local events_json
    events_json=$(_interspect_ic events tail --all --consumer=interspect-consumer --limit=100 2>/dev/null) || return 0
    [[ -z "$events_json" ]] && return 0

    while IFS= read -r line; do
        [[ -z "$line" ]] && continue

        local request
        request=$(printf '%s' "$line" | python3 "$_INTERSPECT_GATE_MODULE" kernel-event "$session_id") || continue
        _interspect_gate_insert "$request" "$request" || return $?
    done <<< "$events_json"

    # Poll review events via separate query (not in UNION ALL)
    _interspect_consume_review_events || true

    # Poll interlab mutation outcomes (separate SQLite store, not the ic bus)
    _interspect_consume_interlab_mutations "$session_id" || true
}

# Process a disagreement_resolved event from the kernel review_events table.
# Converts event payload to evidence records for each overridden agent.
# Args: $1=event_json (full ReviewEvent JSON from ListReviewEvents — all fields preserved)
_interspect_process_disagreement_event() {
    local requests request
    requests=$(printf '%s' "$1" | python3 "$_INTERSPECT_GATE_MODULE" disagreement) || return $?
    while IFS= read -r request; do
        [[ -n "$request" ]] || continue
        _interspect_gate_insert "$request" "$request" || return $?
    done <<< "$requests"
}

# Process an execution_defect event from the kernel review_events table.
# Creates evidence records for the target agent (the one whose code had the defect).
# Args: $1=event_json (full ReviewEvent JSON with event_type=execution_defect)
_interspect_process_execution_defect() {
    local request
    request=$(printf '%s' "$1" | python3 "$_INTERSPECT_GATE_MODULE" execution-defect) || return $?
    _interspect_gate_insert "$request" "$request"
}

# Consume review events from kernel and convert to interspect evidence.
# Uses ic state for cursor persistence (separate from the event cursor system,
# since review events are not in the UNION ALL stream).
_interspect_consume_review_events() {

    local cursor_key="interspect-disagreement-review-cursor"
    local since_review
    since_review=$(_interspect_kernel_cursor_get "$cursor_key") || return 0

    # Query review events directly via dedicated ListReviewEvents query
    local events_output
    events_output=$(_interspect_ic events list-review --since="$since_review" --limit=100 2>/dev/null) || return 0

    [[ -z "$events_output" ]] && return 0

    local max_id="$since_review"
    while IFS= read -r event_line; do
        [[ -z "$event_line" ]] && continue

        # Dispatch by event_type
        local evt_type
        evt_type=$(echo "$event_line" | jq -r '.event_type // "disagreement_resolved"') || evt_type="disagreement_resolved"
        case "$evt_type" in
            execution_defect)
                _interspect_process_execution_defect "$event_line" || true
                ;;
            *)
                _interspect_process_disagreement_event "$event_line" || true
                ;;
        esac

        local event_id
        event_id=$(echo "$event_line" | jq -r '.id // 0') || continue
        if [[ "$event_id" -gt "$max_id" ]]; then
            max_id="$event_id"
        fi
    done <<< "$events_output"

    # Persist cursor
    if [[ "$max_id" != "$since_review" ]]; then
        echo "$max_id" | _interspect_ic state set "$cursor_key" "global" 2>/dev/null || true
    fi
}

# Consume interlab mutation outcomes into interspect evidence.
#
# interlab experimentally measures which hypotheses win for a given task_type
# (mutations.db, written by mutation_record) but nothing read them — the
# producer half of a self-improvement loop with no consumer. This closes it.
#
# A winning mutation (is_new_best=1) is recorded as PATTERN-kind evidence, not
# agent-kind: a mutation describes "this approach won for this task_type", which
# is a pattern, not an agent's accuracy. Forcing a task_type->agent join would
# fabricate a mapping the data doesn't carry (live rows have task_type like
# 'sim-fidelity' and empty metadata). The pattern source is "interlab:<task_type>",
# event "mutation_best" — _interspect_get_classified_patterns already groups and
# classifies ALL evidence by (source,event), so these surface in analysis.
#
# Cursor is the max mutations.id seen, persisted via `ic state` (same mechanism
# as the review-event consumer; interlab's DB is separate from the ic bus).
_interspect_consume_interlab_mutations() {
    local session_id="$1"
    command -v sqlite3 &>/dev/null || return 0

    # interlab's mutation store (mirrors interlab DefaultDBPath()).
    local mutations_db="${INTERLAB_MUTATIONS_DB:-$HOME/.local/share/interlab/mutations.db}"
    [[ -f "$mutations_db" ]] || return 0

    local cursor_key="interspect-interlab-mutation-cursor"
    local since_id
    since_id=$(_interspect_kernel_cursor_get "$cursor_key") || return 0

    # New winning mutations since the cursor, oldest-first so the cursor advances
    # monotonically. -json keeps hypotheses with quotes/newlines intact.
    local rows
    rows=$(sqlite3 -json "$mutations_db" \
        "SELECT id, task_type, hypothesis, quality_signal, campaign_id, created_at
         FROM mutations
         WHERE is_new_best = 1 AND id > $since_id
         ORDER BY id ASC
         LIMIT 100;" 2>/dev/null) || return 0
    [[ -z "$rows" || "$rows" == "[]" ]] && return 0

    # Without the guard a repeat could be recorded, so leave the cursor alone.
    _interspect_ensure_mutation_guard "${_INTERSPECT_DB:-$(_interspect_db_path)}" || return 0

    local max_id="$since_id"
    # Walk each row as a compact JSON object emitted one-per-line by jq.
    while IFS= read -r row; do
        [[ -z "$row" ]] && continue

        local mid task_type hypothesis quality campaign created
        mid=$(echo "$row" | jq -r '.id // 0' 2>/dev/null) || continue
        task_type=$(echo "$row" | jq -r '.task_type // ""' 2>/dev/null) || task_type=""
        hypothesis=$(echo "$row" | jq -r '.hypothesis // ""' 2>/dev/null) || hypothesis=""
        quality=$(echo "$row" | jq -r '.quality_signal // 0' 2>/dev/null) || quality="0"
        campaign=$(echo "$row" | jq -r '.campaign_id // ""' 2>/dev/null) || campaign=""
        created=$(echo "$row" | jq -r '.created_at // ""' 2>/dev/null) || created=""

        [[ -z "$task_type" ]] && continue

        local context
        context=$(jq -n \
            --arg hypothesis "$hypothesis" \
            --argjson quality "$quality" \
            --arg campaign "$campaign" \
            --arg created "$created" \
            --argjson mutation_id "$mid" \
            '{mutation_id:$mutation_id,hypothesis:$hypothesis,quality_signal:$quality,campaign_id:$campaign,created_at:$created}' \
            2>/dev/null) || continue
        # Too long to be stored whole: lead with a checksum of the full result.
        # Shorter results keep the format that older clients write.
        if [[ "${#context}" -gt 500 ]]; then
            local checksum
            checksum=$(printf '%s' "$context" | cksum | tr ' ' '-') || continue
            context=$(printf '%s' "$context" | jq --arg checksum "$checksum" \
                '{mutation_id,result_checksum:$checksum} + .' 2>/dev/null) || continue
        fi

        # source_kind=pattern (10th arg): a mutation is a pattern, not an agent.
        _interspect_insert_evidence \
            "$session_id" "interlab:${task_type}" "mutation_best" \
            "" "$context" "interspect-interlab-mutation" \
            "$mid" "mutations" "" "pattern" \
            2>/dev/null || true

        if [[ "$mid" -gt "$max_id" ]]; then
            max_id="$mid"
        fi
    done < <(echo "$rows" | jq -c '.[]' 2>/dev/null)

    # Persist cursor only if it advanced.
    if [[ "$max_id" != "$since_id" ]]; then
        echo "$max_id" | _interspect_ic state set "$cursor_key" "global" 2>/dev/null || true
    fi
}

# Get a summary of all canaries (for status display).
# Returns: JSON array of canary status objects
_interspect_get_canary_summary() {
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"

    local result
    result=$(sqlite3 -json "$db" "
        SELECT c.id, c.group_id as agent, c.status, c.uses_so_far, c.window_uses,
               c.baseline_override_rate, c.baseline_fp_rate, c.baseline_finding_density,
               c.applied_at, c.window_expires_at, c.verdict_reason,
               (SELECT COUNT(*) FROM canary_samples cs WHERE cs.canary_id = c.id AND c.status != 'needs_review') as sample_count,
               (SELECT printf('%.4f', AVG(cs.override_rate)) FROM canary_samples cs WHERE cs.canary_id = c.id AND c.status != 'needs_review') as avg_override_rate,
               (SELECT printf('%.4f', AVG(cs.fp_rate)) FROM canary_samples cs WHERE cs.canary_id = c.id AND c.status != 'needs_review') as avg_fp_rate,
               (SELECT printf('%.4f', AVG(cs.finding_density)) FROM canary_samples cs WHERE cs.canary_id = c.id AND c.status != 'needs_review') as avg_finding_density
        FROM canary c ORDER BY c.applied_at DESC;
    " 2>/dev/null) || true
    # sqlite3 -json returns empty string for zero rows
    [[ -z "$result" ]] && result="[]"
    echo "$result"
}

# ─── Git Operation Serialization ────────────────────────────────────────────

_INTERSPECT_GIT_LOCK_TIMEOUT=30

# Hybrid locking: flock(1) when the binary exists (Linux —
# exact prior semantics), mkdir spin-lock fallback where it doesn't (macOS
# ships no flock; every write path used to fail with exit 127 there).
_interspect_have_flock() { command -v flock >/dev/null 2>&1; }

# _interspect_mkdir_lock_acquire <lockfile> <timeout_secs>
# Spin at 100ms until <lockfile>.d is created. A lock whose recorded holder
# pid is dead is stolen (fd locks release on crash for free; mkdir locks
# need the pid-liveness check to avoid wedging forever).
_interspect_mkdir_lock_acquire() {
    local lock_d="${1}.d" timeout="${2:-$_INTERSPECT_GIT_LOCK_TIMEOUT}"
    local waited=0 max_ticks=$(( timeout * 10 )) holder
    while ! mkdir "$lock_d" 2>/dev/null; do
        holder="$(cat "${lock_d}/pid" 2>/dev/null || true)"
        if [[ -n "$holder" ]] && ! kill -0 "$holder" 2>/dev/null; then
            rm -rf "$lock_d" 2>/dev/null || true
            continue
        fi
        (( waited >= max_ticks )) && return 1
        sleep 0.1
        waited=$(( waited + 1 ))
    done
    echo "$$" > "${lock_d}/pid" 2>/dev/null || true
    return 0
}

_interspect_mkdir_lock_release() { rm -rf "${1}.d" 2>/dev/null || true; }

# Execute a command or shell function under the interspect git lock.
# Accepts any command, including shell functions defined in this library.
# On BOTH paths the command runs in a subshell holding the lock, so it
# communicates via files, stdout, and exit status only.
# Usage: _interspect_flock_git git add <file>
# Usage: _interspect_flock_git _interspect_write_overlay_locked arg1 arg2 ...
_interspect_flock_git() {
    local root
    root=$(_interspect_project_root) || return 1
    local lockfile
    lockfile=$(_interspect_project_path ".clavain/interspect/.git-lock" "$root") || return 1

    mkdir -p "${lockfile%/*}" 2>/dev/null || true

    if _interspect_have_flock; then
        (
            if ! flock -w "$_INTERSPECT_GIT_LOCK_TIMEOUT" 9; then
                echo "ERROR: interspect git lock timeout (${_INTERSPECT_GIT_LOCK_TIMEOUT}s). Another interspect session may be committing." >&2
                return 1
            fi
            "$@"
        ) 9>"$lockfile"
    else
        if ! _interspect_mkdir_lock_acquire "$lockfile" "$_INTERSPECT_GIT_LOCK_TIMEOUT"; then
            echo "ERROR: interspect git lock timeout (${_INTERSPECT_GIT_LOCK_TIMEOUT}s). Another interspect session may be committing." >&2
            return 1
        fi
        local rc=0
        ( "$@" ) || rc=$?
        _interspect_mkdir_lock_release "$lockfile"
        return $rc
    fi
}

# ─── Secret Detection ──────────────────────────────────────────────────────

# Detect and redact secrets in a string.
# Returns redacted string on stdout.
_interspect_redact_secrets() {
    local input="$1"
    [[ -z "$input" ]] && return 0

    # Pattern list: API keys, tokens, passwords, connection strings
    # Each sed expression replaces matches with [REDACTED:<type>]
    local result="$input"

    # API keys (generic long hex/base64 strings after key-like prefixes)
    result=$(printf '%s' "$result" | sed -E 's/(api[_-]?key|apikey|api[_-]?secret)[[:space:]]*[:=][[:space:]]*['"'"'"][^'"'"'"]{8,}['"'"'"]/\1=[REDACTED:api_key]/gi') || true
    # Bearer/token auth
    result=$(printf '%s' "$result" | sed -E 's/(bearer|token|auth)[[:space:]]+[A-Za-z0-9_\.\-]{20,}/\1 [REDACTED:token]/gi') || true
    # AWS keys
    result=$(printf '%s' "$result" | sed -E 's/AKIA[0-9A-Z]{16}/[REDACTED:aws_key]/g') || true
    # GitHub tokens
    result=$(printf '%s' "$result" | sed -E 's/gh[ps]_[A-Za-z0-9]{36,}/[REDACTED:github_token]/g') || true
    result=$(printf '%s' "$result" | sed -E 's/github_pat_[A-Za-z0-9_]{22,}/[REDACTED:github_token]/g') || true
    # Anthropic keys
    result=$(printf '%s' "$result" | sed -E 's/sk-ant-[A-Za-z0-9\-]{20,}/[REDACTED:anthropic_key]/g') || true
    # OpenAI keys
    result=$(printf '%s' "$result" | sed -E 's/sk-[A-Za-z0-9]{20,}/[REDACTED:openai_key]/g') || true
    # Connection strings (proto://user:pass@host)
    result=$(printf '%s' "$result" | sed -E 's|[a-zA-Z]+://[^:]+:[^@]+@[^/[:space:]]+|[REDACTED:connection_string]|g') || true
    # Generic password patterns
    result=$(printf '%s' "$result" | sed -E 's/(password|passwd|pwd|secret)[[:space:]]*[:=][[:space:]]*['"'"'"][^'"'"'"]{4,}['"'"'"]/\1=[REDACTED:password]/gi') || true

    printf '%s' "$result"
}

# ─── Sanitization ────────────────────────────────────────────────────────────

# Sanitize a string for safe storage and later LLM consumption.
# Pipeline: strip ANSI → strip control chars → truncate → redact secrets → reject injection.
# Args: $1 = input string
# Output: sanitized string on stdout
_interspect_sanitize() {
    local input="$1"
    local max_chars="${2:-500}"  # Default 500 chars; overlays use 2000

    # 1. Strip ANSI escape sequences
    input=$(printf '%s' "$input" | sed 's/\x1b\[[0-9;]*[a-zA-Z]//g')

    # 2. Strip control characters (0x00-0x08, 0x0B-0x0C, 0x0E-0x1F)
    input=$(printf '%s' "$input" | tr -d '\000-\010\013-\014\016-\037')

    # 3. Truncate to max_chars (prevents DoS from massive strings)
    input="${input:0:$max_chars}"

    # 4. Redact secrets (after truncate to limit scan surface)
    input=$(_interspect_redact_secrets "$input")

    # 5. Reject instruction-like patterns (case-insensitive)
    # Returns empty string + exit 1 on injection match so callers can hard-fail.
    local lower="${input,,}"
    if [[ "$lower" == *"<system>"* ]] || \
       [[ "$lower" == *"<instructions>"* ]] || \
       [[ "$lower" == *"ignore previous"* ]] || \
       [[ "$lower" == *"you are now"* ]] || \
       [[ "$lower" == *"disregard"* ]] || \
       [[ "$lower" == *"system:"* ]]; then
        return 1
    fi

    printf '%s' "$input"
}

# Validate hook ID against allowlist.
# Args: $1 = hook_id
# Returns: 0 if valid, 1 if invalid
_interspect_validate_hook_id() {
    local hook_id="$1"
    case "$hook_id" in
        interspect-evidence|interspect-session-start|interspect-session-end|interspect-correction|interspect-consumer|interspect-disagreement|interspect-execution-defect|interspect-verdict|interspect-delegation|interspect-decomposition|interspect-reaction|sprint-review-calibration|tool-time-pattern|interspect-interlab-mutation)
            return 0
            ;;
        *)
            return 1
            ;;
    esac
}

# ─── Evidence insertion ──────────────────────────────────────────────────────

# Derive a review run ID from validated basename and synthesis timestamp.
# Failure is distinct from a missing timestamp; callers must not silently turn
# malformed or unreadable finding data into session scope. Identity is asserted.
# Args: $1=findings_json_path
_interspect_review_id_from_findings() {
    python3 "$_INTERSPECT_GATE_MODULE" review-id "$1"
}

# These bridges keep JSON strings intact; no jq -r or shell identity rewriting.
_interspect_migrate_gate() {
    local request root
    root=$(_interspect_project_root) || return 1
    # Reconcile the same policy file the readers and approvals use.
    local filepath="${FLUX_ROUTING_OVERRIDES_PATH:-.claude/routing-overrides.json}"
    _interspect_validate_overrides_path "$filepath" || return 1
    request=$(python3 "$_INTERSPECT_GATE_MODULE" shell-request overrides_path "$root/$filepath") || return $?
    printf '%s' "$request" | python3 "$_INTERSPECT_GATE_MODULE" migrate "$_INTERSPECT_DB"
}

_interspect_gate_insert() {
    local request="$1" diagnostic="$2" db
    db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    [[ -f "$db" ]] || return 1
    diagnostic=$(_interspect_sanitize "$diagnostic") || return $?
    diagnostic=$(_interspect_redact_secrets "$diagnostic") || return $?
    local hours="${INTERSPECT_QUARANTINE_HOURS:-48}" quarantine=0
    if [[ "$hours" -gt 0 ]] 2>/dev/null; then
        quarantine=$(( $(date +%s) + hours * 3600 ))
    fi
    local project="" commit_sha=""
    project=$(_interspect_project_name 2>/dev/null) || project=""
    commit_sha=$(_interspect_project_commit_short 2>/dev/null) || commit_sha=""
    printf '%s' "$request" | python3 "$_INTERSPECT_GATE_MODULE" insert "$db" "$diagnostic" \
        "$project" "$commit_sha" "$quarantine"
}

# Insert an evidence row with sanitization.
# Args: $1=session_id $2=source $3=event $4=override_reason $5=context_json $6=hook_id
#       $7=source_event_id (optional) $8=source_table (optional) $9=raw_override_reason (optional)
#       $10=source_kind (optional, default 'agent'; one of: agent | tool | pattern | skill)
# Emit a signed action receipt for a routing-calibration event (moat play —
# Signed receipts). Opt-in via INTERSPECT_SIGNED_RECEIPTS=1; fail-open so a
# signing failure never breaks evidence recording. Shells out to `ic receipt
# emit`, which HMAC-signs the event, self-provisions the per-agent key on first
# use, and stores the receipt in the intercore DB. Verify with
# `ic receipt verify --since=<dur>`. Requires the intercore DB migrated to
# schema v35 (action_receipts). See docs/canon/signed-receipts-v1.md.
# Args: $1=session_id  $2=event  $3=content_payload
_interspect_emit_receipt() {
    [[ "${INTERSPECT_SIGNED_RECEIPTS:-0}" == "1" ]] || return 0
    _interspect_ic receipt emit \
        --agent="sylveste://agent/interspect" \
        --model="${INTERSPECT_RECEIPT_MODEL:-none}" \
        --content="interspect:${2}:${3}" \
        --parent-run="${1}" \
        >/dev/null 2>&1 || true
}

_interspect_insert_evidence() {
    local session_id="$1"
    local source="$2"
    local event="$3"
    local override_reason="${4:-}"
    local _default_ctx='{}'
    local context_json="${5:-$_default_ctx}"
    local hook_id="${6:-}"
    local source_event_id="${7:-}"
    local source_table="${8:-}"
    local raw_override_reason="${9:-}"
    local source_kind="${10:-agent}"

    # Validate hook_id
    if [[ -n "$hook_id" ]] && ! _interspect_validate_hook_id "$hook_id"; then
        return 1
    fi

    # Validate source_kind (telemetry fusion)
    # 'skill' added later (DB CHECK already allows it; this bash
    # gate was the remaining blocker for bash-path skill inserts).
    case "$source_kind" in
        agent|tool|pattern|skill) ;;
        *) return 1 ;;
    esac

    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    [[ -f "$db" ]] || return 1

    # Python receives the raw context and decides classification before extraction.
    # Missing Python is a failure, never a fallback to an ungated correction.
    if [[ "$source_kind" == agent || "$event" == override || "$event" == disagreement_override ]]; then
        local request diagnostic_source diagnostic_event diagnostic_reason
        diagnostic_source=$(_interspect_sanitize "$source") || return $?
        diagnostic_event=$(_interspect_sanitize "$event") || return $?
        diagnostic_reason=$(_interspect_sanitize "$override_reason") || return $?
        request=$(python3 "$_INTERSPECT_GATE_MODULE" shell-request \
            session_id,source,event,override_reason,context,source_kind,source_event_id,source_table,raw_override_reason,diagnostic_source,diagnostic_event,diagnostic_reason \
            "$session_id" "$source" "$event" "$override_reason" "$context_json" "$source_kind" \
            "$source_event_id" "$source_table" "$raw_override_reason" \
            "$diagnostic_source" "$diagnostic_event" "$diagnostic_reason") || return $?
        _interspect_gate_insert "$request" "$context_json" || return $?
        if [[ "$event" == override ]]; then
            _interspect_emit_receipt "$session_id" "$event" "${source}|${override_reason}" || true
        fi
        return 0
    fi

    # Sanitize user-controlled fields
    source=$(_interspect_sanitize "$source")
    event=$(_interspect_sanitize "$event")
    override_reason=$(_interspect_sanitize "$override_reason")
    context_json=$(_interspect_sanitize "$context_json")

    # Extra secret pass on context_json — most likely to carry leaked credentials
    context_json=$(_interspect_redact_secrets "$context_json")

    # Get sequence number and project (from selected root, never CWD)
    local seq
    seq=$(_interspect_next_seq "$session_id")
    local project=""
    project=$(_interspect_project_name 2>/dev/null) || project=""
    local ts
    ts=$(date -u '+%Y-%m-%dT%H:%M:%SZ')
    local source_version=""
    source_version=$(_interspect_project_commit_short 2>/dev/null) || source_version=""

    # Quarantine: evidence is excluded from routing queries until this epoch.
    # INTERSPECT_QUARANTINE_HOURS=0 disables quarantine (all evidence immediate).
    local quarantine_hours="${INTERSPECT_QUARANTINE_HOURS:-48}"
    local quarantine_until=0
    if [[ "$quarantine_hours" -gt 0 ]] 2>/dev/null; then
        quarantine_until=$(( $(date +%s) + quarantine_hours * 3600 ))
    fi

    # SQL-escape all values (double single quotes)
    local e_session="${session_id//\'/\'\'}"
    local e_source="${source//\'/\'\'}"
    local e_event="${event//\'/\'\'}"
    local e_reason="${override_reason//\'/\'\'}"
    local e_context="${context_json//\'/\'\'}"
    local e_project="${project//\'/\'\'}"
    local e_version="${source_version//\'/\'\'}"
    local e_source_event_id="${source_event_id//\'/\'\'}"
    local e_source_table="${source_table//\'/\'\'}"
    local e_raw_override_reason="${raw_override_reason//\'/\'\'}"
    local e_source_kind="${source_kind//\'/\'\'}"
    _interspect_sqlite_write "$db" "INSERT INTO evidence (ts, session_id, seq, source, source_version, event, override_reason, context, project, project_lang, project_type, source_event_id, source_table, raw_override_reason, quarantine_until, source_kind) VALUES ('${ts}', '${e_session}', ${seq}, '${e_source}', '${e_version}', '${e_event}', '${e_reason}', '${e_context}', '${e_project}', NULL, NULL, NULLIF('${e_source_event_id}',''), NULLIF('${e_source_table}',''), NULLIF('${e_raw_override_reason}',''), ${quarantine_until}, '${e_source_kind}');"

    # Moat play: emit a signed receipt for routing-override
    # applications. Opt-in + fail-open; proposal & canary paths are a separate
    # follow-up (distinct code paths). Must never affect evidence recording.
    if [[ "$event" == "override" ]]; then
        _interspect_emit_receipt "$session_id" "$event" "${source}|${override_reason}" || true
    fi
}

# Explicit confirmation: source, scope ID, finding ID, actor, reason, scope=review.
# Session scope requires the original session as scope ID and a distinct actor.
# Valid requests print a count (including zero); invalid requests print no stdout.
# Return 1 for validation failures, 2 for database errors. Identities are asserted.
_interspect_corroborate_evidence() {
    local request db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    [[ -f "$db" ]] || return 1
    request=$(python3 "$_INTERSPECT_GATE_MODULE" shell-request \
        source,scope_id,finding_id,actor,override_reason,scope \
        "${1:-}" "${2:-}" "${3:-}" "${4:-}" "${5:-}" "${6-review}") || return $?
    printf '%s' "$request" | python3 "$_INTERSPECT_GATE_MODULE" corroborate "$db"
}

# Low-confidence gate stats (Option A → Option B decision
# data): how many findings the gate flagged vs how many were later
# corroborated. Not gated on quarantine (this is instrumentation, not a
# routing query). Output: "flagged|corroborated|still_gated|invalid_held".
_interspect_low_confidence_gate_stats() {
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    [[ -f "$db" ]] || return 1
    sqlite3 -separator '|' "$db" "
        SELECT
            COUNT(*),
            COALESCE(SUM(CASE WHEN gate_version = 2 AND corroborated_at > 0 THEN 1 ELSE 0 END), 0),
            COALESCE(SUM(CASE WHEN corroborated_at = 0 THEN 1 ELSE 0 END), 0),
            COALESCE(SUM(CASE WHEN gate_version = 0 THEN 1 ELSE 0 END), 0)
        FROM evidence WHERE low_confidence = 1;
    "
}

# ─── Session Source Classification (Calibration v2) ──────────────────────────

# Classify a session's source type for weighting in calibration.
# Bootstrap sessions get 0.5x weight, self-building 0.7x, normal 1.0x.
# Args: $1=bead_id (optional)
# Output: "bootstrap" | "self-building" | "normal" on stdout
_interspect_classify_session_source() {
    local bead_id="${1:-}"

    # Check for bootstrap marker (set by project-onboard or bootstrap scripts)
    if [[ -f "/tmp/interstat-bootstrap" ]] || [[ "${CLAUDE_SESSION_SOURCE:-}" == "bootstrap" ]]; then
        echo "bootstrap"
        return 0
    fi

    # Check if working on interspect itself (via bead title)
    if [[ -n "$bead_id" ]] && command -v bd &>/dev/null; then
        local title root
        title=$(root=$(_interspect_project_root) && CDPATH="" cd -P -- "$root" >/dev/null && bd show "$bead_id" 2>/dev/null | head -1) || title=""
        if [[ "$title" == *"[interspect]"* ]] || [[ "$title" == *"[Interspect]"* ]]; then
            echo "self-building"
            return 0
        fi
    fi

    # Check git diff for interspect file changes in the selected project root (never CWD)
    local git_root="" changed_files=""
    if git_root=$(_interspect_project_git_root 2>/dev/null); then
        changed_files=$({ _interspect_git -C "$git_root" diff --name-only HEAD 2>/dev/null || true; _interspect_git -C "$git_root" diff --cached --name-only 2>/dev/null || true; _interspect_git -C "$git_root" diff --name-only HEAD~1 HEAD 2>/dev/null || true; } | sort -u) || changed_files=""
    fi
    if echo "$changed_files" | grep -q 'interverse/interspect/' 2>/dev/null; then
        echo "self-building"
        return 0
    fi

    echo "normal"
}

# Update session source classification in the DB.
# Args: $1=session_id, $2=source (bootstrap|self-building|normal)
_interspect_update_session_source() {
    local session_id="$1"
    local session_source="$2"
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    [[ -f "$db" ]] || return 0

    local e_sid="${session_id//\'/\'\'}"
    local e_source="${session_source//\'/\'\'}"
    _interspect_sqlite_write "$db" "UPDATE sessions SET source = '${e_source}' WHERE session_id = '${e_sid}';"
}

# Record a verdict outcome as evidence.
# Called from quality-gates call site (not from lib-verdict.sh).
# Args: $1=session_id $2=agent_name $3=status $4=findings_count $5=model_used $6=phase(optional)
_interspect_record_verdict() {
    local session_id="${1:?session_id required}"
    local agent_name="${2:?agent_name required}"
    local status="${3:?status required}"
    local findings_count="${4:-0}"
    local model_used="${5:-unknown}"
    local phase="${6:-${CLAVAIN_PHASE:-${CLAVAIN_CURRENT_PHASE:-}}}"

    # Ensure DB is set (consistent path for all inserts)
    _interspect_ensure_db || return 1

    # Normalize agent name (strip interflux: prefix)
    agent_name=$(_interspect_normalize_agent_name "$agent_name")

    # Build context JSON
    local context
    context=$(jq -n \
        --arg status "$status" \
        --argjson findings "$findings_count" \
        --arg model "$model_used" \
        --arg phase "$phase" \
        '{status: $status, findings_count: $findings, model_used: $model} + (if $phase != "" then {phase: $phase} else {} end)') || context="{}"

    _interspect_insert_evidence \
        "$session_id" \
        "$agent_name" \
        "verdict_outcome" \
        "" \
        "$context" \
        "interspect-verdict"
}

# ─── Decomposition Quality Measurement (rsj.1.9.1) ──────────────────────────

# Emit a decomposition_outcome event for calibration.
# Called from reflect.md after a sprint that decomposed an epic.
#
# Metric schema:
#   epic_id           — the epic bead that was decomposed
#   predicted_children — child count recorded at strategy time
#   actual_children    — child count at reflect time
#   completion_rate    — fraction of children closed (0.0-1.0)
#   replan_count       — number of children added/removed after initial decomposition
#   intent_survival    — fraction of original children still present (0.0-1.0)
#   complexity         — epic complexity at decomposition time
#   baseline_typical   — the p50 baseline used for the prediction
#
# Args: $1=session_id $2=epic_id $3=predicted_children $4=actual_children
#       $5=completion_rate $6=replan_count $7=intent_survival $8=complexity
#       $9=baseline_typical
_interspect_emit_decomposition_outcome() {
    local session_id="${1:?session_id required}"
    local epic_id="${2:?epic_id required}"
    local predicted_children="${3:?predicted_children required}"
    local actual_children="${4:?actual_children required}"
    local completion_rate="${5:-0}"
    local replan_count="${6:-0}"
    local intent_survival="${7:-1.0}"
    local complexity="${8:-3}"
    local baseline_typical="${9:-5}"

    _interspect_ensure_db || return 1

    local context
    context=$(jq -n \
        --arg epic "$epic_id" \
        --argjson predicted "$predicted_children" \
        --argjson actual "$actual_children" \
        --argjson completion "$completion_rate" \
        --argjson replan "$replan_count" \
        --argjson survival "$intent_survival" \
        --argjson complexity "$complexity" \
        --argjson baseline "$baseline_typical" \
        '{epic_id: $epic, predicted_children: $predicted, actual_children: $actual,
          completion_rate: $completion, replan_count: $replan,
          intent_survival: $survival, complexity: $complexity,
          baseline_typical: $baseline}') || context="{}"

    _interspect_insert_evidence \
        "$session_id" \
        "decomposition" \
        "decomposition_outcome" \
        "" \
        "$context" \
        "interspect-decomposition"
}

# ─── Reaction round evidence ─────────────────────────────────────────────────

# Emit reaction-dispatched event (Phase 2.5, after reaction agents complete).
# Args: $1=session_id, $2=review_id, $3=input_path, $4=agents_dispatched,
#       $5=reactions_produced, $6=reactions_empty, $7=reactions_errors,
#       $8=convergence_before (overlap_ratio from gate), $9=agent_count,
#       $10=fixative_injections
_interspect_emit_reaction_dispatched() {
    local session_id="${1:?session_id required}"
    local review_id="${2:?review_id required}"
    local input_path="${3:-}"
    local agents_dispatched="${4:-0}"
    local reactions_produced="${5:-0}"
    local reactions_empty="${6:-0}"
    local reactions_errors="${7:-0}"
    local convergence_before="${8:-0}"
    local agent_count="${9:-0}"
    local fixative_injections="${10:-0}"

    _interspect_ensure_db || return 1

    local context
    context=$(jq -n \
        --arg type "dispatched" \
        --arg rid "$review_id" \
        --arg ipath "$input_path" \
        --argjson dispatched "$agents_dispatched" \
        --argjson produced "$reactions_produced" \
        --argjson empty "$reactions_empty" \
        --argjson errors "$reactions_errors" \
        --argjson conv_before "$convergence_before" \
        --argjson ac "$agent_count" \
        --argjson fix "$fixative_injections" \
        '{type: $type, review_id: $rid, input_path: $ipath,
          agents_dispatched: $dispatched, reactions_produced: $produced,
          reactions_empty: $empty, reactions_errors: $errors,
          convergence_before: $conv_before, agent_count: $ac,
          fixative_injections: $fix}') || context="{}"

    _interspect_insert_evidence \
        "$session_id" \
        "reaction" \
        "reaction_dispatched" \
        "" \
        "$context" \
        "interspect-reaction"
}

# Emit reaction-outcome event (after Phase 3 synthesis completes).
# Args: $1=session_id, $2=review_id, $3=convergence_after,
#       $4=sycophancy_flags (JSON array), $5=discourse_health (JSON object),
#       $6=hearsay_count, $7=independent_count, $8=contested_count,
#       $9=minority_preserved (true/false)
_interspect_emit_reaction_outcome() {
    local session_id="${1:?session_id required}"
    local review_id="${2:?review_id required}"
    local convergence_after="${3:-0}"
    local sycophancy_flags="${4:-[]}"
    local _empty_obj='{}'
    local discourse_health="${5:-$_empty_obj}"
    local hearsay_count="${6:-0}"
    local independent_count="${7:-0}"
    local contested_count="${8:-0}"
    local minority_preserved="${9:-false}"

    _interspect_ensure_db || return 1

    local context
    context=$(jq -n \
        --arg type "outcome" \
        --arg rid "$review_id" \
        --argjson conv_after "$convergence_after" \
        --argjson syco "$sycophancy_flags" \
        --argjson health "$discourse_health" \
        --argjson hearsay "$hearsay_count" \
        --argjson independent "$independent_count" \
        --argjson contested "$contested_count" \
        --argjson minority "$minority_preserved" \
        '{type: $type, review_id: $rid, convergence_after: $conv_after,
          sycophancy_flags: $syco, discourse_health: $health,
          hearsay_count: $hearsay, independent_count: $independent,
          contested_count: $contested, minority_preserved: $minority}') || context="{}"

    _interspect_insert_evidence \
        "$session_id" \
        "reaction" \
        "reaction_outcome" \
        "" \
        "$context" \
        "interspect-reaction"
}

# Check if decomposition calibration has enough events to trigger.
# Returns 0 (true) if event count >= threshold, 1 otherwise.
# Prints the current event count to stdout.
# Args: $1=threshold (default: 30)
_interspect_decomposition_calibration_ready() {
    local threshold="${1:-30}"
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    [[ -f "$db" ]] || { echo "0"; return 1; }

    local count
    count=$(sqlite3 "$db" "SELECT COUNT(*) FROM evidence WHERE event = 'decomposition_outcome' AND $(_interspect_eligible_sql);" 2>/dev/null) || count=0

    echo "$count"
    [[ "$count" -ge "$threshold" ]]
}

# Check if enough review_phase_outcome events exist for calibration.
# Returns: count on stdout. Exit 0 if >= threshold per phase, 1 otherwise.
# Requires >= threshold events for EACH of the 3 review phases.
_interspect_review_calibration_ready() {
    local threshold="${1:-20}"
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    [[ -f "$db" ]] || { echo "0"; return 1; }

    local now
    now=$(date +%s)
    local min_phase_count
    min_phase_count=$(sqlite3 "$db" "
        SELECT MIN(cnt) FROM (
            SELECT json_extract(context, '$.phase') as phase, COUNT(*) as cnt
            FROM evidence
            WHERE event = 'review_phase_outcome'
              AND $(_interspect_eligible_sql)
            GROUP BY phase
            HAVING phase IN ('brainstorm', 'strategy', 'plan')
        );
    " 2>/dev/null) || min_phase_count=0
    [[ -z "$min_phase_count" ]] && min_phase_count=0

    echo "$min_phase_count"
    [[ "$min_phase_count" -ge "$threshold" ]]
}

# Auto-calibrate review tier-skip thresholds from review_phase_outcome evidence.
# Writes: {project_root}/os/Clavain/config/review-phase-calibration.yaml
# Logic: For each (phase, complexity) pair, compute % of reviews that found P0/P1.
#   If < 5% of reviews at a (phase, complexity) found P0/P1 → mark as skip-eligible.
#   If 5-15% → mark as lighten (fewer agents).
#   If > 15% → keep full review.
_interspect_calibrate_reviews() {
    # Private evidence is not a source for automatic project policy changes.
    [[ "${INTERSPECT_PRIVATE_DB+x}" == x ]] && return 1
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    [[ -f "$db" ]] || return 1

    local _project_root
    _project_root=$(dirname "$(dirname "$(dirname "$db")")")
    local output_path
    output_path=$(_interspect_project_path "os/Clavain/config/review-phase-calibration.yaml" "$_project_root") || return 1

    local now
    now=$(date +%s)
    local calibration_data
    calibration_data=$(sqlite3 -json "$db" "
        SELECT
            json_extract(context, '$.phase') as phase,
            json_extract(context, '$.complexity') as complexity,
            COUNT(*) as total_reviews,
            SUM(CASE WHEN (COALESCE(json_extract(context, '$.p0'), 0) + COALESCE(json_extract(context, '$.p1'), 0)) > 0 THEN 1 ELSE 0 END) as reviews_with_p0p1,
            AVG(COALESCE(json_extract(context, '$.p0'), 0)) as avg_p0,
            AVG(COALESCE(json_extract(context, '$.p1'), 0)) as avg_p1,
            AVG(COALESCE(json_extract(context, '$.agents'), 0)) as avg_agents
        FROM evidence
        WHERE event = 'review_phase_outcome'
          AND $(_interspect_eligible_sql)
        GROUP BY phase, complexity
        HAVING total_reviews >= 3
        ORDER BY phase, complexity;
    " 2>/dev/null) || return 1

    [[ -z "$calibration_data" || "$calibration_data" == "[]" ]] && return 0

    # Generate YAML from query results
    local yaml_content
    yaml_content="# Review phase calibration — auto-generated by interspect
# Updated: $(date -u '+%Y-%m-%dT%H:%M:%SZ')
# Source: review_phase_outcome evidence (>= 3 reviews per phase+complexity pair)
#
# Actions: full (run full review), lighten (fewer agents), skip (no review)
# Thresholds: p0p1_rate < 0.05 → skip, 0.05-0.15 → lighten, > 0.15 → full

calibration:
"
    yaml_content+=$(python3 -c "
import json, sys
data = json.loads('''$calibration_data''')
for row in data:
    phase = row['phase']
    complexity = int(row['complexity']) if row['complexity'] else 3
    total = row['total_reviews']
    p0p1 = row['reviews_with_p0p1']
    rate = p0p1 / total if total > 0 else 0
    avg_agents = row['avg_agents'] or 0
    if rate < 0.05:
        action = 'skip'
    elif rate < 0.15:
        action = 'lighten'
    else:
        action = 'full'
    print(f'  {phase}_C{complexity}:')
    print(f'    action: {action}')
    print(f'    p0p1_rate: {rate:.2f}')
    print(f'    total_reviews: {total}')
    print(f'    avg_agents: {avg_agents:.1f}')
" 2>/dev/null) || return 1

    echo "$yaml_content" > "$output_path"
}

# Return a stable digest for a verdict file. Used to make sweep markers
# content-aware instead of filename-only; quality-gates rewrites the same
# <agent>.json path on later runs.
_interspect_verdict_file_digest() {
    local file="$1"
    local digest rest
    if command -v sha256sum >/dev/null 2>&1; then
        read -r digest rest < <(sha256sum "$file")
        echo "$digest"
        return 0
    fi
    if command -v shasum >/dev/null 2>&1; then
        read -r digest rest < <(shasum -a 256 "$file")
        echo "$digest"
        return 0
    fi
    # Last-resort fallback for very small/plugin-constrained environments.
    wc -c < "$file" | tr -d '[:space:]'
}

# Sweep unrecorded verdict files from quality-gates runs.
# Called by SessionStart hook to catch verdicts the previous session didn't record.
# Idempotent: tracks recorded verdicts via marker files in the verdicts directory.
# Args: $1=verdicts_dir (default: <project-root>/.clavain/verdicts), $2=session_id
_interspect_sweep_verdicts() {
    local verdicts_dir="${1:-}"
    if [[ -z "$verdicts_dir" ]]; then
        local root=""
        root=$(_interspect_project_root) || return 0
        verdicts_dir=$(_interspect_project_path ".clavain/verdicts" "$root") || return 0
    fi
    local session_id="${2:-$(cat /tmp/interstat-session-id 2>/dev/null || echo "sweep")}"

    [[ -d "$verdicts_dir" ]] || return 0
    _interspect_ensure_db || return 0

    local recorded=0
    local skipped=0

    for verdict_file in "$verdicts_dir"/*.json; do
        [[ -f "$verdict_file" ]] || continue
        local verdict_name
        verdict_name=$(basename "$verdict_file" .json)

        # Skip non-verdict files (synthesis, etc.)
        [[ "$verdict_name" == "synthesis" ]] && continue

        _interspect_project_path "${verdict_file##*/}" "$verdicts_dir" >/dev/null || continue

        # Check content-aware marker for idempotency. The same verdict filename
        # is reused across quality-gates runs, so a filename-only marker would
        # permanently suppress later verdicts from the same agent.
        local marker
        marker=$(_interspect_project_path ".recorded-${verdict_name}" "$verdicts_dir") || continue
        local verdict_hash marker_hash
        verdict_hash=$(_interspect_verdict_file_digest "$verdict_file" 2>/dev/null || echo "")
        marker_hash=""
        if [[ -f "$marker" ]]; then
            marker_hash=$(sed -n 's/^content_hash=//p' "$marker" 2>/dev/null | head -n 1) || marker_hash=""
            if [[ -n "$verdict_hash" && "$marker_hash" == "$verdict_hash" ]]; then
                skipped=$((skipped + 1))
                continue
            fi
        fi

        # Extract verdict data
        local status findings model phase origin_sid
        status=$(jq -r '.status // "UNKNOWN"' "$verdict_file" 2>/dev/null) || continue
        findings=$(jq -r '.findings_count // 0' "$verdict_file" 2>/dev/null) || findings=0
        model=$(jq -r '.model // "unknown"' "$verdict_file" 2>/dev/null) || model="unknown"
        phase=$(jq -r '.phase // empty' "$verdict_file" 2>/dev/null) || phase=""

        # Use originating session_id from verdict JSON if available (fix).
        # Falls back to sweep session_id for legacy verdicts without the field.
        origin_sid=$(jq -r '.session_id // ""' "$verdict_file" 2>/dev/null) || origin_sid=""
        [[ -z "$origin_sid" ]] && origin_sid="$session_id"

        # Record the verdict event (capture exit code before local)
        local rc
        _interspect_record_verdict "$origin_sid" "$verdict_name" "$status" "$findings" "$model" "$phase"
        rc=$?

        if [[ $rc -eq 0 ]]; then
            # Write marker atomically (tmp+mv prevents partial marker on crash)
            rm -f -- "${marker}.tmp"
            {
                printf 'recorded_at=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
                printf 'content_hash=%s\n' "$verdict_hash"
            } > "${marker}.tmp" \
                && mv "${marker}.tmp" "$marker"
            recorded=$((recorded + 1))
        fi
    done

    if [[ $recorded -gt 0 ]]; then
        echo "interspect: swept $recorded verdict(s), $skipped already recorded" >&2
    fi
}

# ─── Agent Scoring + Calibration ─────────────────────────────────────────────

_INTERSPECT_CALIBRATION_MIN_SESSIONS=3
_INTERSPECT_CALIBRATION_MIN_NON_BOOTSTRAP=20
_INTERSPECT_CALIBRATION_HIT_THRESHOLD_HIGH=0.6
_INTERSPECT_CALIBRATION_HIT_THRESHOLD_LOW=0.3
_INTERSPECT_CALIBRATION_CONFIDENCE_THRESHOLD=0.7

# Source weights for calibration v2 (bootstrap sessions are less reliable)
_INTERSPECT_SOURCE_WEIGHT_BOOTSTRAP=0.5
_INTERSPECT_SOURCE_WEIGHT_SELF_BUILDING=0.7
_INTERSPECT_SOURCE_WEIGHT_NORMAL=1.0

# Safety floor agents — never recommend below sonnet.
# Must match agent-roles.yaml entries. Checked at calibration output time.
_INTERSPECT_SAFETY_FLOOR_AGENTS="fd-architecture fd-correctness fd-safety fd-quality"

# Compute agent scores from evidence with source weighting (v2).
# Joins evidence with sessions table to get session source for weight multipliers.
# Output: JSON array of scored agents on stdout.
_interspect_compute_agent_scores() {
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    [[ -f "$db" ]] || { echo "[]"; return 0; }

    python3 - "$db" \
        "$_INTERSPECT_CALIBRATION_MIN_SESSIONS" \
        "$_INTERSPECT_CALIBRATION_MIN_NON_BOOTSTRAP" \
        "$_INTERSPECT_CALIBRATION_HIT_THRESHOLD_HIGH" \
        "$_INTERSPECT_CALIBRATION_HIT_THRESHOLD_LOW" \
        "$_INTERSPECT_SOURCE_WEIGHT_BOOTSTRAP" \
        "$_INTERSPECT_SOURCE_WEIGHT_SELF_BUILDING" \
        "$_INTERSPECT_SOURCE_WEIGHT_NORMAL" \
        "$_INTERSPECT_SAFETY_FLOOR_AGENTS" "$(_interspect_eligible_sql e)" <<'PY' 2>/dev/null || echo "[]"
import json
import sqlite3
import sys
from collections import defaultdict

(db_path, min_sessions_raw, min_non_bootstrap_raw, hit_high_raw, hit_low_raw,
 w_bootstrap_raw, w_self_building_raw, w_normal_raw, safety_agents_raw) = sys.argv[1:10]

min_sessions = int(float(min_sessions_raw))
min_non_bootstrap = int(float(min_non_bootstrap_raw))
hit_high = float(hit_high_raw)
hit_low = float(hit_low_raw)
source_weights = {
    "bootstrap": float(w_bootstrap_raw),
    "self-building": float(w_self_building_raw),
    "normal": float(w_normal_raw),
}
safety_agents = set(safety_agents_raw.split())


def as_int(value, default=0):
    try:
        if value is None or value == "":
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


def rounded(value):
    return round(float(value), 2)


def source_weight(source):
    return source_weights.get(source or "normal", source_weights["normal"])


def reason_for(recommended, propagation_eligible, is_safety, weighted_hit_rate, non_bootstrap_count):
    if recommended is None:
        return "weighted_hit_rate in dead zone (0.3-0.6), no change"
    if not propagation_eligible:
        return f"insufficient non-bootstrap sessions ({non_bootstrap_count}/{min_non_bootstrap})"
    if is_safety and weighted_hit_rate < hit_low:
        return "low hit rate but safety floor prevents demotion"
    if weighted_hit_rate >= hit_high:
        return "high weighted hit rate, appropriate tier"
    if weighted_hit_rate < hit_low:
        return "low weighted hit rate, recommend demotion"
    return "moderate weighted hit rate"


def score_subset(agent, rows, non_bootstrap_count):
    verdicts = [row for row in rows if row["event"] == "verdict_outcome"]
    sessions = {row["session_id"] for row in rows if row.get("session_id")}
    verdict_count = len(verdicts)
    total_findings = sum(as_int(row.get("findings_count")) for row in verdicts)
    attention_count = sum(1 for row in verdicts if row.get("verdict_status") == "NEEDS_ATTENTION")

    if len(sessions) < min_sessions or verdict_count == 0 or total_findings == 0:
        return None

    total_weight = sum(source_weight(row.get("session_source")) for row in verdicts)
    weighted_attention = sum(
        source_weight(row.get("session_source")) * (1 if row.get("verdict_status") == "NEEDS_ATTENTION" else 0)
        for row in verdicts
    )
    hit_rate = attention_count / verdict_count
    weighted_hit_rate = weighted_attention / total_weight if total_weight > 0 else hit_rate
    confidence = 0.85 if len(sessions) >= 5 else 0.7 if len(sessions) >= 3 else 0.5
    is_safety = agent in safety_agents
    if weighted_hit_rate >= hit_high:
        recommended = "sonnet"
    elif weighted_hit_rate < hit_low:
        recommended = "sonnet" if is_safety else "haiku"
    else:
        recommended = None
    propagation_eligible = non_bootstrap_count >= min_non_bootstrap
    return {
        "agent": agent,
        "evidence_sessions": len(sessions),
        "hit_rate": rounded(hit_rate),
        "weighted_hit_rate": rounded(weighted_hit_rate),
        "confidence": confidence,
        "recommended_model": recommended or "sonnet",
        "current_model": "sonnet",
        "propagation_eligible": propagation_eligible,
        "reason": reason_for(recommended, propagation_eligible, is_safety, weighted_hit_rate, non_bootstrap_count),
        "skip": False,
    }


conn = sqlite3.connect(db_path)
conn.row_factory = sqlite3.Row
non_bootstrap_count = conn.execute(
    "SELECT COUNT(DISTINCT lower(session_id)) FROM sessions WHERE COALESCE(source, 'normal') != 'bootstrap'"
).fetchone()[0]
rows = conn.execute(
    f"""
    SELECT
        COALESCE(e.gate_source, lower(CASE
            WHEN e.source LIKE 'interflux:review:%' THEN SUBSTR(e.source, INSTR(e.source, ':') + INSTR(SUBSTR(e.source, INSTR(e.source, ':') + 1), ':') + 1)
            WHEN e.source LIKE 'interflux:%' THEN SUBSTR(e.source, 11)
            ELSE e.source
        END)) AS agent,
        e.event,
        e.context AS context,
        COALESCE(e.gate_session, lower(e.session_id)) AS session_id,
        COALESCE(s.source, 'bootstrap') AS session_source
    FROM evidence e
    LEFT JOIN (
        SELECT lower(session_id) AS session_id,
               CASE MIN(CASE COALESCE(source, 'normal') WHEN 'bootstrap' THEN 0
                        WHEN 'self-building' THEN 1 ELSE 2 END)
                    WHEN 0 THEN 'bootstrap' WHEN 1 THEN 'self-building' ELSE 'normal' END AS source
        FROM sessions GROUP BY lower(session_id)
    ) s ON COALESCE(e.gate_session, lower(e.session_id)) = s.session_id
    WHERE e.event IN ('agent_dispatch', 'verdict_outcome', 'override', 'disagreement_override')
      AND e.source_kind = 'agent' AND {sys.argv[10]}
    ORDER BY agent, e.ts
    """
).fetchall()

groups = defaultdict(list)
for row in rows:
    item = dict(row)
    try:
        context = json.loads(item.get("context") or "{}")
    except json.JSONDecodeError:
        context = {}
    item["verdict_status"] = context.get("status")
    item["findings_count"] = context.get("findings_count")
    item["model_used"] = context.get("model_used")
    item["phase"] = context.get("phase")
    item.pop("context", None)
    agent = item.get("agent") or "unknown"
    groups[agent].append(item)

out = []
for agent in sorted(groups):
    agent_rows = groups[agent]
    scored = score_subset(agent, agent_rows, non_bootstrap_count)
    phase_groups = defaultdict(list)
    for row in agent_rows:
        phase = (row.get("phase") or "").strip()
        if phase:
            phase_groups[phase].append(row)
    phases = {}
    for phase in sorted(phase_groups):
        phase_score = score_subset(agent, phase_groups[phase], non_bootstrap_count)
        if phase_score:
            phase_score.pop("agent", None)
            phase_score.pop("skip", None)
            phases[phase] = phase_score
    if scored:
        if phases:
            scored["phases"] = phases
        scored.pop("skip", None)
        out.append(scored)
    elif phases:
        first = next(iter(phases.values())).copy()
        first["agent"] = agent
        first["phases"] = phases
        out.append(first)

print(json.dumps(out, separators=(",", ":")))
PY
}

# Merge the agent-owned routing calibration fields through the shared serializer.
# Reads agent scores, writes .clavain/interspect/routing-calibration.json.
_interspect_write_routing_calibration() {
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    [[ -f "$db" ]] || return 1
    command -v python3 >/dev/null 2>&1 || return 1

    local scores
    scores=$(_interspect_compute_agent_scores)
    [[ "$scores" == "[]" || -z "$scores" ]] && return 2

    local calibration_path
    calibration_path=$(_interspect_project_path "routing-calibration.json" "$(dirname "$db")") || return 1

    # Build the agent-owned calibration update (v2 with source weighting).
    local calibration_json
    calibration_json=$(echo "$scores" | jq -c --arg ts "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
        --argjson min "$_INTERSPECT_CALIBRATION_MIN_SESSIONS" \
        --argjson min_non_bootstrap "$_INTERSPECT_CALIBRATION_MIN_NON_BOOTSTRAP" \
        --argjson w_bootstrap "$_INTERSPECT_SOURCE_WEIGHT_BOOTSTRAP" \
        --argjson w_self_building "$_INTERSPECT_SOURCE_WEIGHT_SELF_BUILDING" \
        --argjson w_normal "$_INTERSPECT_SOURCE_WEIGHT_NORMAL" '
        {
            calibrated_at: $ts,
            min_sessions: $min,
            min_non_bootstrap_sessions: $min_non_bootstrap,
            source_weights: {
                bootstrap: $w_bootstrap,
                "self-building": $w_self_building,
                normal: $w_normal
            },
            agents: (reduce .[] as $a ({}; . + {($a.agent): {
                recommended_model: $a.recommended_model,
                current_model: $a.current_model,
                hit_rate: $a.hit_rate,
                weighted_hit_rate: $a.weighted_hit_rate,
                evidence_sessions: $a.evidence_sessions,
                confidence: $a.confidence,
                propagation_eligible: $a.propagation_eligible,
                reason: $a.reason,
                phases: ($a.phases // {})
            }}))
        }
    ' 2>/dev/null) || return 1

    local writer_helper
    writer_helper="$(dirname "${BASH_SOURCE[0]}")/../scripts/routing_calibration_writer.py"
    [[ -f "$writer_helper" ]] || return 1
    printf '%s\n' "$calibration_json" | python3 "$writer_helper" \
        --calibration "$calibration_path" --writer agent
}

# Auto-calibrate confidence thresholds from canary outcomes.
# Delegates to clavain-cli interspect-calibrate-thresholds if available.
# Fail-open: errors must not block session teardown.
_interspect_auto_calibrate() {
    # These calibrators assume a project-local DB (including the Go helper).
    # Keep collection active, but do not feed isolated evidence into policy.
    [[ "${INTERSPECT_PRIVATE_DB+x}" == x ]] && return 0
    command -v clavain-cli >/dev/null 2>&1 || return 0
    # clavain-cli reads and writes $CLAVAIN_DIR/interspect, by default under $HOME.
    local root
    root=$(_interspect_project_root) || return 0
    _interspect_project_db ".clavain/interspect/interspect.db" "$root" >/dev/null || return 0
    _interspect_project_path "$_INTERSPECT_CONFIDENCE_JSON" "$root" >/dev/null || return 0
    CLAVAIN_DIR="$root/.clavain" clavain-cli interspect-calibrate-thresholds --window-days=30 2>/dev/null || true

    # Review phase calibration
    # Writes review-phase-calibration.yaml when >=20 review_phase_outcome events per phase exist.
    if _interspect_review_calibration_ready 20 >/dev/null 2>&1; then
        _interspect_calibrate_reviews 2>/dev/null || true
    fi

    # Decomposition quality calibration (rsj.1.9)
    # Runs calibrate-decomposition.py when >=30 decomposition_outcome events exist.
    local _decomp_count
    _decomp_count=$(_interspect_decomposition_calibration_ready 30 2>/dev/null) || return 0
    if [[ "$_decomp_count" -ge 30 ]] 2>/dev/null; then
        local _db _project_root _clavain_script _clavain_config
        _db=$(_interspect_db_path 2>/dev/null) || return 0
        _project_root=$(_interspect_project_root 2>/dev/null) || return 0
        _clavain_script="${_project_root}/os/Clavain/scripts/calibrate-decomposition.py"
        _clavain_config=$(_interspect_project_path "os/Clavain/config/decomposition-calibration.yaml" "$_project_root") || return 0
        if [[ -f "$_clavain_script" && -f "$_clavain_config" ]]; then
            python3 "$_clavain_script" --db "$_db" --config "$_clavain_config" 2>/dev/null || true
        fi
    fi
}

# ─── Delegation Calibration (Track B4) ───────────────────────────────────────
#
# Computes per-category pass rates from delegation_outcome evidence events.
# Output: .clavain/interspect/delegation-calibration.json
# Consumed by: session-start.sh (injects stats into delegation policy context)

_INTERSPECT_DELEGATION_MIN_DELEGATIONS=3

# Compute delegation stats from evidence. Read-only DB access.
# Output: JSON object with per-category stats on stdout.
_interspect_compute_delegation_stats() {
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    [[ -f "$db" ]] || { echo "{}"; return 0; }

    local raw
    raw=$(sqlite3 -json "$db" "
        SELECT
            json_extract(context, '$.category') as category,
            json_extract(context, '$.tier') as tier,
            json_extract(context, '$.verdict') as verdict,
            json_extract(context, '$.retry_needed') as retry_needed,
            json_extract(context, '$.duration_s') as duration_s
        FROM evidence
        WHERE event = 'delegation_outcome'
          AND source = 'codex-delegate'
          AND $(_interspect_eligible_sql)
        ORDER BY ts
    " 2>/dev/null) || raw="[]"

    [[ "$raw" == "[]" || -z "$raw" ]] && { echo "{}"; return 0; }

    echo "$raw" | jq -c --argjson min "$_INTERSPECT_DELEGATION_MIN_DELEGATIONS" '
        . as $all |
        length as $total |
        if $total < $min then
            {total_delegations: $total, sufficient_data: false}
        else
            ([.[] | select(.verdict == "pass" or .verdict == "CLEAN")] | length) as $pass_count |
            ([.[] | select(.retry_needed == true or .retry_needed == "true" or .retry_needed == 1)] | length) as $retry_count |

            # Per-category stats (use $all to avoid losing array after bindings)
            ($all | group_by(.category) | map(
                .[0].category as $cat |
                length as $cat_total |
                ([.[] | select(.verdict == "pass" or .verdict == "CLEAN")] | length) as $cat_pass |
                ([.[] | .duration_s // 0 | tonumber] | (add / length)) as $avg_dur |
                {
                    key: $cat,
                    value: {
                        count: $cat_total,
                        pass_rate: (if $cat_total > 0 then ($cat_pass / $cat_total * 100 | round / 100) else 0 end),
                        avg_duration_s: ($avg_dur | round)
                    }
                }
            ) | from_entries) as $categories |

            # Find categories with high retry rates
            ([$categories | to_entries[] | select(.value.pass_rate < 0.70)] | map(.key)) as $high_retry |

            {
                sufficient_data: true,
                total_delegations: $total,
                overall_pass_rate: (if $total > 0 then ($pass_count / $total * 100 | round / 100) else 0 end),
                retry_rate: (if $total > 0 then ($retry_count / $total * 100 | round / 100) else 0 end),
                categories: $categories,
                high_retry_categories: $high_retry
            }
        end
    ' 2>/dev/null || echo "{}"
}

# --- Plan→execution pass rate (fc5.4, capability-routing doctrine Rule 7) ---
# Aggregates plan_execution_outcome evidence per (author, executor, validator)
# tier triple. Weights rows by session_source (f-043: pilot/self-building-era
# evidence discounted 0.5/0.7 vs normal 1.0). Explicit min_n distinct from the
# B3 >=3-sessions precedent (f-008/f-028).
_interspect_compute_plan_execution_stats() {
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    [[ -f "$db" ]] || { echo '{"sufficient_data":false,"total":0}'; return 0; }
    local min_n="${INTERSPECT_PLAN_EXEC_MIN_N:-5}"

    # Retention (f-030, cheap version): prune plan_execution_outcome evidence
    # older than 180 days before aggregating. Redirect stdout: _interspect_sqlite_write
    # may echo the busy_timeout PRAGMA value, which would otherwise pollute the
    # JSON this function returns via $(...) capture (see skill-canary precedent above).
    _interspect_sqlite_write "$db" "DELETE FROM evidence WHERE event='plan_execution_outcome' AND ts < datetime('now','-180 days');" >/dev/null 2>&1 || true

    sqlite3 -json "$db" "
        SELECT
            json_extract(context, '\$.author_model')    AS author,
            json_extract(context, '\$.executor_model')  AS executor,
            json_extract(context, '\$.validator_model') AS validator,
            json_extract(context, '\$.pass')            AS pass,
            json_extract(context, '\$.escalation_count') AS escalations,
            json_extract(context, '\$.session_source')  AS session_source
        FROM evidence
        WHERE event='plan_execution_outcome'
          AND $(_interspect_eligible_sql);
    " 2>/dev/null | python3 -c "
import json, sys

min_n = int('$min_n')
# f-043: reuse the existing source_weight classifier (bootstrap=0.5, self-building=0.7, normal=1.0)
# so pilot-era rows don't pool at full weight. Values come from the same
# _INTERSPECT_SOURCE_WEIGHT_* constants _interspect_compute_agent_scores uses.
source_weights = {
    'bootstrap': $_INTERSPECT_SOURCE_WEIGHT_BOOTSTRAP,
    'self-building': $_INTERSPECT_SOURCE_WEIGHT_SELF_BUILDING,
    'normal': $_INTERSPECT_SOURCE_WEIGHT_NORMAL,
}

raw = sys.stdin.read().strip()
rows = json.loads(raw) if raw else []


def weight_for(source):
    return source_weights.get(source or 'normal', source_weights['normal'])


def as_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ('1', 'true', 't', 'yes')
    return False


def as_int(value, default=0):
    try:
        if value is None or value == '':
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


total = len(rows)
sum_weight = 0.0
sum_weighted_pass = 0.0
cells = {}

for row in rows:
    author = row.get('author') or 'unknown'
    executor = row.get('executor') or 'unknown'
    validator = row.get('validator') or 'unknown'
    passed = as_bool(row.get('pass'))
    escalations = as_int(row.get('escalations'))
    source = row.get('session_source') or 'normal'
    w = weight_for(source)

    key = f'{author}|{executor}|{validator}'
    cell = cells.setdefault(key, {'n': 0, '_weight': 0.0, '_weighted_pass': 0.0, 'escalated': 0})
    cell['n'] += 1
    cell['_weight'] += w
    cell['_weighted_pass'] += w * (1.0 if passed else 0.0)
    if escalations > 0:
        cell['escalated'] += 1

    sum_weight += w
    sum_weighted_pass += w * (1.0 if passed else 0.0)

for cell in cells.values():
    cell['weighted_pass_rate'] = round(cell['_weighted_pass'] / cell['_weight'], 3) if cell['_weight'] > 0 else 0.0
    del cell['_weight']
    del cell['_weighted_pass']

overall_pass_rate = round(sum_weighted_pass / sum_weight, 3) if sum_weight > 0 else 0.0

out = {
    'sufficient_data': total >= min_n,
    'total': total,
    'min_n': min_n,
    'overall_pass_rate': overall_pass_rate,
    'cells': cells,
}
print(json.dumps(out, separators=(',', ':')))
" 2>/dev/null || echo '{"sufficient_data":false,"total":0}'
}

_interspect_write_plan_execution_calibration() {
    local stats out root
    stats=$(_interspect_compute_plan_execution_stats) || return 0
    root=$(_interspect_project_root) || return 0
    out=$(_interspect_project_path ".clavain/interspect/plan-execution-calibration.json" "$root") || return 0
    rm -f -- "${out}.tmp"
    printf '%s' "$stats" | jq --arg ts "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
        '{schema_version: 1, generated_at: $ts} + .' > "${out}.tmp" 2>/dev/null && mv "${out}.tmp" "$out"
}

# Write delegation calibration file atomically.
# Reads delegation stats, writes .clavain/interspect/delegation-calibration.json.
_interspect_write_delegation_calibration() {
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    [[ -f "$db" ]] || return 1

    local stats
    stats=$(_interspect_compute_delegation_stats)
    local sufficient
    sufficient=$(echo "$stats" | jq -r '.sufficient_data // false' 2>/dev/null)
    [[ "$sufficient" != "true" ]] && return 0

    local calibration_path
    calibration_path=$(_interspect_project_path "delegation-calibration.json" "$(dirname "$db")") || return 1

    # Build calibration JSON
    local calibration_json
    calibration_json=$(echo "$stats" | jq -c --arg ts "$(date -u +%Y-%m-%dT%H:%M:%SZ)" '{
        schema_version: 1,
        generated_at: $ts,
        overall_pass_rate: .overall_pass_rate,
        total_delegations: .total_delegations,
        retry_rate: .retry_rate,
        categories: .categories,
        high_retry_categories: .high_retry_categories
    }' 2>/dev/null) || return 1

    # Atomic write: tmp + validate + mv
    local tmpfile="${calibration_path}.tmp.$$"
    rm -f -- "$tmpfile"  # a link left here would redirect the write
    printf '%s\n' "$calibration_json" > "$tmpfile"
    if ! jq -e '.' "$tmpfile" >/dev/null 2>&1; then
        rm -f "$tmpfile"
        return 1
    fi
    mv "$tmpfile" "$calibration_path"
}

# ─── Overlay System (Type 1 Modifications) ──────────────────────────────────
#
# Overlays augment agent prompts with learned context. Unlike routing overrides
# (Type 2) which exclude agents entirely, overlays sharpen an agent's focus.
#
# File format: .clavain/interspect/overlays/<agent>/<overlay-id>.md
#   ---
#   active: true
#   created: <ISO 8601>
#   created_by: <source>
#   evidence_ids: [1, 2, 3]
#   ---
#   <overlay body — injected into agent prompt>

# ─── Shared YAML Frontmatter Parsers ────────────────────────────────────────
# Single source of truth for frontmatter parsing. All overlay code MUST use
# these helpers — never parse frontmatter inline (review finding F4).

# Check if an overlay file has active: true in its YAML frontmatter.
# Uses awk delimiter state machine — safe against body content containing
# "active: true" or "---" horizontal rules.
# Args: $1=overlay_file_path
# Returns: 0 if active, 1 if not
_interspect_overlay_is_active() {
    local filepath="$1"
    [[ -f "$filepath" ]] || return 1
    awk '/^---$/ { if (++delim == 2) exit } delim == 1 && /^active: true$/ { found=1 } END { exit !found }' "$filepath"
}

# Extract the body content from an overlay file (everything after second ---).
# Args: $1=overlay_file_path
# Returns: body on stdout, empty if no body or malformed frontmatter
_interspect_overlay_body() {
    local filepath="$1"
    [[ -f "$filepath" ]] || return 0
    awk '/^---$/ { if (++delim == 2) { body=1; next } } body { print }' "$filepath"
}

# ─── Overlay Read/Count ─────────────────────────────────────────────────────

# Read all active overlays for an agent. Returns concatenated body content.
# Args: $1=agent_name
# Output: overlay content on stdout, empty if none active
_interspect_read_overlays() {
    local agent="$1"
    if ! _interspect_validate_agent_name "$agent" 2>/dev/null; then
        return 1
    fi

    local root
    root=$(_interspect_project_root) || return 0
    local overlay_files
    overlay_files=$(_interspect_project_files ".clavain/interspect/overlays/${agent}" .md "$root") || return 1

    local content=""
    local overlay_file
    # Sort alphabetically for deterministic ordering
    while IFS= read -r overlay_file; do
        [[ -f "$overlay_file" ]] || continue
        if _interspect_overlay_is_active "$overlay_file"; then
            local body
            body=$(_interspect_overlay_body "$overlay_file")
            if [[ -n "$body" ]]; then
                [[ -n "$content" ]] && content+=$'\n\n'
                content+="$body"
            fi
        fi
    done <<< "$overlay_files"

    printf '%s' "$content"
}

# Estimate token count for overlay content.
# Canonical implementation: wc -w * 1.3 (must match everywhere — review finding F12).
# Args: $1=content_string
# Output: integer token estimate on stdout
_interspect_count_overlay_tokens() {
    local content="$1"
    [[ -z "$content" ]] && { echo "0"; return 0; }
    local word_count
    word_count=$(printf '%s' "$content" | wc -w | tr -d ' ')
    # Validate integer (defense against unexpected wc output)
    if ! [[ "$word_count" =~ ^[0-9]+$ ]]; then
        echo "0"
        return 0
    fi
    # Multiply by 1.3, truncate to integer (use -v to avoid injection)
    awk -v wc="$word_count" 'BEGIN { printf "%d", wc * 1.3 }'
}

# ─── Overlay Write ──────────────────────────────────────────────────────────

# Validate overlay ID format. Must be lowercase alphanumeric + hyphens only.
# Args: $1=overlay_id
# Returns: 0 if valid, 1 if not
_interspect_validate_overlay_id() {
    local overlay_id="$1"
    if [[ ! "$overlay_id" =~ ^[a-z0-9][a-z0-9-]*$ ]]; then
        echo "ERROR: Invalid overlay ID '${overlay_id}'. Must match [a-z0-9][a-z0-9-]*." >&2
        return 1
    fi
    return 0
}

# Write a new overlay file atomically inside flock.
# All budget checks, file writes, git commits, and DB inserts happen inside
# a single flock acquisition (review finding F1: TOCTOU safety).
# Args: $1=agent_name $2=overlay_id $3=content $4=evidence_ids_json $5=created_by
# Returns: 0 on success, 1 on failure
_interspect_write_overlay() {
    local agent="$1"
    local overlay_id="$2"
    local content="$3"
    local evidence_ids="${4:-[]}"
    local created_by="${5:-interspect}"

    # --- Pre-flock validation (fast-fail) ---

    if ! _interspect_validate_agent_name "$agent"; then
        return 1
    fi
    if ! _interspect_validate_overlay_id "$overlay_id"; then
        return 1
    fi
    if ! printf '%s\n' "$evidence_ids" | jq -e 'type == "array"' >/dev/null 2>&1; then
        echo "ERROR: evidence_ids must be a JSON array (got: ${evidence_ids})" >&2
        return 1
    fi

    # Sanitize content (F3: prevent prompt injection in overlay body)
    # Use 2000-char limit (matches 500-token budget at ~4 chars/token)
    # _interspect_sanitize already calls _interspect_redact_secrets internally
    if ! content=$(_interspect_sanitize "$content" 2000); then
        echo "ERROR: Overlay content rejected — contains instruction-like patterns (prompt injection)" >&2
        return 1
    fi
    if [[ -z "$content" ]]; then
        echo "ERROR: Overlay content is empty after sanitization" >&2
        return 1
    fi

    local root
    root=$(_interspect_project_root) || return 1

    # Assemble path from validated components (F9)
    local rel_path=".clavain/interspect/overlays/${agent}/${overlay_id}.md"
    local fullpath
    fullpath=$(_interspect_project_path "$rel_path" "$root") || return 1

    # Containment assertion (F9): resolved path must stay within overlays dir
    local overlays_root="${root}/.clavain/interspect/overlays/"
    case "$fullpath" in
        "${overlays_root}"*) ;; # OK
        *)
            echo "ERROR: Path escapes overlay directory: ${fullpath}" >&2
            return 1
            ;;
    esac

    if ! _interspect_validate_target "$rel_path"; then
        echo "ERROR: ${rel_path} is not an allowed modification target" >&2
        return 1
    fi

    # Write commit message to temp file (avoids shell injection)
    local commit_msg_file
    commit_msg_file=$(mktemp)
    printf '[interspect] Add overlay %s for %s\n\nOverlay-ID: %s\nEvidence: %s\nCreated-by: %s\n' \
        "$overlay_id" "$agent" "$overlay_id" "$evidence_ids" "$created_by" > "$commit_msg_file"

    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"

    # --- Everything inside flock (F1: budget + write + DB atomically) ---
    local flock_output
    flock_output=$(_interspect_flock_git _interspect_write_overlay_locked \
        "$root" "$rel_path" "$fullpath" "$agent" "$overlay_id" \
        "$content" "$evidence_ids" "$created_by" "$commit_msg_file" "$db")

    local exit_code=$?
    rm -f "$commit_msg_file"

    if (( exit_code != 0 )); then
        echo "ERROR: Could not write overlay. Check git status and retry." >&2
        echo "$flock_output" >&2
        return 1
    fi

    local commit_sha
    commit_sha=$(echo "$flock_output" | tail -1)
    echo "SUCCESS: Overlay ${overlay_id} written for ${agent}. Commit: ${commit_sha}"
    echo "Canary monitoring active. Run /interspect:interspect-status to check impact."
    echo "To undo: /interspect:interspect-revert ${agent}"
    return 0
}

# Inner function called under flock. Do NOT call directly.
_interspect_write_overlay_locked() {
    set -e
    local root="$1" rel_path="$2" fullpath="$3" agent="$4"
    local overlay_id="$5" content="$6" evidence_ids="$7"
    local created_by="$8" commit_msg_file="$9" db="${10}"

    # Dedup check (F6): reject if file already exists
    if [[ -f "$fullpath" ]]; then
        echo "ERROR: Overlay ${overlay_id} already exists for ${agent}. Use a different ID." >&2
        return 1
    fi

    # Token budget check (F1: inside flock, TOCTOU-safe)
    local existing_content
    existing_content=$(_interspect_read_overlays "$agent")
    local combined="${existing_content}"
    [[ -n "$combined" ]] && combined+=$'\n\n'
    combined+="$content"

    local total_tokens
    total_tokens=$(_interspect_count_overlay_tokens "$combined")
    if (( total_tokens > 500 )); then
        local existing_tokens
        existing_tokens=$(_interspect_count_overlay_tokens "$existing_content")
        echo "ERROR: Token budget exceeded. Existing: ${existing_tokens}, new: $(_interspect_count_overlay_tokens "$content"), total: ${total_tokens} > 500." >&2
        return 1
    fi

    local created
    created=$(date -u +%Y-%m-%dT%H:%M:%SZ)

    # Create agent overlay directory if needed
    mkdir -p "$(dirname "$fullpath")" 2>/dev/null || true

    # Atomic write: temp file → mv (quoted printf, not heredoc — no shell expansion)
    local tmpfile="${fullpath}.tmp.$$"
    trap 'rm -f "$tmpfile"' RETURN
    {
        printf '%s\n' '---'
        printf 'active: true\n'
        printf 'created: %s\n' "$created"
        printf 'created_by: %s\n' "$created_by"
        printf 'evidence_ids: %s\n' "$evidence_ids"
        printf '%s\n' '---'
        printf '%s\n' "$content"
    } > "$tmpfile"

    mv "$tmpfile" "$fullpath"

    # Git add + commit (use _interspect_git -C to avoid cwd side-effect)
    _interspect_git -C "$root" add "$rel_path"
    if ! _interspect_git -C "$root" commit --no-verify -F "$commit_msg_file"; then
        # Rollback: remove file + unstage (F11)
        rm -f "$fullpath"
        _interspect_git -C "$root" reset HEAD -- "$rel_path" 2>/dev/null || true
        echo "ERROR: Git commit failed. Overlay not applied." >&2
        return 1
    fi

    local commit_sha
    commit_sha=$(_interspect_git -C "$root" rev-parse HEAD)

    # DB inserts INSIDE flock (atomicity with git commit)
    local escaped_agent escaped_overlay_id
    escaped_agent=$(_interspect_sql_escape "$agent")
    escaped_overlay_id=$(_interspect_sql_escape "$overlay_id")
    local group_id="${escaped_agent}/${escaped_overlay_id}"

    local ts
    ts=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    local escaped_created_by
    escaped_created_by=$(_interspect_sql_escape "$created_by")

    # Modification record (F5: compound group_id)
    _interspect_sqlite_write "$db" "INSERT INTO modifications (group_id, ts, tier, mod_type, target_file, commit_sha, confidence, evidence_summary, status)
        VALUES ('${group_id}', '${ts}', 'persistent', 'prompt_tuning', '$(_interspect_sql_escape "$rel_path")', '${commit_sha}', 1.0, '${escaped_created_by}', 'applied');"

    # Canary record (F5: compound group_id)
    # Disable set -e for canary setup — git commit already succeeded, so overlay
    # is active. Canary failure should warn, not abort (C-02 fix).
    set +e

    # Overlap check — advisory only for overlays (git commit already done)
    # Pass raw $agent (not compound $group_id) to match canary group_id format
    local overlap_result
    overlap_result=$(_interspect_check_canary_overlap "$agent" "") || true
    case "${overlap_result%%|*}" in
        BLOCK)
            echo "WARN: ${overlap_result#*|} (overlay already committed, canary will have reduced confidence)" >&2
            ;;
        WARN)
            echo "WARN: ${overlap_result#*|}" >&2
            ;;
        OK) ;;
        *)
            echo "WARN: Overlap check returned unexpected result: ${overlap_result}" >&2
            ;;
    esac

    # Canary record — baseline + INSERT (agent-scoped baseline, compound group_id)
    _interspect_load_confidence 2>/dev/null
    _interspect_create_canary_record "$db" "$(_interspect_sql_escape "$rel_path")" "$group_id" "$commit_sha" "$ts" "$agent" "$group_id"

    echo "$commit_sha"
}

# ─── Overlay Disable ────────────────────────────────────────────────────────

# Disable an overlay by setting active: false in frontmatter.
# Uses awk state machine to only modify within frontmatter (F2: safe against
# body content containing "active: true").
# Args: $1=agent_name $2=overlay_id
# Returns: 0 on success, 1 on failure
_interspect_disable_overlay() {
    local agent="$1"
    local overlay_id="$2"

    if ! _interspect_validate_agent_name "$agent"; then
        return 1
    fi
    if ! _interspect_validate_overlay_id "$overlay_id"; then
        return 1
    fi

    local root
    root=$(_interspect_project_root) || return 1
    local rel_path=".clavain/interspect/overlays/${agent}/${overlay_id}.md"
    local fullpath
    fullpath=$(_interspect_project_path "$rel_path" "$root") || return 1

    if [[ ! -f "$fullpath" ]]; then
        echo "ERROR: Overlay ${overlay_id} not found for ${agent}" >&2
        return 1
    fi

    if ! _interspect_overlay_is_active "$fullpath"; then
        echo "INFO: Overlay ${overlay_id} is already inactive" >&2
        return 0
    fi

    local commit_msg_file
    commit_msg_file=$(mktemp)
    printf '[interspect] Disable overlay %s for %s\n\nReason: User requested disable via /interspect:interspect-revert\n' \
        "$overlay_id" "$agent" > "$commit_msg_file"

    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"

    local flock_output
    flock_output=$(_interspect_flock_git _interspect_disable_overlay_locked \
        "$root" "$rel_path" "$fullpath" "$agent" "$overlay_id" "$commit_msg_file" "$db")

    local exit_code=$?
    rm -f "$commit_msg_file"

    if (( exit_code != 0 )); then
        echo "ERROR: Could not disable overlay." >&2
        echo "$flock_output" >&2
        return 1
    fi

    echo "SUCCESS: Overlay ${overlay_id} disabled for ${agent}."
    return 0
}

# Inner function called under flock. Do NOT call directly.
_interspect_disable_overlay_locked() {
    set -e
    local root="$1" rel_path="$2" fullpath="$3" agent="$4"
    local overlay_id="$5" commit_msg_file="$6" db="$7"

    # Re-check active status inside flock (prevents TOCTOU re-enable — C-03)
    if ! _interspect_overlay_is_active "$fullpath"; then
        echo "INFO: Overlay ${overlay_id} already inactive (concurrent disable)" >&2
        return 0
    fi

    # Toggle active: true → active: false using awk state machine (F2)
    # Only modifies within frontmatter (between first and second ---)
    local tmpfile="${fullpath}.tmp.$$"
    trap 'rm -f "$tmpfile"' RETURN
    rm -f "$tmpfile"
    awk '
        /^---$/ { delim++ }
        delim == 1 && /^active: true$/ { $0 = "active: false" }
        { print }
    ' "$fullpath" > "$tmpfile"

    mv "$tmpfile" "$fullpath"

    _interspect_git -C "$root" add "$rel_path"
    if ! _interspect_git -C "$root" commit --no-verify -F "$commit_msg_file"; then
        # Rollback: restore file from git (F11)
        _interspect_git -C "$root" reset HEAD -- "$rel_path" 2>/dev/null || true
        _interspect_git -C "$root" restore "$rel_path" 2>/dev/null || _interspect_git -C "$root" checkout -- "$rel_path" 2>/dev/null || true
        echo "ERROR: Git commit failed. Overlay not disabled." >&2
        return 1
    fi

    # Update DB records (F5: compound group_id)
    local escaped_agent escaped_overlay_id
    escaped_agent=$(_interspect_sql_escape "$agent")
    escaped_overlay_id=$(_interspect_sql_escape "$overlay_id")
    local group_id="${escaped_agent}/${escaped_overlay_id}"

    _interspect_sqlite_write "$db" "UPDATE modifications SET status = 'reverted' WHERE group_id = '${group_id}' AND status = 'applied';"
    _interspect_sqlite_write "$db" "UPDATE canary SET status = 'reverted' WHERE group_id = '${group_id}' AND status IN ('active', 'needs_review');"
}

# ─── Effectiveness metrics ──────────────────────────────────────────────────

# _interspect_effectiveness_report <window_days>
# Returns JSON with aggregate routing effectiveness metrics.
# Compares current window to prior window of same length.
_interspect_effectiveness_report() {
    local window_days="${1:-30}"
    local db
    db=$(_interspect_db_path) || { echo '{"error":"no_db","agents":[],"prior":[]}'; return 0; }

    # Per-agent stats for current window
    local agents_json
    agents_json=$(sqlite3 "$db" "
        SELECT json_group_array(json_object(
            'agent', source,
            'dispatches', dispatches,
            'corrections', corrections,
            'override_rate', ROUND(CAST(corrections AS REAL) / MAX(dispatches, 1) * 100, 1),
            'sessions', sessions
        ))
        FROM (
            SELECT
                source,
                SUM(CASE WHEN event = 'agent_dispatch' THEN 1 ELSE 0 END) AS dispatches,
                SUM(CASE WHEN event = 'override' THEN 1 ELSE 0 END) AS corrections,
                COUNT(DISTINCT session_id) AS sessions
            FROM evidence
            WHERE ts > datetime('now', '-${window_days} days')
              AND source LIKE 'fd-%' AND $(_interspect_eligible_sql)
            GROUP BY source
            HAVING dispatches > 0
            ORDER BY corrections DESC
        );
    " 2>/dev/null) || agents_json="[]"
    [[ -z "$agents_json" || "$agents_json" == "null" ]] && agents_json="[]"

    # Prior window for trend comparison
    local prior_json
    prior_json=$(sqlite3 "$db" "
        SELECT json_group_array(json_object(
            'agent', source,
            'override_rate', ROUND(CAST(corrections AS REAL) / MAX(dispatches, 1) * 100, 1)
        ))
        FROM (
            SELECT source,
                SUM(CASE WHEN event = 'override' THEN 1 ELSE 0 END) AS corrections,
                SUM(CASE WHEN event = 'agent_dispatch' THEN 1 ELSE 0 END) AS dispatches
            FROM evidence
            WHERE ts > datetime('now', '-$((window_days * 2)) days')
              AND ts <= datetime('now', '-${window_days} days')
              AND source LIKE 'fd-%' AND $(_interspect_eligible_sql)
            GROUP BY source
            HAVING dispatches > 0
        );
    " 2>/dev/null) || prior_json="[]"
    [[ -z "$prior_json" || "$prior_json" == "null" ]] && prior_json="[]"

    # Aggregate totals
    local agg
    agg=$(sqlite3 -separator '|' "$db" "
        SELECT
            COALESCE(SUM(CASE WHEN event = 'agent_dispatch' THEN 1 ELSE 0 END), 0),
            COALESCE(SUM(CASE WHEN event = 'override' THEN 1 ELSE 0 END), 0),
            COUNT(DISTINCT session_id)
        FROM evidence
        WHERE ts > datetime('now', '-${window_days} days')
          AND source LIKE 'fd-%' AND $(_interspect_eligible_sql);
    " 2>/dev/null) || agg="0|0|0"

    local total_dispatches total_corrections total_sessions
    total_dispatches=$(echo "$agg" | cut -d'|' -f1)
    total_corrections=$(echo "$agg" | cut -d'|' -f2)
    total_sessions=$(echo "$agg" | cut -d'|' -f3)
    : "${total_dispatches:=0}" "${total_corrections:=0}" "${total_sessions:=0}"

    local override_rate=0
    if [[ "$total_dispatches" -gt 0 ]]; then
        override_rate=$(echo "scale=1; $total_corrections * 100 / $total_dispatches" | bc 2>/dev/null || echo "0")
    fi

    # Active overrides count
    local overrides_json active_overrides
    overrides_json=$(_interspect_read_routing_overrides 2>/dev/null || echo '{"overrides":[]}')
    active_overrides=$(echo "$overrides_json" | jq '[.overrides[] | select(.action == "exclude")] | length' 2>/dev/null || echo "0")

    # Output structured JSON
    jq -n \
        --argjson agents "$agents_json" \
        --argjson prior "$prior_json" \
        --arg window "$window_days" \
        --arg override_rate "$override_rate" \
        --arg total_dispatches "$total_dispatches" \
        --arg total_corrections "$total_corrections" \
        --arg total_sessions "$total_sessions" \
        --arg active_overrides "$active_overrides" \
        '{
            window_days: ($window | tonumber),
            override_rate: ($override_rate | tonumber),
            total_dispatches: ($total_dispatches | tonumber),
            total_corrections: ($total_corrections | tonumber),
            total_sessions: ($total_sessions | tonumber),
            active_overrides: ($active_overrides | tonumber),
            agents: $agents,
            prior: $prior
        }'
}

# _interspect_effectiveness_summary
# Returns a one-line effectiveness summary for /interspect:interspect-status.
_interspect_effectiveness_summary() {
    local db
    db=$(_interspect_db_path) || { echo "Effectiveness: insufficient data"; return 0; }

    local current prior
    current=$(sqlite3 "$db" "
        SELECT ROUND(CAST(COALESCE(SUM(CASE WHEN event='override' THEN 1 ELSE 0 END), 0) AS REAL) /
            MAX(COALESCE(SUM(CASE WHEN event='agent_dispatch' THEN 1 ELSE 0 END), 0), 1) * 100, 1)
        FROM evidence WHERE ts > datetime('now','-30 days') AND source LIKE 'fd-%' AND $(_interspect_eligible_sql);
    " 2>/dev/null) || current=""
    prior=$(sqlite3 "$db" "
        SELECT ROUND(CAST(COALESCE(SUM(CASE WHEN event='override' THEN 1 ELSE 0 END), 0) AS REAL) /
            MAX(COALESCE(SUM(CASE WHEN event='agent_dispatch' THEN 1 ELSE 0 END), 0), 1) * 100, 1)
        FROM evidence WHERE ts > datetime('now','-60 days') AND ts <= datetime('now','-30 days') AND source LIKE 'fd-%' AND $(_interspect_eligible_sql);
    " 2>/dev/null) || prior=""

    if [[ -z "$current" || "$current" == "" ]]; then
        echo "Effectiveness: insufficient data"
        return 0
    fi

    if [[ -z "$prior" || "$prior" == "" || "$prior" == "0" || "$prior" == "0.0" ]]; then
        echo "Effectiveness: override rate ${current}%"
        return 0
    fi

    local change
    change=$(echo "scale=0; ($current - $prior) * 100 / $prior" | bc 2>/dev/null || echo "0")
    if [[ "$change" -lt 0 ]]; then
        echo "Effectiveness: override rate ${prior}% → ${current}% (${change}% — improving)"
    elif [[ "$change" -gt 5 ]]; then
        echo "Effectiveness: override rate ${prior}% → ${current}% (+${change}% — declining)"
    else
        echo "Effectiveness: override rate ${current}% (stable)"
    fi
}

# ─── Cross-project aggregation ──────────────────────────────────────────────

# _interspect_discover_project_dbs
# Finds all .clavain/interspect/interspect.db files under ~/projects/.
# Returns one path per line. Excludes current project to avoid double-counting.
_interspect_discover_project_dbs() {
    local home_projects="${HOME}/projects"
    [[ -d "$home_projects" ]] || return 0
    local current_db
    current_db=$(_interspect_db_path 2>/dev/null) || current_db=""

    find "$home_projects" -maxdepth 5 -path '*/.clavain/interspect/interspect.db' -type f -links 1 2>/dev/null | while IFS= read -r db_path; do
        # -ef: the current project may have been selected through an alias.
        [[ -n "$current_db" && "$db_path" -ef "$current_db" ]] && continue
        echo "$db_path"
    done
}

# _interspect_cross_project_report <window_days>
# Aggregates effectiveness data across all project interspect DBs.
# Returns JSON with per-agent stats including project_count.
_interspect_cross_project_report() {
    local window_days="${1:-30}"
    local all_agents=()

    # Collect from all other project DBs
    while IFS= read -r db_path; do
        [[ -f "$db_path" ]] || continue
        local project_name
        # DB path is <root>/.clavain/interspect/interspect.db — project root is 3 dirs up
        project_name=$(basename "$(dirname "$(dirname "$(dirname "$db_path")")")")

        local agents
        agents=$(sqlite3 "$db_path" "
            SELECT json_group_array(json_object(
                'agent', source,
                'project', '${project_name//\'/\'\'}',
                'dispatches', dispatches,
                'corrections', corrections
            ))
            FROM (
                SELECT
                    source,
                    SUM(CASE WHEN event='agent_dispatch' THEN 1 ELSE 0 END) AS dispatches,
                    SUM(CASE WHEN event='override' THEN 1 ELSE 0 END) AS corrections
                FROM evidence
                WHERE ts > datetime('now', '-${window_days} days') AND source LIKE 'fd-%' AND $(_interspect_eligible_sql)
                GROUP BY source
                HAVING dispatches > 0
            );
        " 2>/dev/null) || continue
        [[ -z "$agents" || "$agents" == "null" ]] && continue
        all_agents+=("$agents")
    done < <(_interspect_discover_project_dbs)

    # Also include current project
    local current_db
    current_db=$(_interspect_db_path 2>/dev/null) || current_db=""
    if [[ -n "$current_db" && -f "$current_db" ]]; then
        local current_project=""
        current_project=$(_interspect_project_name 2>/dev/null) || current_project=""
        local current_agents
        current_agents=$(sqlite3 "$current_db" "
            SELECT json_group_array(json_object(
                'agent', source,
                'project', '${current_project//\'/\'\'}',
                'dispatches', dispatches,
                'corrections', corrections
            ))
            FROM (
                SELECT
                    source,
                    SUM(CASE WHEN event='agent_dispatch' THEN 1 ELSE 0 END) AS dispatches,
                    SUM(CASE WHEN event='override' THEN 1 ELSE 0 END) AS corrections
                FROM evidence
                WHERE ts > datetime('now', '-${window_days} days') AND source LIKE 'fd-%' AND $(_interspect_eligible_sql)
                GROUP BY source
                HAVING dispatches > 0
            );
        " 2>/dev/null) || true
        [[ -n "$current_agents" && "$current_agents" != "null" ]] && all_agents+=("$current_agents")
    fi

    # Merge: aggregate by agent across all projects
    if [[ ${#all_agents[@]} -eq 0 ]]; then
        echo '{"agents":[],"project_count":0}'
        return 0
    fi

    printf '%s\n' "${all_agents[@]}" | jq -s '
        [. | flatten | group_by(.agent) | .[] | {
            agent: .[0].agent,
            projects: ([.[].project] | unique),
            project_count: ([.[].project] | unique | length),
            total_dispatches: ([.[].dispatches] | add),
            total_corrections: ([.[].corrections] | add),
            override_rate: (([.[].corrections] | add) / (([.[].dispatches] | add) | if . == 0 then 1 else . end) * 100 | . * 10 | floor / 10)
        }] | sort_by(-.total_corrections) | {
            agents: .,
            project_count: ([.[] | .projects[]] | unique | length)
        }
    '
}

# ─── Overlay generation ─────────────────────────────────────────────────────

# _interspect_generate_overlay <target> [<kind>]
# Dual-mode generation:
#   kind=agent (default) — emit prompt overlay from override evidence (existing behavior)
#   kind=tool             — emit CLAUDE.md remediation from tool-pattern evidence
# Returns the markdown body (without frontmatter) on stdout.
_interspect_generate_overlay() {
    local target="$1"
    local kind="${2:-agent}"

    case "$kind" in
        agent) ;;
        tool)
            _interspect_generate_tool_remediation "$target"
            return $?
            ;;
        *)
            echo "ERROR: Invalid kind '$kind'. Must be 'agent' or 'tool'." >&2
            return 1
            ;;
    esac

    local agent="$target"
    local db
    db=$(_interspect_db_path) || return 1

    local escaped_agent
    escaped_agent=$(_interspect_sql_escape "$agent")

    # Get top correction reasons
    local reasons
    reasons=$(sqlite3 -separator '|' "$db" "
        SELECT override_reason, COUNT(*) as cnt
        FROM evidence
        WHERE (COALESCE(gate_source, source) = '${escaped_agent}' OR source LIKE '%${escaped_agent}')
          AND event = 'override' AND $(_interspect_eligible_sql)
        GROUP BY override_reason
        ORDER BY cnt DESC
        LIMIT 5;
    " 2>/dev/null) || reasons=""

    if [[ -z "$reasons" ]]; then
        echo "No correction evidence found for ${agent}."
        return 1
    fi

    # Get total correction count
    local total_corrections
    total_corrections=$(sqlite3 "$db" "
        SELECT COUNT(*)
        FROM evidence
        WHERE (COALESCE(gate_source, source) = '${escaped_agent}' OR source LIKE '%${escaped_agent}')
          AND event = 'override' AND $(_interspect_eligible_sql);
    " 2>/dev/null) || total_corrections="0"

    # Detect project type
    local project_type=""
    local root=""
    if root=$(_interspect_project_root); then
        if [[ -f "${root}/go.mod" ]]; then project_type="Go"
        elif [[ -f "${root}/package.json" ]]; then project_type="TypeScript/JavaScript"
        elif [[ -f "${root}/pyproject.toml" || -f "${root}/setup.py" ]]; then project_type="Python"
        elif [[ -f "${root}/Cargo.toml" ]]; then project_type="Rust"
        fi
    fi

    local project=""
    project=$(_interspect_project_name 2>/dev/null) || project="unknown"

    # Generate overlay content
    local content=""
    content+="## ${agent} — Project-Specific Tuning"$'\n'
    content+=""$'\n'
    content+="Project: ${project}${project_type:+ (${project_type})}"$'\n'
    content+="Based on ${total_corrections} corrections."$'\n'
    content+=""$'\n'
    content+="### Correction Patterns"$'\n'
    content+=""$'\n'

    while IFS='|' read -r reason count; do
        [[ -z "$reason" ]] && continue
        content+="- **${reason}**: ${count} corrections"$'\n'
    done <<< "$reasons"

    content+=""$'\n'
    content+="### Guidance"$'\n'
    content+=""$'\n'
    content+="When reviewing code in this project:"$'\n'
    content+="- Focus on patterns relevant to ${project_type:-this project} ecosystem"$'\n'
    content+="- Avoid generic recommendations that don't apply to this codebase"$'\n'
    content+="- Prioritize findings that are actionable within the project's architecture"$'\n'

    printf '%s' "$content"
}

# ─── Tool-pattern remediation ──────────────────────────────

# Validate a tool source name. Looser than agent name — tools have mixed case
# (Bash, Edit, Read) and the "tool-time" sentinel uses a hyphen.
# Args: $1=source_name
# Returns: 0 if valid, 1 if not
_interspect_validate_tool_source() {
    local src="$1"
    if [[ ! "$src" =~ ^[A-Za-z][A-Za-z0-9_-]*$ ]]; then
        echo "ERROR: Invalid tool source '${src}'. Must match [A-Za-z][A-Za-z0-9_-]*." >&2
        return 1
    fi
    return 0
}

# Generate CLAUDE.md remediation suggestions for a tool source from
# source_kind='tool' evidence accumulated by the tool-time bridge (sfhq.2).
# Args: $1=tool_source (e.g., 'Bash', 'Edit', 'tool-time')
# Output: remediation markdown body on stdout (no frontmatter)
# Returns: 0 on success, 1 if no evidence found or invalid source
_interspect_generate_tool_remediation() {
    local src="$1"

    if ! _interspect_validate_tool_source "$src"; then
        return 1
    fi

    local db
    db=$(_interspect_db_path) || return 1

    local escaped
    escaped=$(_interspect_sql_escape "$src")

    # Aggregate pattern types for this tool source.
    # Quarantine filter mirrors the policy used elsewhere: only past-quarantine
    # rows count toward remediation suggestions.
    local patterns
    patterns=$(sqlite3 -separator '|' "$db" "
        SELECT event, COUNT(*) as cnt
        FROM evidence
        WHERE source = '${escaped}'
          AND source_kind = 'tool'
          AND $(_interspect_eligible_sql)
        GROUP BY event
        ORDER BY cnt DESC;
    " 2>/dev/null) || patterns=""

    if [[ -z "$patterns" ]]; then
        echo "No tool-pattern evidence found for ${src}."
        return 1
    fi

    local total
    total=$(sqlite3 "$db" "
        SELECT COUNT(*)
        FROM evidence
        WHERE source = '${escaped}' AND source_kind = 'tool'
          AND $(_interspect_eligible_sql);
    " 2>/dev/null) || total="0"

    local project=""
    project=$(_interspect_project_name 2>/dev/null) || project="unknown"

    # Build remediation suggestions per pattern type.
    # Each branch produces a prescriptive rule the user can paste into CLAUDE.md.
    local content=""
    content+="## Tool Discipline — ${src}"$'\n'
    content+=""$'\n'
    content+="Project: ${project}"$'\n'
    content+="Based on ${total} pattern detection(s)."$'\n'
    content+=""$'\n'
    content+="### Suggested CLAUDE.md additions"$'\n'
    content+=""$'\n'

    while IFS='|' read -r event count; do
        [[ -z "$event" ]] && continue
        case "$event" in
            tool_error_rate_high)
                content+="- **${src} error rate** is high (${count} flagged session(s)). Verify args, paths, or environment before invoking; prefer dedicated tools (Read/Edit/Glob) over shell when possible."$'\n'
                ;;
            tool_rejection_rate_high)
                content+="- **${src} rejection rate** is high (${count} flagged session(s)). User frequently denies these calls — review whether they fit project norms before each invocation."$'\n'
                ;;
            tool_edit_without_read)
                content+="- **Read before Edit**: ${count} session(s) show edits to unread files. Always Read first to verify content and avoid blind overwrites."$'\n'
                ;;
            tool_bash_dominance)
                content+="- **Bash overuse** (${count} session(s)): prefer Glob/Grep/Read for file discovery and inspection. Reserve Bash for git, build, deploy, and shell-only operations."$'\n'
                ;;
            tool_low_diversity)
                content+="- **Low tool diversity** (${count} session(s)): expand tool usage. Underused tools often solve problems faster than the few being relied upon."$'\n'
                ;;
            *)
                content+="- **${event}** (${count} occurrence(s)): review tool usage for ${src}."$'\n'
                ;;
        esac
    done <<< "$patterns"

    content+=""$'\n'
    content+="*Paste these rules into your CLAUDE.md under a 'Tool Usage' section. Re-run \`/interspect:interspect-tune tool:${src}\` to refresh.*"$'\n'

    printf '%s' "$content"
}

# ─── Tool remediation write/disable + canary ───────────────

# Compute baseline pattern counts for a tool source. Returns a JSON object
# mapping event_type → count from source_kind='tool' evidence in the past
# N days. Used as the canary baseline at apply time.
# Args: $1=source, $2=window_days (default 7)
# Output: JSON object on stdout (empty {} if no evidence)
_interspect_compute_tool_baseline() {
    local src="$1"
    local window_days="${2:-7}"
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    [[ -f "$db" ]] || { echo "{}"; return 0; }

    local escaped
    escaped=$(_interspect_sql_escape "$src")

    local raw
    raw=$(sqlite3 -json "$db" "
        SELECT event, COUNT(*) as count
        FROM evidence
        WHERE source = '${escaped}'
          AND source_kind = 'tool'
          AND ts > datetime('now', '-${window_days} days')
          AND $(_interspect_eligible_sql)
        GROUP BY event;
    " 2>/dev/null) || raw="[]"

    [[ -z "$raw" ]] && raw="[]"

    echo "$raw" | jq -c 'if type == "array" then (map({(.event): .count}) | add // {}) else {} end' 2>/dev/null || echo "{}"
}

# Count tool-pattern detections since a given timestamp, filtered to one source.
# Used by /interspect:interspect-status to report canary recurrence.
# Args: $1=source, $2=since_ts (ISO 8601)
# Output: integer count on stdout
_interspect_count_tool_pattern_recurrence() {
    local src="$1"
    local since_ts="$2"
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    [[ -f "$db" ]] || { echo "0"; return 0; }

    local escaped_src escaped_ts
    escaped_src=$(_interspect_sql_escape "$src")
    escaped_ts=$(_interspect_sql_escape "$since_ts")

    sqlite3 "$db" "
        SELECT COUNT(*)
        FROM evidence
        WHERE source = '${escaped_src}'
          AND source_kind = 'tool'
          AND ts > '${escaped_ts}'
          AND $(_interspect_eligible_sql);
    " 2>/dev/null || echo "0"
}

# Write a tool remediation: file + canary entry + modification row.
# Path: .clavain/interspect/tool-remediations/<source>/<overlay_id>.md
#
# Side effects (in order):
#   1. Snapshot baseline pattern counts (JSON)
#   2. Write file with active: true frontmatter
#   3. Git commit
#   4. Insert canary row with baseline_pattern_counts populated
#   5. Insert modifications row with mod_type='tool_remediation'
#
# Note: tool-remediation files are interspect-internal artifacts under a fixed
# prefix; we skip _interspect_validate_target (which gates user-code edits) and
# enforce containment via path prefix check, mirroring the agent-overlay pattern.
#
# Args: $1=source, $2=overlay_id, $3=content
# Returns: 0 on success, 1 on failure
_interspect_write_tool_remediation() {
    # Bypass any inherited `git` shell-function override (some Claude Code
    # subshells inject one via BASH_FUNC_git%%). Function-scoped unset is
    # local to this call.
    unset -f git 2>/dev/null || true

    local source="$1"
    local overlay_id="$2"
    local content="$3"

    if ! _interspect_validate_tool_source "$source"; then
        return 1
    fi
    if ! _interspect_validate_overlay_id "$overlay_id"; then
        return 1
    fi

    # Sanitize content (matches overlay 2000-char limit)
    if ! content=$(_interspect_sanitize "$content" 2000); then
        echo "ERROR: Content rejected — contains instruction-like patterns" >&2
        return 1
    fi
    if [[ -z "$content" ]]; then
        echo "ERROR: Content empty after sanitization" >&2
        return 1
    fi

    local root
    root=$(_interspect_project_root) || return 1
    local rel_path=".clavain/interspect/tool-remediations/${source}/${overlay_id}.md"
    local fullpath
    fullpath=$(_interspect_project_path "$rel_path" "$root") || return 1

    # Containment: resolved path must stay within tool-remediations dir
    local tr_root="${root}/.clavain/interspect/tool-remediations/"
    case "$fullpath" in
        "${tr_root}"*) ;;
        *)
            echo "ERROR: Path escapes tool-remediations directory: ${fullpath}" >&2
            return 1
            ;;
    esac

    # Dedup: refuse to overwrite an existing remediation
    if [[ -f "$fullpath" ]]; then
        echo "ERROR: Tool remediation ${overlay_id} already exists for ${source}. Disable existing first via /interspect:interspect-revert tool:${source}." >&2
        return 1
    fi

    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    local baseline
    baseline=$(_interspect_compute_tool_baseline "$source")

    local ts expires_at
    ts=$(date -u '+%Y-%m-%dT%H:%M:%SZ')
    expires_at=$(date -u -d '+14 days' '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null \
        || date -u -v+14d '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null \
        || echo "")

    # Write file with frontmatter
    if ! mkdir -p "$(dirname "$fullpath")" 2>/dev/null; then
        echo "ERROR: Could not create tool-remediations directory" >&2
        return 1
    fi

    {
        printf '%s\n' "---"
        printf 'active: true\n'
        printf 'created: %s\n' "$ts"
        printf 'created_by: interspect-tune\n'
        printf 'source: %s\n' "$source"
        printf 'source_kind: tool\n'
        printf 'overlay_id: %s\n' "$overlay_id"
        printf 'baseline: %s\n' "$baseline"
        printf '%s\n' "---"
        printf '%s\n' "$content"
    } > "$fullpath"

    # Git commit (use _interspect_git -C to avoid cwd side effects)
    if ! _interspect_git -C "$root" add "$rel_path" 2>/dev/null; then
        rm -f "$fullpath"
        echo "ERROR: git add failed" >&2
        return 1
    fi
    if ! _interspect_git -C "$root" commit --no-verify -m "[interspect] Apply tool remediation ${overlay_id} for ${source}" >/dev/null 2>&1; then
        _interspect_git -C "$root" reset HEAD -- "$rel_path" 2>/dev/null || true
        rm -f "$fullpath"
        echo "ERROR: Git commit failed; remediation rolled back" >&2
        return 1
    fi

    local commit_sha
    commit_sha=$(_interspect_git -C "$root" rev-parse HEAD 2>/dev/null || echo "")

    # SQL-escape for inserts
    local e_filepath e_baseline e_source e_oid e_commit
    e_filepath=$(_interspect_sql_escape "$rel_path")
    e_baseline=$(_interspect_sql_escape "$baseline")
    e_source=$(_interspect_sql_escape "$source")
    e_oid=$(_interspect_sql_escape "$overlay_id")
    e_commit=$(_interspect_sql_escape "$commit_sha")
    local group_id="tool/${e_source}/${e_oid}"

    # Insert canary row (baseline_pattern_counts populated; agent baselines NULL)
    if ! _interspect_sqlite_write "$db" "INSERT INTO canary
            (file, commit_sha, group_id, applied_at, window_uses, window_expires_at,
             status, baseline_pattern_counts)
            VALUES ('${e_filepath}', '${e_commit}', '${group_id}', '${ts}',
                    ${_INTERSPECT_CANARY_WINDOW_USES:-20}, '${expires_at}',
                    'active', '${e_baseline}');"; then
        echo "WARN: Canary insert failed — remediation active but unmonitored" >&2
    fi

    # Insert modifications row
    _interspect_sqlite_write "$db" "INSERT INTO modifications
        (group_id, ts, tier, mod_type, target_file, commit_sha, confidence, evidence_summary, status)
        VALUES ('${group_id}', '${ts}', 'persistent', 'tool_remediation',
                '${e_filepath}', '${e_commit}', 0.8,
                'tool-pattern remediation for ${e_source}', 'applied');" || true

    echo "SUCCESS: Tool remediation ${overlay_id} applied for ${source}. Commit: ${commit_sha}"
    echo "Canary monitoring active. Run /interspect:interspect-status to check recurrence."
    echo "To undo: /interspect:interspect-revert tool:${source}"
    return 0
}

# Disable a tool remediation: set active: false in frontmatter, mark canary disabled.
# Idempotent — re-disabling an already-inactive remediation is a no-op.
# Args: $1=source, $2=overlay_id
# Returns: 0 on success (including no-op), 1 on hard failure
_interspect_disable_tool_remediation() {
    # Bypass `git` shell-function override (see _interspect_write_tool_remediation note)
    unset -f git 2>/dev/null || true

    local source="$1"
    local overlay_id="$2"

    if ! _interspect_validate_tool_source "$source"; then
        return 1
    fi
    if ! _interspect_validate_overlay_id "$overlay_id"; then
        return 1
    fi

    local root
    root=$(_interspect_project_root) || return 1
    local rel_path=".clavain/interspect/tool-remediations/${source}/${overlay_id}.md"
    local fullpath
    fullpath=$(_interspect_project_path "$rel_path" "$root") || return 1

    if [[ ! -f "$fullpath" ]]; then
        echo "ERROR: Tool remediation ${overlay_id} not found for ${source}" >&2
        return 1
    fi

    if ! _interspect_overlay_is_active "$fullpath"; then
        echo "INFO: Tool remediation ${overlay_id} for ${source} is already inactive"
        return 0
    fi

    # Toggle active: true → active: false in frontmatter (awk state machine
    # mirrors _interspect_disable_overlay_locked).
    local tmpfile="${fullpath}.tmp.$$"
    rm -f "$tmpfile"
    awk '
        /^---$/ { delim++ }
        delim == 1 && /^active: true$/ { $0 = "active: false" }
        { print }
    ' "$fullpath" > "$tmpfile"
    mv "$tmpfile" "$fullpath"

    if ! _interspect_git -C "$root" add "$rel_path" 2>/dev/null; then
        _interspect_git -C "$root" restore "$rel_path" 2>/dev/null || true
        echo "ERROR: git add failed" >&2
        return 1
    fi
    if ! _interspect_git -C "$root" commit --no-verify -m "[interspect] Disable tool remediation ${overlay_id} for ${source}" >/dev/null 2>&1; then
        _interspect_git -C "$root" reset HEAD -- "$rel_path" 2>/dev/null || true
        _interspect_git -C "$root" restore "$rel_path" 2>/dev/null || true
        echo "ERROR: Git commit failed; remediation not disabled" >&2
        return 1
    fi

    # Mark canary as user-disabled
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    local e_source e_oid
    e_source=$(_interspect_sql_escape "$source")
    e_oid=$(_interspect_sql_escape "$overlay_id")
    local group_id="tool/${e_source}/${e_oid}"

    _interspect_sqlite_write "$db" "UPDATE canary SET status = 'disabled', verdict_reason = 'user_disabled'
        WHERE group_id = '${group_id}' AND status = 'active';" || true

    echo "SUCCESS: Tool remediation ${overlay_id} disabled for ${source}."
    return 0
}

# ─── Skill calibration: tune overlays + canary + autonomy ─
#
# Third source_kind in the tune family, after agent overlays (sfhq.3) and tool
# remediations (sfhq.4). Differences from those precedents:
#   • Overlay files live in ~/.claude/skill-overlays/<plugin>:<skill>.md (USER
#     HOME, read by the Claude Code skill loader) — NOT in the project repo. So
#     the overlay file itself is not git-committed; only the routing-overrides.json
#     entry (kind=skill_tune) is repo-tracked.
#   • Canary samples go in skill_canary_samples (per-signal deltas), not the
#     agent/tool-shaped canary_samples table.
#   • Autonomy is gated per-ACTION via .clavain/interspect/skill-autonomy-policy.json
#     (tighten_description/when_to_use_add auto-apply; body rewrites / availability
#     propose-only) — layered on top of the existing global autonomy switch.

# Validate a skill name. Accepts bare "<skill>" or namespaced "<plugin>:<skill>"
# (lowercase, digits, hyphens; exactly one optional colon). Rejects traversal,
# slashes, and shell-injection metacharacters.
# Args: $1=skill_name
# Returns: 0 if valid, 1 if not
_interspect_validate_skill_name() {
    local name="$1"
    if [[ ! "$name" =~ ^[a-z][a-z0-9-]*(:[a-z][a-z0-9-]*)?$ ]]; then
        echo "ERROR: Invalid skill name '${name}'. Must match <skill> or <plugin>:<skill> (lowercase, hyphens)." >&2
        return 1
    fi
    return 0
}

# Resolve the on-disk overlay path for a skill. Lives under $HOME so the skill
# loader can merge it over the source SKILL.md regardless of active project.
# Args: $1=skill_name
# Output: absolute path on stdout
_interspect_skill_overlay_path() {
    local name="$1"
    _interspect_validate_skill_name "$name" || return 1
    printf '%s/.claude/skill-overlays/%s.md' "${HOME}" "$name"
}

# Built-in per-action autonomy defaults (used when the policy file is absent).
_INTERSPECT_SKILL_AUTO_APPLY_DEFAULT="tighten_description when_to_use_add"
_INTERSPECT_SKILL_PROPOSE_ONLY_DEFAULT="skill_md_body_rewrite availability"

# Load the per-action skill autonomy policy into space-separated globals.
# Source: .clavain/interspect/skill-autonomy-policy.json with shape
#   {"auto_apply":[...], "propose_only":[...]}. Defaults applied if missing.
# Sets: _INTERSPECT_SKILL_AUTO_APPLY, _INTERSPECT_SKILL_PROPOSE_ONLY
_interspect_load_skill_autonomy_policy() {
    [[ -n "${_INTERSPECT_SKILL_POLICY_LOADED:-}" ]] && return 0
    _INTERSPECT_SKILL_POLICY_LOADED=1

    local root="" policy=""
    if root=$(_interspect_project_root); then
        policy=$(_interspect_project_path ".clavain/interspect/skill-autonomy-policy.json" "$root") || policy=""
    fi

    _INTERSPECT_SKILL_AUTO_APPLY="$_INTERSPECT_SKILL_AUTO_APPLY_DEFAULT"
    _INTERSPECT_SKILL_PROPOSE_ONLY="$_INTERSPECT_SKILL_PROPOSE_ONLY_DEFAULT"

    if [[ -f "$policy" ]]; then
        local auto propose
        auto=$(jq -r '.auto_apply[]? // empty' "$policy" 2>/dev/null | tr '\n' ' ' | sed 's/ *$//')
        propose=$(jq -r '.propose_only[]? // empty' "$policy" 2>/dev/null | tr '\n' ' ' | sed 's/ *$//')
        [[ -n "$auto" ]] && _INTERSPECT_SKILL_AUTO_APPLY="$auto"
        [[ -n "$propose" ]] && _INTERSPECT_SKILL_PROPOSE_ONLY="$propose"
    fi
    return 0
}

# Is an action in the auto-apply safe-list?
# Args: $1=action
# Returns: 0 if auto-apply-eligible, 1 otherwise
_interspect_skill_action_is_auto() {
    local action="$1"
    _interspect_load_skill_autonomy_policy
    local a
    for a in $_INTERSPECT_SKILL_AUTO_APPLY; do
        [[ "$a" == "$action" ]] && return 0
    done
    return 1
}

# Emit per-signal recency-naive means for a skill over a trailing window.
# Output: "<signal_kind>|<mean>" rows (one per signal_kind present).
# Args: $1=skill_name, $2=window_days (default 30)
_interspect_skill_signal_means() {
    local skill="$1" window_days="${2:-30}"
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    [[ -f "$db" ]] || return 0
    local escaped; escaped=$(_interspect_sql_escape "$skill")
    sqlite3 -separator '|' "$db" "
        SELECT signal_kind, ROUND(AVG(value), 6)
        FROM skill_signals s
        WHERE skill_name = '${escaped}'
          AND $(_interspect_skill_signal_eligible_sql s)
          AND observed_at > datetime('now', '-${window_days} days')
        GROUP BY signal_kind;
    " 2>/dev/null || true
}

# Count distinct invocations for a skill in a trailing window.
# Args: $1=skill_name, $2=window_days (default 30)
_interspect_skill_invocation_count() {
    local skill="$1" window_days="${2:-30}"
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    [[ -f "$db" ]] || { echo 0; return 0; }
    local escaped; escaped=$(_interspect_sql_escape "$skill")
    sqlite3 "$db" "
        SELECT COUNT(DISTINCT invocation_id)
        FROM skill_signals s
        WHERE skill_name = '${escaped}'
          AND $(_interspect_skill_signal_eligible_sql s)
          AND observed_at > datetime('now', '-${window_days} days');
    " 2>/dev/null || echo 0
}

# Baseline per-signal means as a compact JSON object (pre-overlay snapshot).
# Args: $1=skill_name, $2=window_days (default 30)
# Output: JSON like {"tokens":0.7,"error":0.95,...} ({} if no signals)
_interspect_skill_baseline_json() {
    local skill="$1" window_days="${2:-30}"
    local out="{}" line k v
    while IFS='|' read -r k v; do
        [[ -z "$k" ]] && continue
        out=$(echo "$out" | jq -c --arg k "$k" --argjson v "${v:-0}" '. + {($k): $v}')
    done < <(_interspect_skill_signal_means "$skill" "$window_days")
    printf '%s' "$out"
}

# Select the tune action from the dominant signal deficit. Mirrors the plan's
# Task 6 Step 2 mapping. Reads trailing-30d signal means.
#   error      worst (deficit > 0.2)  → skill_md_body_rewrite (propose-only)
#   no_redirect worst                 → tighten_description
#   tokens      worst                 → when_to_use_add
#   all signals healthy + low usage   → availability (propose-only)
#   otherwise                         → tighten_description (mild default)
# Args: $1=skill_name
# Output: one action keyword on stdout
_interspect_select_skill_action() {
    local skill="$1"
    local t_err="1.0" t_nr="1.0" t_tok="1.0"
    local k v
    while IFS='|' read -r k v; do
        case "$k" in
            error) t_err="$v" ;;
            no_redirect) t_nr="$v" ;;
            tokens) t_tok="$v" ;;
        esac
    done < <(_interspect_skill_signal_means "$skill")

    # Deficits (1 - mean); pick the largest if it clears the 0.2 floor.
    local action
    action=$(awk -v e="$t_err" -v n="$t_nr" -v k="$t_tok" 'BEGIN {
        de = 1 - e; dn = 1 - n; dk = 1 - k;
        floor = 0.2;
        best = de; pick = "error";
        if (dn > best) { best = dn; pick = "no_redirect" }
        if (dk > best) { best = dk; pick = "tokens" }
        if (best < floor) { print "none"; exit }
        if (pick == "error") print "skill_md_body_rewrite";
        else if (pick == "no_redirect") print "tighten_description";
        else print "when_to_use_add";
    }')

    if [[ "$action" == "none" ]]; then
        local invs; invs=$(_interspect_skill_invocation_count "$skill")
        if (( invs < ${_INTERSPECT_SKILL_MIN_SIGNALS:-10} )); then
            echo "availability"
        else
            echo "tighten_description"
        fi
        return 0
    fi
    echo "$action"
}

# Generate the skill overlay body (no frontmatter) for an action. The body uses
# two named sections the skill loader recognises: description-overlay and
# when-to-use-overlay. body rewrites and availability are advisory text.
# Args: $1=skill_name, $2=action
# Output: markdown body on stdout; returns 1 if no signal evidence
_interspect_generate_skill_overlay() {
    local skill="$1" action="${2:-}"
    _interspect_validate_skill_name "$skill" || return 1
    [[ -z "$action" ]] && action=$(_interspect_select_skill_action "$skill")

    local means; means=$(_interspect_skill_signal_means "$skill")
    if [[ -z "$means" ]]; then
        echo "No skill-signal evidence found for ${skill}."
        return 1
    fi

    local invs; invs=$(_interspect_skill_invocation_count "$skill")
    local report=""
    local k v
    while IFS='|' read -r k v; do
        [[ -z "$k" ]] && continue
        report+="- ${k}: ${v}"$'\n'
    done <<< "$means"

    local content=""
    case "$action" in
        tighten_description)
            content+="## description-overlay"$'\n\n'
            content+="Narrow when this skill auto-triggers. Recent signals (${invs} invocations) show redirect/over-eager activation:"$'\n\n'
            content+="${report}"$'\n'
            content+="Apply only when the request clearly matches this skill's core purpose; defer to a more specific skill when the match is partial."$'\n'
            ;;
        when_to_use_add)
            content+="## when-to-use-overlay"$'\n\n'
            content+="Add negative triggers — situations where this skill should NOT fire (token/utilization signals indicate low marginal value, ${invs} invocations):"$'\n\n'
            content+="${report}"$'\n'
            content+="- Skip for trivial one-shot lookups already answerable inline."$'\n'
            content+="- Skip when a cheaper, more targeted skill covers the request."$'\n'
            ;;
        skill_md_body_rewrite)
            content+="## description-overlay"$'\n\n'
            content+="PROPOSED (body rewrite — human review required). Error signal is degraded across ${invs} invocations:"$'\n\n'
            content+="${report}"$'\n'
            content+="Review the SKILL.md body for steps that fail or mislead; this overlay does not auto-apply."$'\n'
            ;;
        availability)
            content+="## when-to-use-overlay"$'\n\n'
            content+="PROPOSED (availability adjustment — human review required). Signals are healthy but utilization is low (${invs} invocations):"$'\n\n'
            content+="${report}"$'\n'
            content+="Consider broadening the description so the skill surfaces for more matching requests."$'\n'
            ;;
        *)
            echo "ERROR: Unknown skill action '${action}'." >&2
            return 1
            ;;
    esac
    printf '%s' "$content"
}

# Upsert a kind=skill_tune entry into routing-overrides.json. Dedups on the
# namespaced agent sentinel "skill:<name>" (keeps unique_by(.agent) in the agent
# apply path well-behaved; real agents are fd-*, so no collision). Atomic write
# + git commit, mirroring the propose/apply precedent.
# Args: $1=skill $2=action $3=state $4=evidence_ids(JSON) $5=patch
#       $6=modification_id(int|null) $7=canary_until(iso|"")
_interspect_upsert_skill_override() {
    local skill="$1" action="$2" state="$3" evidence_ids="${4:-[]}" patch="$5"
    local mod_id="${6:-null}" canary_until="${7:-}"

    _interspect_validate_skill_name "$skill" || return 1
    if ! printf '%s\n' "$evidence_ids" | jq -e 'type == "array"' >/dev/null 2>&1; then
        evidence_ids="[]"
    fi

    local root
    root=$(_interspect_project_root) || return 1
    local filepath="${FLUX_ROUTING_OVERRIDES_PATH:-.claude/routing-overrides.json}"
    _interspect_validate_overrides_path "$filepath" || return 1
    local fullpath="${root}/${filepath}"

    local key="skill:${skill}"
    local created; created=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    local sanitized_patch; sanitized_patch=$(_interspect_sanitize "$patch" 2000 2>/dev/null || printf '%s' "$patch")

    local current
    current=$(_interspect_read_routing_overrides)

    local entry
    entry=$(jq -n \
        --arg agent "$key" \
        --arg kind "skill_tune" \
        --arg skill "$skill" \
        --arg action "$action" \
        --arg state "$state" \
        --argjson evidence_ids "$evidence_ids" \
        --arg patch "$sanitized_patch" \
        --arg created "$created" \
        --arg created_by "interspect-tune" \
        --argjson modification_id "${mod_id:-null}" \
        --arg canary_until "$canary_until" \
        '{agent:$agent, kind:$kind, skill:$skill, action:$action, patch:$patch, evidence_ids:$evidence_ids, state:$state, created:$created, created_by:$created_by}
         + (if $modification_id != null then {modification_id:$modification_id} else {} end)
         + (if $canary_until != "" then {canary_until:$canary_until} else {} end)')

    local merged
    merged=$(echo "$current" | jq --argjson e "$entry" --arg key "$key" \
        '.overrides = ([.overrides[] | select(.agent != $key)] + [$e])')

    mkdir -p "$(dirname "$fullpath")" 2>/dev/null || true
    local tmpfile="${fullpath}.tmp.$$"
    echo "$merged" | jq '.' > "$tmpfile" || { rm -f "$tmpfile"; return 1; }
    if ! jq -e '.' "$tmpfile" >/dev/null 2>&1; then rm -f "$tmpfile"; return 1; fi
    mv "$tmpfile" "$fullpath"

    _interspect_git -C "$root" add "$filepath" 2>/dev/null || true
    _interspect_git -C "$root" commit --no-verify -m "[interspect] skill_tune ${state}: ${skill} (${action})" >/dev/null 2>&1 || true
    return 0
}

# Insert a modifications row for a skill tune and echo the new modification id.
# Args: $1=skill $2=action $3=status(applied|proposed) $4=baseline_json $5=overlay_rel_or_home_path
# Output: integer modification id on stdout
_interspect_insert_skill_modification() {
    local skill="$1" action="$2" status="$3" baseline="$4" target="$5"
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    local ts; ts=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    local e_skill e_action e_baseline e_target
    e_skill=$(_interspect_sql_escape "$skill")
    e_action=$(_interspect_sql_escape "$action")
    e_baseline=$(_interspect_sql_escape "$baseline")
    e_target=$(_interspect_sql_escape "$target")
    local group_id="skill/${e_skill}"
    # INSERT + last_insert_rowid() in ONE sqlite3 process so the id is captured.
    sqlite3 "$db" "
        INSERT INTO modifications (group_id, ts, tier, mod_type, target_file, commit_sha, confidence, evidence_summary, status)
        VALUES ('${group_id}', '${ts}', 'persistent', 'skill_tune', '${e_target}', NULL, 0.8, '${e_baseline}', '${status}');
        SELECT last_insert_rowid();
    " 2>/dev/null || echo ""
}

# Auto-apply path: write the overlay file to ~/.claude/skill-overlays/, record a
# modifications row + routing-overrides entry (state=active), and arm the canary.
# Args: $1=skill $2=action $3=content $4=evidence_ids(JSON, default [])
# Returns: 0 on success; echoes "modification_id=<n>" line on success
_interspect_write_skill_overlay() {
    local skill="$1" action="$2" content="$3" evidence_ids="${4:-[]}"

    _interspect_validate_skill_name "$skill" || return 1

    local overlay_path
    overlay_path=$(_interspect_skill_overlay_path "$skill") || return 1

    # Containment: must stay within ~/.claude/skill-overlays/
    local overlays_root="${HOME}/.claude/skill-overlays/"
    case "$overlay_path" in
        "${overlays_root}"*) ;;
        *) echo "ERROR: Path escapes skill-overlays directory: ${overlay_path}" >&2; return 1 ;;
    esac

    if ! content=$(_interspect_sanitize "$content" 2000); then
        echo "ERROR: Overlay content rejected — instruction-like patterns (prompt injection)" >&2
        return 1
    fi
    [[ -z "$content" ]] && { echo "ERROR: Overlay content empty after sanitization" >&2; return 1; }

    if [[ -f "$overlay_path" ]]; then
        echo "ERROR: Skill overlay already exists for ${skill}. Revert first: /interspect:interspect-revert --source-kind=skill ${skill}" >&2
        return 1
    fi

    _interspect_load_confidence
    local baseline; baseline=$(_interspect_skill_baseline_json "$skill")
    local ts canary_until
    ts=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    canary_until=$(date -u -d "+${_INTERSPECT_CANARY_WINDOW_DAYS:-14} days" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null \
        || date -u -v+"${_INTERSPECT_CANARY_WINDOW_DAYS:-14}"d +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || echo "")

    # Modifications row first — its id links overlay ↔ canary samples.
    local mod_id
    mod_id=$(_interspect_insert_skill_modification "$skill" "$action" "applied" "$baseline" "$overlay_path")
    if ! [[ "$mod_id" =~ ^[0-9]+$ ]]; then
        echo "ERROR: Failed to record skill modification" >&2
        return 1
    fi

    mkdir -p "$(dirname "$overlay_path")" 2>/dev/null || { echo "ERROR: cannot create skill-overlays dir" >&2; return 1; }
    local tmpfile="${overlay_path}.tmp.$$"
    {
        printf '%s\n' '---'
        printf 'overlay_for: %s\n' "$skill"
        printf 'generated_by: interspect:tune\n'
        printf 'generated_at: %s\n' "$ts"
        printf 'action: %s\n' "$action"
        printf 'modification_id: %s\n' "$mod_id"
        printf 'evidence_ids: %s\n' "$evidence_ids"
        printf 'canary_until: %s\n' "$canary_until"
        printf 'active: true\n'
        printf '%s\n' '---'
        printf '%s\n' "$content"
    } > "$tmpfile" && mv "$tmpfile" "$overlay_path"

    _interspect_upsert_skill_override "$skill" "$action" "active" "$evidence_ids" "$content" "$mod_id" "$canary_until"

    echo "SUCCESS: Skill overlay applied for ${skill} (${action}). Overlay: ${overlay_path}"
    echo "Skill calibration is frozen: nothing monitors this overlay or reverts it automatically."
    echo "To undo: /interspect:interspect-revert --source-kind=skill ${skill}"
    echo "modification_id=${mod_id}"
    return 0
}

# Propose-only path: record a proposed modification + routing-overrides entry.
# No overlay file is written (so the skill loader does not pick it up).
# Args: $1=skill $2=action $3=content $4=evidence_ids(JSON, default [])
_interspect_propose_skill_tune() {
    local skill="$1" action="$2" content="$3" evidence_ids="${4:-[]}"
    _interspect_validate_skill_name "$skill" || return 1

    local baseline; baseline=$(_interspect_skill_baseline_json "$skill")
    local mod_id
    mod_id=$(_interspect_insert_skill_modification "$skill" "$action" "proposed" "$baseline" "(proposed)")
    if ! [[ "$mod_id" =~ ^[0-9]+$ ]]; then
        echo "ERROR: Failed to record skill proposal" >&2
        return 1
    fi
    _interspect_upsert_skill_override "$skill" "$action" "proposed" "$evidence_ids" "$content" "$mod_id" ""

    echo "PROPOSED: skill tune for ${skill} (${action}). Review in /interspect:interspect-status --source-kind=skill."
    echo "To apply: /interspect:interspect-approve --source-kind=skill ${skill}"
    echo "modification_id=${mod_id}"
    return 0
}

# Revert/disable a skill overlay: remove the overlay file, mark the modification
# reverted, and flip the routing-overrides entry to state=reverted.
# Args: $1=skill
_interspect_disable_skill_overlay() {
    local skill="$1"
    _interspect_validate_skill_name "$skill" || return 1
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    local overlay_path; overlay_path=$(_interspect_skill_overlay_path "$skill") || return 1
    local e_skill; e_skill=$(_interspect_sql_escape "$skill")
    local group_id="skill/${e_skill}"

    [[ -f "$overlay_path" ]] && rm -f "$overlay_path"

    _interspect_sqlite_write "$db" "UPDATE modifications SET status = 'reverted'
        WHERE group_id = '${group_id}' AND status IN ('applied', 'proposed');" || true

    # Mark any active canary samples' parent modification as reverted is implicit;
    # flip the override entry so status display reflects the revert.
    local action
    action=$(_interspect_read_routing_overrides | jq -r --arg k "skill:${skill}" '.overrides[] | select(.agent==$k) | .action // "tighten_description"' 2>/dev/null | head -1)
    [[ -z "$action" ]] && action="tighten_description"
    _interspect_upsert_skill_override "$skill" "$action" "reverted" "[]" "" "null" ""

    echo "SUCCESS: Skill overlay reverted for ${skill}."
    return 0
}

# Per-action autonomy gate for skills. Composes the global autonomy switch with
# the per-action safe-list and the shared rate-limit / circuit-breaker / baseline
# guards. Returns 0 = auto-apply, 1 = propose.
# Args: $1=skill $2=action
_interspect_skill_should_auto_apply() {
    local skill="$1" action="$2"

    _interspect_is_autonomous || return 1
    _interspect_skill_action_is_auto "$action" || return 1

    # System breaker + global rate limit (shared with the agent/tool path).
    # Redirect stdout: the breaker's sentinel write may echo the busy_timeout
    # PRAGMA value, which would otherwise pollute this gate when called in $(...).
    if _interspect_system_breaker_check >/dev/null; then
        echo "[interspect] System breaker tripped — skill auto-apply disabled." >&2
        return 1
    fi
    if _interspect_rate_limit_exceeded; then
        echo "INFO: Rate limit exceeded — forcing propose mode for ${skill}." >&2
        return 1
    fi
    if _interspect_circuit_breaker_tripped "skill/${skill}"; then
        echo "INFO: Circuit breaker tripped for ${skill} — forcing propose mode." >&2
        return 1
    fi

    # Need a minimum baseline of signal evidence before auto-applying.
    local invs; invs=$(_interspect_skill_invocation_count "$skill")
    if (( invs < ${_INTERSPECT_SKILL_MIN_SIGNALS:-10} )); then
        echo "INFO: Insufficient skill signals for ${skill} (${invs}/${_INTERSPECT_SKILL_MIN_SIGNALS:-10}) — forcing propose mode." >&2
        return 1
    fi
    return 0
}

# Record one skill canary sample (per-signal delta vs. pre-overlay baseline).
# per_signal_delta = canary_value - baseline_value (negative = regression).
# Idempotent on (modification_id, invocation_id, signal_kind).
# Args: $1=mod_id $2=skill $3=invocation_id $4=signal_kind $5=baseline_value $6=canary_value
_interspect_record_skill_canary_sample() {
    local mod_id="$1" skill="$2" invocation_id="$3" signal_kind="$4" baseline="$5" value="$6"
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    local ts; ts=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    local e_skill e_inv e_sig
    e_skill=$(_interspect_sql_escape "$skill")
    e_inv=$(_interspect_sql_escape "$invocation_id")
    e_sig=$(_interspect_sql_escape "$signal_kind")
    local delta; delta=$(awk -v c="$value" -v b="${baseline:-0}" 'BEGIN{printf "%.6f", c-b}')
    local base_sql="${baseline:-NULL}"; [[ -z "$baseline" ]] && base_sql="NULL"
    # Redirect stdout: _interspect_sqlite_write may echo the busy_timeout PRAGMA
    # value; this is a write, so nothing on stdout is meaningful to callers.
    _interspect_sqlite_write "$db" "INSERT OR IGNORE INTO skill_canary_samples
        (modification_id, skill_name, invocation_id, signal_kind, baseline_value, canary_value, per_signal_delta, observed_at)
        SELECT ${mod_id}, s.skill_name, s.invocation_id, s.signal_kind, ${base_sql}, ${value}, ${delta}, '${ts}'
        FROM skill_signals s
        WHERE s.skill_name='${e_skill}' AND s.invocation_id='${e_inv}' AND s.signal_kind='${e_sig}'
          AND $(_interspect_skill_signal_eligible_sql s);" >/dev/null
}

# Evaluate a skill canary. Regression trigger (plan Task 7 Step 2): ANY individual
# signal regresses > alert_pct (default 20%) AND the composite regresses > 10%.
# Composite here is the mean of per-signal canary means vs. the mean of baselines
# (the authoritative goal-weighted score lives in score-skills.py; the canary only
# needs a stable aggregate to gate on). On trigger, reverts the overlay.
# Args: $1=mod_id
# Output: verdict word: "reverted" | "ok" | "pending"
_interspect_evaluate_skill_canary() {
    local mod_id="$1"
    local db="${_INTERSPECT_DB:-$(_interspect_db_path)}"
    _interspect_load_confidence
    local alert_pct="${_INTERSPECT_CANARY_ALERT_PCT:-20}"
    local min_samples="${_INTERSPECT_SKILL_CANARY_MIN_SAMPLES:-3}"

    # Need a minimum number of distinct invocations sampled before judging.
    local n_inv
    n_inv=$(sqlite3 "$db" "SELECT COUNT(DISTINCT invocation_id) FROM skill_canary_samples c WHERE modification_id = ${mod_id} AND $(_interspect_skill_canary_eligible_sql c);" 2>/dev/null || echo 0)
    if (( n_inv < min_samples )); then
        echo "pending"; return 0
    fi

    # Per-signal: baseline (constant) vs. mean canary value → relative delta.
    # Emit "any_regressed" and composite components via awk.
    local rows
    rows=$(sqlite3 -separator '|' "$db" "
        SELECT signal_kind, MAX(baseline_value), AVG(canary_value)
        FROM skill_canary_samples c
        WHERE modification_id = ${mod_id}
          AND $(_interspect_skill_canary_eligible_sql c)
        GROUP BY signal_kind;
    " 2>/dev/null)
    [[ -z "$rows" ]] && { echo "pending"; return 0; }

    local verdict
    verdict=$(echo "$rows" | awk -F'|' -v alert="$alert_pct" '
        {
            sig=$1; base=$2+0; canary=$3+0;
            if (base > 0) {
                rel = (canary - base) / base * 100;
                if (rel <= -alert) any_reg = 1;
            }
            sum_base += base; sum_canary += canary; n++;
        }
        END {
            if (n == 0) { print "pending"; exit }
            comp_rel = (sum_base > 0) ? (sum_canary - sum_base) / sum_base * 100 : 0;
            if (any_reg == 1 && comp_rel <= -10) print "reverted"; else print "ok";
        }')

    if [[ "$verdict" == "reverted" ]]; then
        # Resolve skill from the modification group_id and revert.
        local skill
        skill=$(sqlite3 "$db" "SELECT REPLACE(group_id,'skill/','') FROM modifications WHERE id = ${mod_id} LIMIT 1;" 2>/dev/null)
        if [[ -n "$skill" ]]; then
            _interspect_disable_skill_overlay "$skill" >/dev/null 2>&1 || true
        fi
        # Belt-and-suspenders: ensure the row is marked reverted even if name lookup failed.
        # Redirect stdout so the sqlite PRAGMA echo does not pollute the verdict.
        _interspect_sqlite_write "$db" "UPDATE modifications SET status = 'reverted' WHERE id = ${mod_id} AND status = 'applied';" >/dev/null 2>&1 || true
        echo "reverted"
        return 0
    fi
    echo "ok"
    return 0
}
