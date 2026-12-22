"""SQLite storage layer for the learning loop.

Guarantees:
- Never writes into the current working directory (CWD) by default or fallback.
- Rejects relative database paths and bare temp roots (/tmp, /var/tmp, /).
- Read-only opens always use `file:...?mode=ro` with explicit timeout + query_only=ON.
- Idempotent inserts via UNIQUE(dedup_key); duplicates are counted, never double-stored.
- Missing or locked databases raise typed StoreError without creating bogus source files.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import sqlite3
from typing import Any
from urllib.parse import quote

DEFAULT_TIMEOUT = 5.0
SCHEMA_VERSION = 2
REAL_VERDICTS = ("PASS", "PASS_WITH_NOTES", "BLOCK")

_FORBIDDEN_ROOTS = frozenset({
    "/",
    "/tmp",
    "/var/tmp",
    "/private/tmp",
    "/private/var/tmp",
    "/dev/shm",
})

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS learning_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS learning_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedup_key TEXT NOT NULL UNIQUE,
    event_kind TEXT NOT NULL CHECK(event_kind IN ('review_verdict', 'agent_override')),
    source_kind TEXT NOT NULL,
    source_id TEXT NOT NULL,
    occurred_at TEXT,
    work_item_id TEXT,
    bead_id TEXT,
    pr_ref TEXT,
    head_sha TEXT,
    producer_model TEXT,
    reviewer_model TEXT,
    verdict TEXT CHECK(verdict IS NULL OR verdict IN ('PASS', 'PASS_WITH_NOTES', 'BLOCK', 'UNKNOWN')),
    override_kind TEXT,
    defect_class TEXT CHECK(defect_class IS NULL OR defect_class IN ('operational-slip', 'semantic-drift')),
    escaped_from TEXT,
    findings_total INTEGER,
    blocking_findings INTEGER,
    round_num INTEGER,
    classification TEXT NOT NULL DEFAULT 'real' CHECK(classification IN ('real', 'excluded', 'unclassified')),
    classification_reason TEXT,
    meta_json TEXT NOT NULL DEFAULT '{}',
    recorded_at TEXT NOT NULL
);
"""

# Kept apart from the tables: an older database gains the classification columns
# only through the ALTERs in ensure_schema, and an index on a column that is not
# there yet fails.
INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_le_kind ON learning_events(event_kind);
CREATE INDEX IF NOT EXISTS idx_le_class ON learning_events(classification);
CREATE INDEX IF NOT EXISTS idx_le_producer ON learning_events(producer_model);
CREATE INDEX IF NOT EXISTS idx_le_reviewer ON learning_events(reviewer_model);
CREATE INDEX IF NOT EXISTS idx_le_work_item ON learning_events(work_item_id);
CREATE INDEX IF NOT EXISTS idx_le_head_sha ON learning_events(head_sha);
"""


class StoreError(RuntimeError):
    """Typed storage error with machine-readable code."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def _is_locked_error(exc: sqlite3.Error) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _is_under_cwd(path: pathlib.Path, cwd: pathlib.Path) -> bool:
    try:
        path.resolve(strict=False).relative_to(cwd.resolve(strict=False))
        return True
    except ValueError:
        return False


def resolve_db_path(
    explicit_db: str | pathlib.Path | None = None,
    *,
    env: dict[str, str] | None = None,
    forbid_cwd: bool = True,
) -> pathlib.Path:
    """Resolve and validate the target SQLite database path.

    Priority: explicit_db > $INTERSPECT_LOOP_DB > $XDG_STATE_HOME/interspect/learning-loop.db
              > $HOME/.local/state/interspect/learning-loop.db.

    Refuses:
    - relative paths
    - paths placed directly inside a bare temp root (/tmp/foo.db or /tmp/.clavain/...)
    - implicit/unqualified paths inside the current working directory (and any
      `.clavain/` path inside CWD) so a wrong working directory can never be written to.
    """
    env_map = os.environ if env is None else env
    raw: str | None = None
    explicit = explicit_db is not None and str(explicit_db).strip() != ""
    if explicit:
        raw = str(explicit_db).strip()
    elif env_map.get("INTERSPECT_LOOP_DB", "").strip():
        raw = env_map["INTERSPECT_LOOP_DB"].strip()
        explicit = True
    else:
        xdg = env_map.get("XDG_STATE_HOME", "").strip()
        home = env_map.get("HOME", "").strip()
        if xdg:
            base = pathlib.Path(xdg)
        elif home:
            base = pathlib.Path(home) / ".local" / "state"
        else:
            raise StoreError(
                "invalid_db_path",
                "cannot resolve learning-loop DB: set --db, INTERSPECT_LOOP_DB, XDG_STATE_HOME, or HOME",
            )
        if not base.is_absolute():
            raise StoreError("invalid_db_path", f"state directory must be absolute: {base}")
        raw = str(base / "interspect" / "learning-loop.db")

    if any(ord(c) < 32 or ord(c) == 127 for c in raw):
        raise StoreError("invalid_db_path", "database path contains control characters")

    path = pathlib.Path(raw)
    if not path.is_absolute():
        raise StoreError("invalid_db_path", f"database path must be absolute, got relative path: {raw}")

    if not path.name or raw.endswith("/"):
        raise StoreError("invalid_db_path", f"database path must name a file: {raw}")

    resolved_parent = path.parent.resolve(strict=False)
    parent_str = str(resolved_parent)
    if parent_str in _FORBIDDEN_ROOTS:
        raise StoreError("forbidden_path", f"refusing database directly in shared root: {parent_str}")

    # Refuse /tmp/.clavain/... or /var/tmp/.clavain/... (legacy CWD leak path)
    parts = resolved_parent.parts
    if len(parts) >= 3 and f"/{parts[1]}" in {"/tmp", "/dev"} and ".clavain" in parts[2:]:
        raise StoreError("forbidden_path", f"refusing .clavain state under shared temp root: {path}")
    if len(parts) >= 4 and f"/{parts[1]}/{parts[2]}" in {"/var/tmp", "/private/tmp"} and ".clavain" in parts[3:]:
        raise StoreError("forbidden_path", f"refusing .clavain state under shared temp root: {path}")

    if forbid_cwd:
        try:
            cwd = pathlib.Path.cwd()
        except OSError:
            cwd = None
        if cwd is not None:
            # Never allow implicit fallback or .clavain/ writes inside CWD
            if not explicit and _is_under_cwd(path, cwd):
                raise StoreError(
                    "wrong_working_directory",
                    f"refusing implicit write inside current working directory: {cwd}",
                )
            if ".clavain" in path.parts and _is_under_cwd(path, cwd):
                raise StoreError(
                    "wrong_working_directory",
                    f"refusing .clavain write inside current working directory: {cwd}",
                )

    return path


def open_readonly(path: str | pathlib.Path, *, timeout: float = DEFAULT_TIMEOUT) -> sqlite3.Connection:
    """Open an existing SQLite database strictly read-only (`mode=ro`) with timeout.

    Raises StoreError('missing', ...) if absent or StoreError('locked', ...) if busy/locked.
    Never creates the database file.
    """
    p = pathlib.Path(path)
    if not p.exists():
        raise StoreError("missing", f"database does not exist: {p}")
    if not p.is_file():
        raise StoreError("missing", f"database path is not a regular file: {p}")

    uri = f"file:{quote(str(p), safe='/')}?mode=ro"
    try:
        con = sqlite3.connect(uri, uri=True, timeout=timeout)
        con.execute(f"PRAGMA busy_timeout = {max(1, int(timeout * 1000))}")
        con.execute("PRAGMA query_only = ON")
        # Probe readability immediately so locked/corrupt DBs fail fast and cleanly.
        con.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return con
    except sqlite3.Error as exc:
        if _is_locked_error(exc):
            raise StoreError("locked", f"database is locked: {p}: {exc}") from exc
        raise StoreError("sqlite_error", f"cannot open read-only database {p}: {exc}") from exc


class LearningLoopStore:
    """SQLite store for deduplicated review verdicts and agent overrides."""

    def __init__(self, db_path: pathlib.Path, *, timeout: float = DEFAULT_TIMEOUT):
        self.db_path = pathlib.Path(db_path)
        self.timeout = float(timeout)

    def _connect_rw(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            con = sqlite3.connect(str(self.db_path), timeout=self.timeout)
            con.execute(f"PRAGMA busy_timeout = {max(1, int(self.timeout * 1000))}")
            con.execute("PRAGMA journal_mode = WAL")
            con.execute("PRAGMA synchronous = NORMAL")
            return con
        except sqlite3.Error as exc:
            if _is_locked_error(exc):
                raise StoreError("locked", f"target database is locked: {self.db_path}: {exc}") from exc
            raise StoreError("sqlite_error", f"cannot open target database {self.db_path}: {exc}") from exc

    def ensure_schema(self) -> None:
        con = self._connect_rw()
        try:
            with con:
                con.executescript(SCHEMA_SQL)
                # Additive migration for existing v1 DBs
                cols = {r[1] for r in con.execute("PRAGMA table_info(learning_events)").fetchall()}
                if "classification" not in cols:
                    con.execute(
                        "ALTER TABLE learning_events ADD COLUMN classification TEXT NOT NULL DEFAULT 'real'"
                    )
                if "classification_reason" not in cols:
                    con.execute("ALTER TABLE learning_events ADD COLUMN classification_reason TEXT")
                con.executescript(INDEX_SQL)
                con.execute(
                    "INSERT OR REPLACE INTO learning_meta(key, value) VALUES ('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
        except sqlite3.Error as exc:
            if _is_locked_error(exc):
                raise StoreError("locked", f"target database is locked during migration: {exc}") from exc
            raise StoreError("sqlite_error", f"schema init failed: {exc}") from exc
        finally:
            con.close()

    def insert_events(self, events: list[dict[str, Any]]) -> dict[str, int]:
        """Idempotently insert a batch of normalized events in one transaction.

        A stored review without a verdict (for example a timed-out attempt) takes
        the verdict when a later run supplies one. A stored verdict never changes.

        Returns {'inserted': int, 'upgraded': int, 'duplicates': int}.
        """
        self.ensure_schema()
        now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        inserted = 0
        upgraded = 0
        duplicates = 0
        con = self._connect_rw()
        try:
            con.execute("BEGIN IMMEDIATE")
            cur = con.cursor()
            for ev in events:
                meta = ev.get("meta")
                meta_json = json.dumps(meta if isinstance(meta, dict) else {}, sort_keys=True, separators=(",", ":"))
                cur.execute(
                    """
                    INSERT OR IGNORE INTO learning_events (
                        dedup_key, event_kind, source_kind, source_id, occurred_at,
                        work_item_id, bead_id, pr_ref, head_sha,
                        producer_model, reviewer_model, verdict,
                        override_kind, defect_class, escaped_from,
                        findings_total, blocking_findings, round_num,
                        classification, classification_reason,
                        meta_json, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ev["dedup_key"],
                        ev["event_kind"],
                        ev["source_kind"],
                        ev["source_id"],
                        ev.get("occurred_at"),
                        ev.get("work_item_id"),
                        ev.get("bead_id"),
                        ev.get("pr_ref"),
                        ev.get("head_sha"),
                        ev.get("producer_model"),
                        ev.get("reviewer_model"),
                        ev.get("verdict"),
                        ev.get("override_kind"),
                        ev.get("defect_class"),
                        ev.get("escaped_from"),
                        ev.get("findings_total"),
                        ev.get("blocking_findings"),
                        ev.get("round_num"),
                        ev.get("classification") or "real",
                        ev.get("classification_reason"),
                        meta_json,
                        now_iso,
                    ),
                )
                if cur.rowcount == 1:
                    inserted += 1
                elif self._upgrade_verdict(cur, ev, meta_json):
                    upgraded += 1
                else:
                    duplicates += 1
            con.commit()
        except sqlite3.Error as exc:
            try:
                con.rollback()
            except sqlite3.Error:
                pass
            if _is_locked_error(exc):
                raise StoreError("locked", f"target database is locked during insert: {exc}") from exc
            raise StoreError("sqlite_error", f"insert failed: {exc}") from exc
        finally:
            con.close()
        return {"inserted": inserted, "upgraded": upgraded, "duplicates": duplicates}

    @staticmethod
    def _upgrade_verdict(cur: sqlite3.Cursor, ev: dict[str, Any], meta_json: str) -> bool:
        """Give a stored verdictless review the verdict of a duplicate row."""
        if ev.get("event_kind") != "review_verdict" or ev.get("verdict") not in REAL_VERDICTS:
            return False
        cur.execute(
            """
            UPDATE learning_events SET
                verdict = ?,
                findings_total = ?,
                blocking_findings = ?,
                occurred_at = COALESCE(?, occurred_at),
                work_item_id = COALESCE(?, work_item_id),
                bead_id = COALESCE(?, bead_id),
                pr_ref = COALESCE(?, pr_ref),
                head_sha = COALESCE(?, head_sha),
                producer_model = COALESCE(?, producer_model),
                reviewer_model = COALESCE(?, reviewer_model),
                round_num = COALESCE(?, round_num),
                classification = ?,
                classification_reason = ?,
                meta_json = ?
            WHERE dedup_key = ?
              AND event_kind = 'review_verdict'
              AND (verdict IS NULL OR verdict = 'UNKNOWN')
              AND classification != 'excluded'
            """,
            (
                ev["verdict"],
                ev.get("findings_total"),
                ev.get("blocking_findings"),
                ev.get("occurred_at"),
                ev.get("work_item_id"),
                ev.get("bead_id"),
                ev.get("pr_ref"),
                ev.get("head_sha"),
                ev.get("producer_model"),
                ev.get("reviewer_model"),
                ev.get("round_num"),
                ev.get("classification") or "real",
                ev.get("classification_reason"),
                meta_json,
                ev["dedup_key"],
            ),
        )
        return cur.rowcount == 1

    def read_all_events(self) -> list[dict[str, Any]]:
        """Read all stored learning_events strictly read-only."""
        con = open_readonly(self.db_path, timeout=self.timeout)
        try:
            con.row_factory = sqlite3.Row
            cols = {r[1] for r in con.execute("PRAGMA table_info(learning_events)").fetchall()}
            cls_expr = (
                "classification, classification_reason"
                if "classification" in cols
                else "'real' AS classification, NULL AS classification_reason"
            )
            rows = con.execute(
                f"""
                SELECT dedup_key, event_kind, source_kind, source_id, occurred_at,
                       work_item_id, bead_id, pr_ref, head_sha,
                       producer_model, reviewer_model, verdict,
                       override_kind, defect_class, escaped_from,
                       findings_total, blocking_findings, round_num,
                       {cls_expr}, meta_json
                FROM learning_events
                ORDER BY COALESCE(occurred_at, ''), id
                """
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                try:
                    d["meta"] = json.loads(d.pop("meta_json") or "{}")
                except ValueError:
                    d["meta"] = {}
                out.append(d)
            return out
        except sqlite3.Error as exc:
            if _is_locked_error(exc):
                raise StoreError("locked", f"database is locked during read: {exc}") from exc
            raise StoreError("sqlite_error", f"read failed: {exc}") from exc
        finally:
            con.close()
