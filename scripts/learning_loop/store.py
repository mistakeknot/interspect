"""SQLite storage layer and deterministic reconciliation for the learning loop.

Guarantees:
- Never writes into the current working directory (CWD) by default or fallback.
- Rejects relative database paths, bare temp roots (/tmp, /var/tmp, /dev/shm, /),
  and any output overlapping an input or another output (including symlinks, hard links,
  and SQLite -wal/-shm/-journal sidecars).
- Read-only opens always use `file:...?mode=ro` with explicit timeout + query_only=ON.
- Schema check and v1->v3 migration run atomically inside one BEGIN IMMEDIATE transaction;
  legacy v1 rows are classified conservatively (never promoted to 'real' without evidence).
- Idempotent, order-independent reconciliation of review events, merges, producer runs,
  and malformed-record counters.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import sqlite3
import tempfile
import time
from typing import Any
from urllib.parse import quote

from .classify import FilterConfig, RowClassifier
from .normalize import is_repo_qualified

DEFAULT_TIMEOUT = 5.0
SCHEMA_VERSION = 3
REAL_VERDICTS = ("PASS", "PASS_WITH_NOTES", "BLOCK")

_FORBIDDEN_ROOTS = frozenset({
    "/",
    "/tmp",
    "/var/tmp",
    "/private/tmp",
    "/private/var/tmp",
    "/dev/shm",
})

_SQLITE_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")

_SOURCE_PRECEDENCE = {
    "clavain_review_receipt": 1,
    "intercore_routing_decision": 2,
    "clavain_dispatch_receipt": 3,
    "t3_delegate": 4,
    "intercore_review_event": 5,
    "merge_ruling": 6,
    "manual": 7,
}

_STICKY_EXCLUDED_REASONS = frozenset({
    "non_receipt_sidecar",
    "synthetic_repo",
    "fixture_model",
    "synthetic_bead",
    "temp_workdir",
    "synthetic_t3_title",
})

_CREATE_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS learning_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS learning_events (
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
    classification TEXT NOT NULL DEFAULT 'unclassified' CHECK(classification IN ('real', 'excluded', 'unclassified')),
    classification_reason TEXT,
    meta_json TEXT NOT NULL DEFAULT '{}',
    recorded_at TEXT NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS learning_merges (
    merge_key TEXT PRIMARY KEY,
    ruling_id TEXT,
    repo TEXT,
    pr_ref TEXT,
    bead_id TEXT,
    head_sha TEXT,
    producer_model TEXT,
    reviewer_model TEXT,
    occurred_at TEXT,
    classification TEXT NOT NULL DEFAULT 'real' CHECK(classification IN ('real', 'excluded', 'unclassified')),
    classification_reason TEXT,
    meta_json TEXT NOT NULL DEFAULT '{}',
    recorded_at TEXT NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS learning_producer_runs (
    run_key TEXT PRIMARY KEY,
    source_kind TEXT NOT NULL,
    work_item_id TEXT NOT NULL,
    pr_ref TEXT,
    bead_id TEXT,
    head_sha TEXT,
    producer_model TEXT,
    started_at TEXT,
    completed_at TEXT,
    classification TEXT NOT NULL DEFAULT 'real' CHECK(classification IN ('real', 'excluded', 'unclassified')),
    recorded_at TEXT NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS learning_malformed (
    malformed_key TEXT PRIMARY KEY,
    source_kind TEXT NOT NULL,
    reason TEXT NOT NULL,
    recorded_at TEXT NOT NULL
)""",
)

_INDEX_STATEMENTS = (
    "CREATE INDEX IF NOT EXISTS idx_le_kind ON learning_events(event_kind)",
    "CREATE INDEX IF NOT EXISTS idx_le_class ON learning_events(classification)",
    "CREATE INDEX IF NOT EXISTS idx_le_producer ON learning_events(producer_model)",
    "CREATE INDEX IF NOT EXISTS idx_le_reviewer ON learning_events(reviewer_model)",
    "CREATE INDEX IF NOT EXISTS idx_le_work_item ON learning_events(work_item_id)",
    "CREATE INDEX IF NOT EXISTS idx_le_head_sha ON learning_events(head_sha)",
    "CREATE INDEX IF NOT EXISTS idx_lm_producer ON learning_merges(producer_model)",
    "CREATE INDEX IF NOT EXISTS idx_lm_reviewer ON learning_merges(reviewer_model)",
    "CREATE INDEX IF NOT EXISTS idx_lpr_work_item ON learning_producer_runs(work_item_id)",
)

# Kept exported for tests that build schema variants directly.
SCHEMA_SQL = ";\n".join(stmt.strip() for stmt in _CREATE_STATEMENTS) + ";\n"
INDEX_SQL = ";\n".join(_INDEX_STATEMENTS) + ";\n"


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


def _is_relative_to(path: pathlib.Path, parent: pathlib.Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _safe_resolve(path: pathlib.Path) -> pathlib.Path:
    try:
        return path.resolve(strict=False)
    except OSError as exc:
        raise StoreError("invalid_path", f"cannot resolve path {path}: {exc}") from exc


def _expand_path_family(path: pathlib.Path, kind: str) -> set[pathlib.Path]:
    """Return resolved and parent-resolved paths (plus SQLite sidecars when kind=='sqlite')."""
    lex_parent = _safe_resolve(path.parent)
    lex = lex_parent / path.name
    res = _safe_resolve(path)
    bases = {lex, res}
    expanded: set[pathlib.Path] = set(bases)
    if kind == "sqlite":
        for base in bases:
            for suffix in _SQLITE_SIDECAR_SUFFIXES:
                side = pathlib.Path(f"{base}{suffix}")
                expanded.add(side)
                expanded.add(_safe_resolve(side))
    return expanded


def _collect_inodes(paths: set[pathlib.Path]) -> set[tuple[int, int]]:
    inodes: set[tuple[int, int]] = set()
    for p in paths:
        for fn in (os.stat, os.lstat):
            try:
                st = fn(p)
            except OSError:
                continue
            inodes.add((st.st_dev, st.st_ino))
    return inodes


def validate_no_io_overlap(
    inputs: list[tuple[str, pathlib.Path, str]],
    outputs: list[tuple[str, pathlib.Path, str]],
) -> None:
    """Refuse any output aliasing any input or another output before opening for writing.

    Checks resolved paths, symlinks, hard links (same device+inode), directory containment
    (for directory inputs such as --reviews-dir), and SQLite -wal/-shm/-journal companions.
    """
    out_expanded: list[tuple[str, pathlib.Path, set[pathlib.Path], set[tuple[int, int]]]] = []
    for out_lbl, out_p, out_kind in outputs:
        if out_p.exists() and out_p.is_dir():
            raise StoreError("io_overlap", f"output {out_lbl} points to an existing directory: {out_p}")
        op_set = _expand_path_family(out_p, out_kind)
        oi_set = _collect_inodes(op_set)
        out_expanded.append((out_lbl, out_p, op_set, oi_set))

    # 1. Output vs Output
    for i in range(len(out_expanded)):
        lbl_a, p_a, paths_a, inodes_a = out_expanded[i]
        for j in range(i + 1, len(out_expanded)):
            lbl_b, p_b, paths_b, inodes_b = out_expanded[j]
            if (paths_a & paths_b) or (inodes_a & inodes_b):
                raise StoreError(
                    "io_overlap",
                    f"output {lbl_a} ({p_a}) overlaps output {lbl_b} ({p_b})",
                )

    # 2. Output vs Input
    for in_lbl, in_p, in_kind in inputs:
        if in_kind == "dir":
            in_dir_res = _safe_resolve(in_p)
            in_dir_lex = _safe_resolve(in_p.parent) / in_p.name
            for out_lbl, out_p, out_paths, out_inodes in out_expanded:
                for op in out_paths:
                    if (
                        op == in_dir_res
                        or op == in_dir_lex
                        or _is_relative_to(op, in_dir_res)
                        or _is_relative_to(op, in_dir_lex)
                    ):
                        raise StoreError(
                            "io_overlap",
                            f"output {out_lbl} ({out_p}) overlaps input directory {in_lbl} ({in_p})",
                        )
                if out_inodes and in_p.exists() and in_p.is_dir():
                    try:
                        dir_st = os.stat(in_p)
                        if (dir_st.st_dev, dir_st.st_ino) in out_inodes:
                            raise StoreError(
                                "io_overlap",
                                f"output {out_lbl} ({out_p}) aliases input directory {in_lbl} ({in_p})",
                            )
                        for entry in in_p.rglob("*"):
                            try:
                                est = os.stat(entry)
                            except OSError:
                                continue
                            if (est.st_dev, est.st_ino) in out_inodes:
                                raise StoreError(
                                    "io_overlap",
                                    f"output {out_lbl} ({out_p}) shares file with input {in_lbl} ({entry})",
                                )
                    except OSError:
                        pass
        else:
            in_paths = _expand_path_family(in_p, in_kind)
            in_inodes = _collect_inodes(in_paths)
            for out_lbl, out_p, out_paths, out_inodes in out_expanded:
                if (out_paths & in_paths) or (out_inodes & in_inodes):
                    raise StoreError(
                        "io_overlap",
                        f"output {out_lbl} ({out_p}) overlaps input {in_lbl} ({in_p})",
                    )


def validate_output_file_path(raw: str) -> pathlib.Path:
    """Validate an explicit report output file path (--out) without opening it."""
    if not isinstance(raw, str) or not raw.strip():
        raise StoreError("invalid_out_path", "--out must be a non-empty absolute file path")
    if any(ord(c) < 32 or ord(c) == 127 for c in raw):
        raise StoreError("invalid_out_path", "--out path contains control characters")
    if raw.endswith("/"):
        raise StoreError("invalid_out_path", f"--out must name a file, not a directory: {raw}")
    p = pathlib.Path(raw)
    if not p.is_absolute() or not p.name:
        raise StoreError("invalid_out_path", f"--out must be an absolute file path: {raw}")
    if p.exists() and p.is_dir():
        raise StoreError("invalid_out_path", f"--out points to an existing directory: {raw}")
    return p


def atomic_write_text(path: pathlib.Path, text: str) -> None:
    """Write text to a sibling temporary file, fsync, and atomically rename into place."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_name = fh.name
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
        tmp_name = None
    except OSError as exc:
        raise StoreError("write_error", f"cannot write output {path}: {exc}") from exc
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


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

    if path.exists() and path.is_dir():
        raise StoreError("invalid_db_path", f"database path is a directory: {raw}")

    resolved_parent = _safe_resolve(path.parent)
    parent_str = str(resolved_parent)
    if parent_str in _FORBIDDEN_ROOTS:
        raise StoreError("forbidden_path", f"refusing database directly in shared root: {parent_str}")

    # Refuse direct /tmp/.clavain/..., /var/tmp/.clavain/..., /private/tmp/.clavain/..., /dev/shm/.clavain/...
    parts = resolved_parent.parts
    if len(parts) >= 3 and f"/{parts[1]}" == "/tmp" and parts[2] == ".clavain":
        raise StoreError("forbidden_path", f"refusing .clavain state under shared temp root: {path}")
    if len(parts) >= 4 and f"/{parts[1]}/{parts[2]}" in {"/var/tmp", "/private/tmp", "/dev/shm"} and parts[3] == ".clavain":
        raise StoreError("forbidden_path", f"refusing .clavain state under shared temp root: {path}")

    if forbid_cwd:
        try:
            cwd = pathlib.Path.cwd()
        except OSError:
            cwd = None
        if cwd is not None:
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

    # Also refuse deeper .clavain paths under shared temp roots when outside CWD.
    if len(parts) >= 3 and f"/{parts[1]}" in {"/tmp", "/dev"} and ".clavain" in parts[2:]:
        raise StoreError("forbidden_path", f"refusing .clavain state under shared temp root: {path}")
    if len(parts) >= 4 and f"/{parts[1]}/{parts[2]}" in {"/var/tmp", "/private/tmp"} and ".clavain" in parts[3:]:
        raise StoreError("forbidden_path", f"refusing .clavain state under shared temp root: {path}")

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
        con.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return con
    except sqlite3.Error as exc:
        if _is_locked_error(exc):
            raise StoreError("locked", f"database is locked: {p}: {exc}") from exc
        raise StoreError("sqlite_error", f"cannot open read-only database {p}: {exc}") from exc


# --- Commutative, order-independent event & provenance reconciliation ---

def _sorted_unique(items: Any) -> list[str]:
    out: set[str] = set()
    if isinstance(items, (list, tuple, set)):
        for x in items:
            if isinstance(x, str) and x.strip():
                out.add(x.strip())
    elif isinstance(items, str) and items.strip():
        out.add(items.strip())
    return sorted(out)


def _merge_tier_map(a: dict[str, list[str]], b: dict[str, list[str]], tiers: tuple[str, ...]) -> dict[str, list[str]]:
    merged: dict[str, list[str]] = {}
    for tier in tiers:
        vals = sorted(set(a.get(tier) or ()) | set(b.get(tier) or ()))
        if vals:
            merged[tier] = vals
    return merged


def _select_from_tiers(cands: dict[str, list[str]], tiers: tuple[str, ...]) -> str | None:
    for tier in tiers:
        vals = _sorted_unique(cands.get(tier))
        if vals:
            return vals[0] if len(vals) == 1 else None
    return None


def _select_pr_ref(refs: list[str]) -> str | None:
    vals = _sorted_unique(refs)
    if not vals:
        return None
    full = [r for r in vals if is_repo_qualified(r) and "/" in r.split("#", 1)[0]]
    if full:
        return full[0] if len(full) == 1 else None
    short = [r for r in vals if is_repo_qualified(r)]
    if short:
        return short[0] if len(short) == 1 else None
    return vals[0] if len(vals) == 1 else None


def _pick_work_item_id(pr_ref: str | None, bead_id: str | None) -> str | None:
    return pr_ref if is_repo_qualified(pr_ref) else bead_id


def _merge_optional_int_set(a: Any, b: Any) -> tuple[list[int], int | None]:
    vals: set[int] = set()
    for src in (a, b):
        if isinstance(src, list):
            for x in src:
                if isinstance(x, int) and not isinstance(x, bool):
                    vals.add(x)
        elif isinstance(src, int) and not isinstance(src, bool):
            vals.add(src)
    s = sorted(vals)
    return s, (s[0] if len(s) == 1 else None)


_REVIEWER_TIERS = ("executed", "dispatched", "selected")


def _int_set(raw: Any) -> list[int]:
    return sorted({x for x in raw if isinstance(x, int) and not isinstance(x, bool)}) if isinstance(raw, list) else []


def _attempt_bucket_key(attempt_id: str | None, verdict_values: list[str]) -> str:
    """Name the bucket for one observation.

    Observations with no attempt ID cannot be linked to each other, so a verdict-bearing one
    must never adopt the reviewer of a verdictless one: they get separate buckets.
    """
    if attempt_id:
        return f"id:{attempt_id}"
    return "unlinked:verdict" if verdict_values else "unlinked:none"


def _normalize_attempt(raw: dict[str, Any]) -> dict[str, Any]:
    cands = raw.get("reviewer_candidates") if isinstance(raw.get("reviewer_candidates"), dict) else {}
    return {
        "verdict_values": _sorted_unique(raw.get("verdict_values")),
        "reviewer_candidates": {k: _sorted_unique(v) for k, v in cands.items() if _sorted_unique(v)},
        "findings_totals": _int_set(raw.get("findings_totals")),
        "blocking_findings_vals": _int_set(raw.get("blocking_findings_vals")),
        "occurred_at": raw.get("occurred_at"),
        "verdict_at": raw.get("verdict_at"),
        "duration_seconds": raw.get("duration_seconds"),
        "total_tokens": raw.get("total_tokens"),
        "usage_status": raw.get("usage_status"),
        "has_usage_telemetry": bool(raw.get("has_usage_telemetry")),
    }


def _latest(*stamps: Any) -> str | None:
    vals = [s for s in stamps if isinstance(s, str) and s]
    return max(vals) if vals else None


def _union_attempts(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Combine observations by set union, min or max only, so grouping and order cannot matter."""
    out = _normalize_attempt({})
    for it in items:
        dur_s, tot_tok, u_stat, has_u = _merge_telemetry(out, it)
        out = {
            "verdict_values": sorted(set(out["verdict_values"]) | set(it["verdict_values"])),
            "reviewer_candidates": _merge_tier_map(out["reviewer_candidates"], it["reviewer_candidates"], _REVIEWER_TIERS),
            "findings_totals": sorted(set(out["findings_totals"]) | set(it["findings_totals"])),
            "blocking_findings_vals": sorted(set(out["blocking_findings_vals"]) | set(it["blocking_findings_vals"])),
            "occurred_at": _latest(out["occurred_at"], it["occurred_at"]),
            "verdict_at": _latest(out["verdict_at"], it["verdict_at"]),
            "duration_seconds": dur_s,
            "total_tokens": tot_tok,
            "usage_status": u_stat,
            "has_usage_telemetry": has_u,
        }
    return out


def merge_name_candidates(entry: dict[str, Any], field: str) -> list[str]:
    """Every distinct name ever recorded for a merge's producer_model or reviewer_model."""
    meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
    return sorted(set(_sorted_unique(meta.get(f"{field}_candidates"))) | set(_sorted_unique(entry.get(field))))


def combine_merges(prev: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """Combine two rows for one merge key. Disagreeing names stay unknown however often one repeats."""
    out = dict(prev)
    meta = dict(prev["meta"]) if isinstance(prev.get("meta"), dict) else {}
    for field in ("producer_model", "reviewer_model"):
        names = sorted(set(merge_name_candidates(prev, field)) | set(merge_name_candidates(new, field)))
        out[field] = names[0] if len(names) == 1 else None
        if len(names) > 1:
            meta[f"{field}_candidates"] = names
    out["meta"] = meta
    excluded = [m for m in (prev, new) if m.get("classification") == "excluded"]
    if excluded:
        out["classification"] = "excluded"
        reasons = _sorted_unique([m.get("classification_reason") for m in excluded])
        out["classification_reason"] = reasons[0] if reasons else None
    return out


def _extract_prov(ev: dict[str, Any]) -> dict[str, Any]:
    """Extract or synthesize normalized provenance metadata for deterministic merging."""
    meta = ev.get("meta") if isinstance(ev.get("meta"), dict) else {}
    raw_p = meta.get("_prov") if isinstance(meta.get("_prov"), dict) else None
    if raw_p is not None:
        p = dict(raw_p)
    else:
        p = {}

    verdict = ev.get("verdict")
    verdict_vals = _sorted_unique(p.get("verdict_values"))
    if not verdict_vals and verdict in REAL_VERDICTS:
        verdict_vals = [verdict]

    rev_cands = p.get("reviewer_candidates")
    if not isinstance(rev_cands, dict):
        rev_cands = {}
        if ev.get("reviewer_model"):
            rev_cands["executed"] = [str(ev["reviewer_model"])]

    prod_cands = p.get("producer_candidates")
    if not isinstance(prod_cands, dict):
        prod_cands = {}
        if ev.get("producer_model"):
            prod_cands["explicit"] = [str(ev["producer_model"])]

    pr_refs = _sorted_unique(p.get("pr_refs") if "pr_refs" in p else ([ev["pr_ref"]] if ev.get("pr_ref") else []))
    beads_attr = _sorted_unique(p.get("beads_attr") if "beads_attr" in p else ([ev["bead_id"]] if ev.get("bead_id") else []))
    head_shas = _sorted_unique(p.get("head_shas") if "head_shas" in p else ([ev["head_sha"]] if ev.get("head_sha") else []))
    round_nums = p.get("round_nums")
    if not isinstance(round_nums, list):
        rn = ev.get("round_num")
        round_nums = [rn] if isinstance(rn, int) and not isinstance(rn, bool) else []

    ft_vals = p.get("findings_totals")
    if not isinstance(ft_vals, list):
        ft = ev.get("findings_total")
        ft_vals = [ft] if isinstance(ft, int) and not isinstance(ft, bool) else []
    bf_vals = p.get("blocking_findings_vals")
    if not isinstance(bf_vals, list):
        bf = ev.get("blocking_findings")
        bf_vals = [bf] if isinstance(bf, int) and not isinstance(bf, bool) else []

    repos = _sorted_unique(p.get("repos"))
    for pr in pr_refs:
        if is_repo_qualified(pr):
            r = pr.split("#", 1)[0].strip()
            if r and r not in repos:
                repos = sorted(set(repos) | {r})

    beads = _sorted_unique(p.get("beads"))
    if beads_attr:
        beads = sorted(set(beads) | set(beads_attr))

    raw_models = _sorted_unique(p.get("raw_models"))
    for m in (ev.get("producer_model"), ev.get("reviewer_model")):
        if isinstance(m, str) and m.strip() and m.strip() not in raw_models:
            raw_models = sorted(set(raw_models) | {m.strip()})

    sticky_excluded = _sorted_unique(p.get("sticky_excluded"))
    if ev.get("classification") == "excluded":
        rsn = ev.get("classification_reason")
        if isinstance(rsn, str) and rsn in _STICKY_EXCLUDED_REASONS and rsn not in sticky_excluded:
            sticky_excluded = sorted(set(sticky_excluded) | {rsn})

    has_temp_workdir = bool(p.get("has_temp_workdir")) or (
        ev.get("classification") == "excluded" and ev.get("classification_reason") == "temp_workdir"
    )
    non_receipt_sidecar = bool(p.get("non_receipt_sidecar")) or (
        ev.get("classification") == "excluded" and ev.get("classification_reason") == "non_receipt_sidecar"
    )
    legacy_unverified = bool(p.get("legacy_unverified")) or (
        ev.get("classification") == "unclassified" and ev.get("classification_reason") == "legacy_unverified"
    )

    attempt_id = p.get("attempt_id") or meta.get("attempt_id")
    if not isinstance(attempt_id, str) or not attempt_id.strip():
        attempt_id = None
    else:
        attempt_id = attempt_id.strip()

    raw_attempts = p.get("attempts")
    if isinstance(raw_attempts, dict) and raw_attempts:
        attempts = {str(k): _normalize_attempt(v) for k, v in raw_attempts.items() if isinstance(v, dict)}
    else:
        occurred_at = ev.get("occurred_at")
        attempts = {
            _attempt_bucket_key(attempt_id, verdict_vals): _normalize_attempt({
                "verdict_values": verdict_vals,
                "reviewer_candidates": rev_cands,
                "findings_totals": ft_vals,
                "blocking_findings_vals": bf_vals,
                "occurred_at": occurred_at,
                "verdict_at": occurred_at if verdict_vals else None,
                "duration_seconds": p.get("duration_seconds"),
                "total_tokens": p.get("total_tokens"),
                "usage_status": p.get("usage_status"),
                "has_usage_telemetry": p.get("has_usage_telemetry"),
            })
        }

    return {
        "attempts": attempts,
        "verdict_values": verdict_vals,
        "attempt_id": attempt_id,
        "reviewer_candidates": {k: _sorted_unique(v) for k, v in rev_cands.items() if _sorted_unique(v)},
        "producer_candidates": {k: _sorted_unique(v) for k, v in prod_cands.items() if _sorted_unique(v)},
        "pr_refs": pr_refs,
        "beads_attr": beads_attr,
        "head_shas": head_shas,
        "round_nums": sorted({x for x in round_nums if isinstance(x, int) and not isinstance(x, bool)}),
        "findings_totals": sorted({x for x in ft_vals if isinstance(x, int) and not isinstance(x, bool)}),
        "blocking_findings_vals": sorted({x for x in bf_vals if isinstance(x, int) and not isinstance(x, bool)}),
        "repos": repos,
        "beads": beads,
        "raw_models": raw_models,
        "has_temp_workdir": has_temp_workdir,
        "non_receipt_sidecar": non_receipt_sidecar,
        "has_synthetic_t3_title": bool(p.get("has_synthetic_t3_title")),
        "has_ambiguous_t3_title": bool(p.get("has_ambiguous_t3_title")),
        "sticky_excluded": sticky_excluded,
        "legacy_unverified": legacy_unverified,
        "duration_seconds": p.get("duration_seconds"),
        "total_tokens": p.get("total_tokens"),
        "usage_status": p.get("usage_status"),
        "has_usage_telemetry": bool(p.get("has_usage_telemetry")),
    }


def _merge_telemetry(pa: dict[str, Any], pb: dict[str, Any]) -> tuple[float | None, int | None, str | None, bool]:
    """Commutatively combine usage/duration telemetry across observations of one attempt."""
    durs = [x for x in (pa.get("duration_seconds"), pb.get("duration_seconds")) if isinstance(x, (int, float))]
    duration_seconds = min(durs) if durs else None

    toks = [x for x in (pa.get("total_tokens"), pb.get("total_tokens")) if isinstance(x, int) and not isinstance(x, bool)]
    total_tokens = max(toks) if toks else None

    statuses = {s for s in (pa.get("usage_status"), pb.get("usage_status")) if isinstance(s, str) and s}
    if "complete" in statuses:
        usage_status = "complete"
    elif "partial" in statuses:
        usage_status = "partial"
    elif "unavailable" in statuses:
        usage_status = "unavailable"
    elif statuses:
        usage_status = sorted(statuses)[0]
    else:
        usage_status = None

    has_usage = bool(pa.get("has_usage_telemetry") or pb.get("has_usage_telemetry"))
    return duration_seconds, total_tokens, usage_status, has_usage


def _pick_source_identity(a: dict[str, Any], b: dict[str, Any]) -> tuple[str, str]:
    ka = (
        _SOURCE_PRECEDENCE.get(str(a.get("source_kind") or ""), 99),
        str(a.get("source_kind") or ""),
        str(a.get("source_id") or ""),
    )
    kb = (
        _SOURCE_PRECEDENCE.get(str(b.get("source_kind") or ""), 99),
        str(b.get("source_kind") or ""),
        str(b.get("source_id") or ""),
    )
    chosen = a if ka <= kb else b
    return str(chosen.get("source_kind") or ""), str(chosen.get("source_id") or "")


def reconcile_review_events(
    a: dict[str, Any],
    b: dict[str, Any],
    classifier: RowClassifier | None = None,
) -> dict[str, Any]:
    """Commutatively reconcile two review_verdict observations with the same logical dedup_key.

    Every observation is kept per attempt in ``_prov["attempts"]`` and the row is derived from that
    whole map, so any number of observations gives the same verdict, reviewer, findings and time
    in any order:
    - A verdict-bearing attempt replaces a verdictless (e.g. timed-out) attempt's reviewer,
      verdict, and findings without keeping the failed attempt's reviewer.
    - Two conflicting real verdicts yield verdict='UNKNOWN' (never arbitrarily picking PASS).
    - Executed reviewer identity beats dispatched, which beats selected; ties at the top
      tier yield None (unknown).
    - Synthetic/temp provenance dominates across any import order.
    """
    clf = classifier or RowClassifier()
    pa = _extract_prov(a)
    pb = _extract_prov(b)

    attempts = {
        key: _union_attempts([p["attempts"][key] for p in (pa, pb) if key in p["attempts"]])
        for key in sorted(set(pa["attempts"]) | set(pb["attempts"]))
    }
    vs = sorted({v for att in attempts.values() for v in att["verdict_values"]})
    verdict = vs[0] if len(vs) == 1 else "UNKNOWN"

    # Attempt-scoped attributes (reviewer, findings, occurred_at, telemetry) come from the
    # verdict-bearing attempts, or, when none has a verdict, from the latest linked attempt.
    everything = _union_attempts(list(attempts.values()))
    if vs:
        source_keys = [k for k, att in attempts.items() if att["verdict_values"]]
    else:
        linked = [k for k in attempts if k.startswith("id:")]
        latest = max(linked, key=lambda k: (attempts[k]["occurred_at"] or "", k), default=None)
        source_keys = [k for k in attempts if k == latest or not k.startswith("id:")]
    chosen = _union_attempts([attempts[k] for k in source_keys])

    rev_cands = chosen["reviewer_candidates"]
    dur_s, tot_tok, u_stat, has_u = (
        chosen["duration_seconds"], chosen["total_tokens"], chosen["usage_status"], chosen["has_usage_telemetry"],
    )
    findings_src = chosen if vs else everything
    ft_vals = findings_src["findings_totals"] if len(vs) <= 1 else []
    bf_vals = findings_src["blocking_findings_vals"] if len(vs) <= 1 else []
    findings_total = ft_vals[0] if len(ft_vals) == 1 else None
    blocking_findings = bf_vals[0] if len(bf_vals) == 1 else None
    occurred_at = (chosen["verdict_at"] if vs else None) or everything["occurred_at"]
    linked_sources = [k[len("id:"):] for k in source_keys if k.startswith("id:")]
    winning_attempt_id = max(linked_sources) if linked_sources and len(vs) <= 1 else None

    reviewer_model = _select_from_tiers(rev_cands, _REVIEWER_TIERS)

    # Dispatch-level shared fields
    prod_cands = _merge_tier_map(pa["producer_candidates"], pb["producer_candidates"], ("executed", "explicit", "selected"))
    producer_model = _select_from_tiers(prod_cands, ("executed", "explicit", "selected"))

    pr_refs = sorted(set(pa["pr_refs"]) | set(pb["pr_refs"]))
    pr_ref = _select_pr_ref(pr_refs)

    beads_attr = sorted(set(pa["beads_attr"]) | set(pb["beads_attr"]))
    bead_id = beads_attr[0] if len(beads_attr) == 1 else None

    head_shas = sorted(set(pa["head_shas"]) | set(pb["head_shas"]))
    head_sha = head_shas[0] if len(head_shas) == 1 else None

    round_nums, round_num = _merge_optional_int_set(pa["round_nums"], pb["round_nums"])
    work_item_id = _pick_work_item_id(pr_ref, bead_id)

    # Provenance union & classification
    repos = sorted(set(pa["repos"]) | set(pb["repos"]))
    beads = sorted(set(pa["beads"]) | set(pb["beads"]))
    raw_models = sorted(set(pa["raw_models"]) | set(pb["raw_models"]))
    has_temp_workdir = bool(pa["has_temp_workdir"] or pb["has_temp_workdir"])
    non_receipt_sidecar = bool(pa["non_receipt_sidecar"] or pb["non_receipt_sidecar"])
    has_syn_title = bool(pa["has_synthetic_t3_title"] or pb["has_synthetic_t3_title"])
    has_amb_title = bool(pa["has_ambiguous_t3_title"] or pb["has_ambiguous_t3_title"])
    sticky_excluded = sorted(set(pa["sticky_excluded"]) | set(pb["sticky_excluded"]))
    legacy_unverified = bool(pa["legacy_unverified"] and pb["legacy_unverified"])

    source_kind, source_id = _pick_source_identity(a, b)

    cls, cls_reason = clf.classify(
        source_kind=source_kind,
        pr_ref=pr_ref,
        bead_id=bead_id,
        producer_model=producer_model,
        reviewer_model=reviewer_model,
        extra_repos=repos,
        extra_beads=beads,
        extra_models=raw_models,
        has_temp_workdir=has_temp_workdir,
        non_receipt_sidecar=non_receipt_sidecar,
        has_synthetic_t3_title=has_syn_title,
        has_ambiguous_t3_title=has_amb_title,
        verdict=verdict,
        duration_seconds=dur_s,
        total_tokens=tot_tok,
        usage_status=u_stat,
        has_usage_telemetry=has_u,
    )
    if cls != "excluded" and sticky_excluded:
        cls, cls_reason = "excluded", sticky_excluded[0]
    elif cls == "real" and legacy_unverified:
        cls, cls_reason = "unclassified", "legacy_unverified"

    merged_prov = {
        "attempts": attempts,
        "verdict_values": vs,
        "attempt_id": winning_attempt_id,
        "reviewer_candidates": rev_cands,
        "producer_candidates": prod_cands,
        "pr_refs": pr_refs,
        "beads_attr": beads_attr,
        "head_shas": head_shas,
        "round_nums": round_nums,
        "findings_totals": ft_vals,
        "blocking_findings_vals": bf_vals,
        "repos": repos,
        "beads": beads,
        "raw_models": raw_models,
        "has_temp_workdir": has_temp_workdir,
        "non_receipt_sidecar": non_receipt_sidecar,
        "has_synthetic_t3_title": has_syn_title,
        "has_ambiguous_t3_title": has_amb_title,
        "sticky_excluded": sorted(set(sticky_excluded) | ({cls_reason} if cls == "excluded" and cls_reason in _STICKY_EXCLUDED_REASONS else set())),
        "legacy_unverified": legacy_unverified,
        "duration_seconds": dur_s,
        "total_tokens": tot_tok,
        "usage_status": u_stat,
        "has_usage_telemetry": has_u,
    }

    # Merge non-internal meta keys deterministically (higher-precedence source wins on ties).
    meta_a = a.get("meta") if isinstance(a.get("meta"), dict) else {}
    meta_b = b.get("meta") if isinstance(b.get("meta"), dict) else {}
    primary_meta, secondary_meta = (
        (meta_a, meta_b)
        if (_SOURCE_PRECEDENCE.get(str(a.get("source_kind") or ""), 99), str(a.get("source_id") or ""))
        <= (_SOURCE_PRECEDENCE.get(str(b.get("source_kind") or ""), 99), str(b.get("source_id") or ""))
        else (meta_b, meta_a)
    )
    merged_meta: dict[str, Any] = {}
    for src_m in (secondary_meta, primary_meta):
        for k, v in src_m.items():
            if k == "_prov":
                continue
            if v is not None or k not in merged_meta:
                merged_meta[k] = v
    if len(vs) > 1:
        merged_meta["verdict_conflict"] = vs
    else:
        merged_meta.pop("verdict_conflict", None)
    if winning_attempt_id:
        merged_meta["attempt_id"] = winning_attempt_id
    else:
        merged_meta.pop("attempt_id", None)
    merged_meta["_prov"] = merged_prov

    return {
        "dedup_key": a["dedup_key"],
        "event_kind": "review_verdict",
        "source_kind": source_kind,
        "source_id": source_id,
        "occurred_at": occurred_at,
        "work_item_id": work_item_id,
        "bead_id": bead_id,
        "pr_ref": pr_ref,
        "head_sha": head_sha,
        "producer_model": producer_model,
        "reviewer_model": reviewer_model,
        "verdict": verdict,
        "override_kind": None,
        "defect_class": None,
        "escaped_from": None,
        "findings_total": findings_total,
        "blocking_findings": blocking_findings,
        "round_num": round_num,
        "classification": cls,
        "classification_reason": cls_reason,
        "meta": merged_meta,
    }


def _classify_legacy_v1_row(
    row_dict: dict[str, Any],
    classifier: RowClassifier,
) -> tuple[str, str]:
    """Conservatively classify a legacy v1 row lacking provenance: excluded or unclassified."""
    cls, reason = classifier.classify(
        source_kind=str(row_dict.get("source_kind") or "legacy"),
        pr_ref=row_dict.get("pr_ref"),
        bead_id=row_dict.get("bead_id"),
        producer_model=row_dict.get("producer_model"),
        reviewer_model=row_dict.get("reviewer_model"),
        verdict=row_dict.get("verdict"),
    )
    if cls == "excluded":
        return "excluded", reason or "legacy_synthetic"
    return "unclassified", "legacy_unverified"


def _event_signature(ev: dict[str, Any]) -> tuple[Any, ...]:
    meta_json = json.dumps(ev.get("meta") if isinstance(ev.get("meta"), dict) else {}, sort_keys=True, separators=(",", ":"))
    return (
        ev.get("source_kind"),
        ev.get("source_id"),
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
        ev.get("classification"),
        ev.get("classification_reason"),
        meta_json,
    )


class LearningLoopStore:
    """SQLite store for deduplicated review verdicts, agent overrides, merges, and rework metadata."""

    def __init__(self, db_path: pathlib.Path, *, timeout: float = DEFAULT_TIMEOUT):
        self.db_path = pathlib.Path(db_path)
        self.timeout = float(timeout)

    def _connect_rw(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.timeout
        busy_ms = max(1, int(self.timeout * 1000))
        try:
            con = sqlite3.connect(str(self.db_path), timeout=self.timeout, isolation_level=None)
            con.execute(f"PRAGMA busy_timeout = {busy_ms}")
            while True:
                try:
                    row = con.execute("PRAGMA journal_mode").fetchone()
                    if not row or str(row[0]).lower() != "wal":
                        con.execute("PRAGMA journal_mode = WAL")
                    con.execute("PRAGMA synchronous = NORMAL")
                    break
                except sqlite3.Error as exc:
                    if _is_locked_error(exc) and time.monotonic() < deadline:
                        time.sleep(0.01)
                        continue
                    con.close()
                    raise
            return con
        except sqlite3.Error as exc:
            if _is_locked_error(exc):
                raise StoreError("locked", f"target database is locked: {self.db_path}: {exc}") from exc
            raise StoreError("sqlite_error", f"cannot open target database {self.db_path}: {exc}") from exc

    def _begin_immediate(self, con: sqlite3.Connection) -> None:
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                con.execute("BEGIN IMMEDIATE")
                return
            except sqlite3.Error as exc:
                if _is_locked_error(exc) and time.monotonic() < deadline:
                    time.sleep(0.01)
                    continue
                raise

    def _ensure_schema_in_tx(self, con: sqlite3.Connection) -> None:
        """Create tables/indexes and migrate v1 DBs inside the caller's BEGIN IMMEDIATE tx."""
        for stmt in _CREATE_STATEMENTS:
            con.execute(stmt)

        cols = {r[1] for r in con.execute("PRAGMA table_info(learning_events)").fetchall()}
        migrated_v1 = False
        if "classification" not in cols:
            con.execute(
                "ALTER TABLE learning_events ADD COLUMN classification TEXT NOT NULL DEFAULT 'unclassified'"
            )
            migrated_v1 = True
        if "classification_reason" not in cols:
            con.execute("ALTER TABLE learning_events ADD COLUMN classification_reason TEXT")

        if migrated_v1:
            clf = RowClassifier()
            legacy_rows = con.execute(
                """
                SELECT id, source_kind, pr_ref, bead_id, producer_model, reviewer_model, verdict, meta_json
                FROM learning_events
                """
            ).fetchall()
            for row_id, src_kind, pr_ref, bead_id, prod, rev, verdict, meta_json in legacy_rows:
                cls, reason = _classify_legacy_v1_row(
                    {
                        "source_kind": src_kind,
                        "pr_ref": pr_ref,
                        "bead_id": bead_id,
                        "producer_model": prod,
                        "reviewer_model": rev,
                        "verdict": verdict,
                    },
                    clf,
                )
                try:
                    meta = json.loads(meta_json or "{}")
                    if not isinstance(meta, dict):
                        meta = {}
                except ValueError:
                    meta = {}
                if cls == "unclassified":
                    prov = meta.get("_prov") if isinstance(meta.get("_prov"), dict) else {}
                    prov["legacy_unverified"] = True
                    meta["_prov"] = prov
                new_meta_json = json.dumps(meta, sort_keys=True, separators=(",", ":"))
                con.execute(
                    """
                    UPDATE learning_events
                    SET classification = ?, classification_reason = ?, meta_json = ?
                    WHERE id = ?
                    """,
                    (cls, reason, new_meta_json, row_id),
                )

        for stmt in _INDEX_STATEMENTS:
            con.execute(stmt)

        con.execute(
            "INSERT OR REPLACE INTO learning_meta(key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )

    def ensure_schema(self) -> None:
        """Atomically inspect and migrate schema inside one BEGIN IMMEDIATE transaction."""
        con = self._connect_rw()
        try:
            self._begin_immediate(con)
            self._ensure_schema_in_tx(con)
            con.execute("COMMIT")
        except sqlite3.Error as exc:
            if con.in_transaction:
                try:
                    con.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            if _is_locked_error(exc):
                raise StoreError("locked", f"target database is locked during migration: {exc}") from exc
            raise StoreError("sqlite_error", f"schema init failed: {exc}") from exc
        finally:
            con.close()

    def ingest_bundle(
        self,
        events: list[dict[str, Any]],
        *,
        merges: dict[str, dict[str, Any]] | None = None,
        producer_runs: list[dict[str, Any]] | None = None,
        malformed: list[dict[str, Any]] | None = None,
        filter_config: FilterConfig | None = None,
    ) -> dict[str, int]:
        """Atomically migrate (if needed) and persist events, merges, producer runs, and malformed markers."""
        clf = RowClassifier(filter_config)
        now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        inserted = 0
        upgraded = 0
        duplicates = 0
        merges_inserted = 0
        merges_updated = 0
        producer_runs_inserted = 0
        malformed_inserted = 0

        con = self._connect_rw()
        try:
            con.row_factory = sqlite3.Row
            self._begin_immediate(con)
            self._ensure_schema_in_tx(con)
            cur = con.cursor()

            for ev in events:
                cls = ev.get("classification") or "unclassified"
                cls_reason = ev.get("classification_reason")
                if not ev.get("classification") and not cls_reason:
                    cls_reason = "missing_classification"
                ev_norm = dict(ev)
                ev_norm["classification"] = cls
                ev_norm["classification_reason"] = cls_reason
                if ev_norm.get("event_kind") == "review_verdict":
                    # Canonicalize _prov on first insert too so subsequent merges are symmetric.
                    ev_norm = reconcile_review_events(ev_norm, ev_norm, clf)

                meta = ev_norm.get("meta")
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
                        ev_norm["dedup_key"],
                        ev_norm["event_kind"],
                        ev_norm["source_kind"],
                        ev_norm["source_id"],
                        ev_norm.get("occurred_at"),
                        ev_norm.get("work_item_id"),
                        ev_norm.get("bead_id"),
                        ev_norm.get("pr_ref"),
                        ev_norm.get("head_sha"),
                        ev_norm.get("producer_model"),
                        ev_norm.get("reviewer_model"),
                        ev_norm.get("verdict"),
                        ev_norm.get("override_kind"),
                        ev_norm.get("defect_class"),
                        ev_norm.get("escaped_from"),
                        ev_norm.get("findings_total"),
                        ev_norm.get("blocking_findings"),
                        ev_norm.get("round_num"),
                        ev_norm["classification"],
                        ev_norm.get("classification_reason"),
                        meta_json,
                        now_iso,
                    ),
                )
                if cur.rowcount == 1:
                    inserted += 1
                    continue

                if ev_norm.get("event_kind") == "review_verdict":
                    existing_row = cur.execute(
                        """
                        SELECT dedup_key, event_kind, source_kind, source_id, occurred_at,
                               work_item_id, bead_id, pr_ref, head_sha,
                               producer_model, reviewer_model, verdict,
                               override_kind, defect_class, escaped_from,
                               findings_total, blocking_findings, round_num,
                               classification, classification_reason, meta_json
                        FROM learning_events
                        WHERE dedup_key = ?
                        """,
                        (ev_norm["dedup_key"],),
                    ).fetchone()
                    if existing_row is not None and existing_row["event_kind"] == "review_verdict":
                        ex_dict = dict(existing_row)
                        try:
                            ex_dict["meta"] = json.loads(ex_dict.pop("meta_json") or "{}")
                        except ValueError:
                            ex_dict["meta"] = {}
                        merged = reconcile_review_events(ex_dict, ev_norm, clf)
                        if _event_signature(merged) != _event_signature(ex_dict):
                            m_meta_json = json.dumps(merged.get("meta") or {}, sort_keys=True, separators=(",", ":"))
                            cur.execute(
                                """
                                UPDATE learning_events SET
                                    source_kind = ?,
                                    source_id = ?,
                                    occurred_at = ?,
                                    work_item_id = ?,
                                    bead_id = ?,
                                    pr_ref = ?,
                                    head_sha = ?,
                                    producer_model = ?,
                                    reviewer_model = ?,
                                    verdict = ?,
                                    findings_total = ?,
                                    blocking_findings = ?,
                                    round_num = ?,
                                    classification = ?,
                                    classification_reason = ?,
                                    meta_json = ?
                                WHERE dedup_key = ?
                                """,
                                (
                                    merged["source_kind"],
                                    merged["source_id"],
                                    merged.get("occurred_at"),
                                    merged.get("work_item_id"),
                                    merged.get("bead_id"),
                                    merged.get("pr_ref"),
                                    merged.get("head_sha"),
                                    merged.get("producer_model"),
                                    merged.get("reviewer_model"),
                                    merged.get("verdict"),
                                    merged.get("findings_total"),
                                    merged.get("blocking_findings"),
                                    merged.get("round_num"),
                                    merged["classification"],
                                    merged.get("classification_reason"),
                                    m_meta_json,
                                    merged["dedup_key"],
                                ),
                            )
                            upgraded += 1
                            continue
                duplicates += 1

            for mkey, minfo in sorted((merges or {}).items()):
                m_meta_json = json.dumps(minfo.get("meta") if isinstance(minfo.get("meta"), dict) else {}, sort_keys=True, separators=(",", ":"))
                cur.execute(
                    """
                    INSERT OR IGNORE INTO learning_merges (
                        merge_key, ruling_id, repo, pr_ref, bead_id, head_sha,
                        producer_model, reviewer_model, occurred_at,
                        classification, classification_reason, meta_json, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        mkey,
                        minfo.get("ruling_id"),
                        minfo.get("repo"),
                        minfo.get("pr_ref"),
                        minfo.get("bead_id"),
                        minfo.get("head_sha"),
                        minfo.get("producer_model"),
                        minfo.get("reviewer_model"),
                        minfo.get("occurred_at"),
                        minfo.get("classification") or "real",
                        minfo.get("classification_reason"),
                        m_meta_json,
                        now_iso,
                    ),
                )
                if cur.rowcount == 1:
                    merges_inserted += 1
                else:
                    ex_m = cur.execute(
                        "SELECT * FROM learning_merges WHERE merge_key = ?",
                        (mkey,),
                    ).fetchone()
                    if ex_m is not None:
                        ex_dict = dict(ex_m)
                        try:
                            ex_dict["meta"] = json.loads(ex_dict.pop("meta_json") or "{}")
                        except ValueError:
                            ex_dict["meta"] = {}
                        combined = combine_merges(ex_dict, minfo)
                        if combined != ex_dict:
                            cur.execute(
                                """
                                UPDATE learning_merges
                                SET classification = ?, classification_reason = ?,
                                    producer_model = ?, reviewer_model = ?, meta_json = ?
                                WHERE merge_key = ?
                                """,
                                (
                                    combined["classification"],
                                    combined["classification_reason"],
                                    combined["producer_model"],
                                    combined["reviewer_model"],
                                    json.dumps(combined["meta"], sort_keys=True, separators=(",", ":")),
                                    mkey,
                                ),
                            )
                            merges_updated += 1

            for run in (producer_runs or ()):
                cur.execute(
                    """
                    INSERT OR IGNORE INTO learning_producer_runs (
                        run_key, source_kind, work_item_id, pr_ref, bead_id, head_sha,
                        producer_model, started_at, completed_at, classification, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run["run_key"],
                        run.get("source_kind") or "t3_delegate",
                        run["work_item_id"],
                        run.get("pr_ref"),
                        run.get("bead_id"),
                        run.get("head_sha"),
                        run.get("producer_model"),
                        run.get("started_at"),
                        run.get("completed_at"),
                        run.get("classification") or "real",
                        now_iso,
                    ),
                )
                if cur.rowcount == 1:
                    producer_runs_inserted += 1

            for mf in (malformed or ()):
                cur.execute(
                    """
                    INSERT OR IGNORE INTO learning_malformed (
                        malformed_key, source_kind, reason, recorded_at
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (
                        mf["malformed_key"],
                        mf["source_kind"],
                        mf["reason"],
                        now_iso,
                    ),
                )
                if cur.rowcount == 1:
                    malformed_inserted += 1

            con.execute("COMMIT")
        except sqlite3.Error as exc:
            if con.in_transaction:
                try:
                    con.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            if _is_locked_error(exc):
                raise StoreError("locked", f"target database is locked during insert: {exc}") from exc
            raise StoreError("sqlite_error", f"insert failed: {exc}") from exc
        finally:
            con.close()

        return {
            "inserted": inserted,
            "upgraded": upgraded,
            "duplicates": duplicates,
            "merges_inserted": merges_inserted,
            "merges_updated": merges_updated,
            "producer_runs_inserted": producer_runs_inserted,
            "malformed_inserted": malformed_inserted,
        }

    def insert_events(
        self,
        events: list[dict[str, Any]],
        *,
        filter_config: FilterConfig | None = None,
    ) -> dict[str, int]:
        """Idempotently insert and reconcile a batch of normalized events.

        Returns {'inserted': int, 'upgraded': int, 'duplicates': int}.
        """
        counts = self.ingest_bundle(events, filter_config=filter_config)
        return {
            "inserted": counts["inserted"],
            "upgraded": counts["upgraded"],
            "duplicates": counts["duplicates"],
        }

    def read_bundle(
        self,
    ) -> tuple[
        list[dict[str, Any]],
        dict[str, dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
    ]:
        """Read all stored events, merges, producer runs, and malformed markers strictly read-only."""
        con = open_readonly(self.db_path, timeout=self.timeout)
        try:
            con.row_factory = sqlite3.Row
            tables = {
                r[0]
                for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "learning_events" not in tables:
                raise StoreError("missing_table", f"missing learning_events table in {self.db_path}")

            cols = {r[1] for r in con.execute("PRAGMA table_info(learning_events)").fetchall()}
            has_cls = "classification" in cols
            cls_expr = (
                "classification, classification_reason"
                if has_cls
                else "NULL AS classification, NULL AS classification_reason"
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
                ORDER BY COALESCE(occurred_at, ''), dedup_key, id
                """
            ).fetchall()
            clf = RowClassifier() if not has_cls else None
            events: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                try:
                    d["meta"] = json.loads(d.pop("meta_json") or "{}")
                except ValueError:
                    d["meta"] = {}
                if not has_cls and clf is not None:
                    d["classification"], d["classification_reason"] = _classify_legacy_v1_row(d, clf)
                elif not d.get("classification"):
                    d["classification"] = "unclassified"
                    d["classification_reason"] = d.get("classification_reason") or "missing_classification"
                events.append(d)

            merges: dict[str, dict[str, Any]] = {}
            if "learning_merges" in tables:
                for r in con.execute(
                    """
                    SELECT merge_key, ruling_id, repo, pr_ref, bead_id, head_sha,
                           producer_model, reviewer_model, occurred_at,
                           classification, classification_reason, meta_json
                    FROM learning_merges
                    ORDER BY merge_key
                    """
                ).fetchall():
                    md = dict(r)
                    mkey = md.pop("merge_key")
                    try:
                        md["meta"] = json.loads(md.pop("meta_json") or "{}")
                    except ValueError:
                        md["meta"] = {}
                    merges[mkey] = md

            producer_runs: list[dict[str, Any]] = []
            if "learning_producer_runs" in tables:
                for r in con.execute(
                    """
                    SELECT run_key, source_kind, work_item_id, pr_ref, bead_id, head_sha,
                           producer_model, started_at, completed_at, classification
                    FROM learning_producer_runs
                    ORDER BY COALESCE(completed_at, started_at, ''), run_key
                    """
                ).fetchall():
                    producer_runs.append(dict(r))

            malformed: list[dict[str, Any]] = []
            if "learning_malformed" in tables:
                for r in con.execute(
                    """
                    SELECT malformed_key, source_kind, reason
                    FROM learning_malformed
                    ORDER BY malformed_key
                    """
                ).fetchall():
                    malformed.append(dict(r))

            return events, merges, producer_runs, malformed
        except sqlite3.Error as exc:
            if _is_locked_error(exc):
                raise StoreError("locked", f"database is locked during read: {exc}") from exc
            raise StoreError("sqlite_error", f"read failed: {exc}") from exc
        finally:
            con.close()

    def read_all_events(self) -> list[dict[str, Any]]:
        """Read all stored learning_events strictly read-only."""
        events, _merges, _runs, _malformed = self.read_bundle()
        return events
