#!/usr/bin/env python3
"""collect_bead_close: did the bead a skill was working on get closed? (7aj8.3)

For each pending skill invocation, attribute it to the bead that was
``in_progress`` at invocation time, then score by that bead's eventual fate.

signal_kind: ``bead_close``
  - bead reached ``closed`` / ``resolved`` within 7d of the invocation → 1.0
  - bead ``deferred`` / rejected within 7d                            → 0.0
  - bead still open / in_progress (no terminal state yet)             → SKIP
    (write nothing; a later run re-evaluates once the bead resolves)

We read ``.beads/issues.jsonl`` DIRECTLY (one JSON object per line) — never the
``bd`` CLI. Beads carry no ``project`` field, so the project is the
``.beads/issues.jsonl`` *file* we read; we resolve it from the evidence row's
``project`` path, which the tool-time adapter and the audit log both record. Older
audit-log rows name no project, and nothing we record says reliably which one they
came from, so they stay pending: the selected project is never used in place of a
missing name.

═══ Matching heuristic (necessarily approximate — stays conservative) ═════════

Beads expose timestamps but NOT a full status-transition history, so we cannot
know with certainty which bead was in_progress at an arbitrary past instant. We
approximate the "active bead" as:

  the bead whose ``started_at`` is the LATEST started_at <= invocation_ts,
  among beads in this project, that ALSO had not terminated before the
  invocation (closed_at, if present, is after the invocation).

Rationale: ``started_at`` marks entry into in_progress; the most-recently-
started not-yet-closed bead is the best single guess for "what was being worked
on". We deliberately SKIP rather than guess when:

  - the row names no project, or names it through a symbolic link (pending),
  - no ``.beads/issues.jsonl`` is found for the project (pending),
  - no bead has ``started_at <= invocation_ts`` (nothing was active; pending),
  - two or more candidate beads share the same latest ``started_at`` within a
    tie window (ambiguous → skip), or
  - the attributed bead is still non-terminal at scan time (pending), or
  - it was not finished or deferred after the invocation, or the time is unknown
    (pending): an export that has not been refreshed must not score later calls.

Skipping is safe: pending rows are simply re-examined on the next run, when more
history is available. This trades coverage for precision on purpose — a wrong
attribution would poison the skill's score, whereas a skip costs nothing.

Usage:
  collect_bead_close.py [--db <path>] [--dry-run] [--limit N]
                        [--repo-root .] [--window-days 7] [--tie-window-s 60]
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import (  # noqa: E402
    Answer,
    ProjectRootError,
    SkillEvidence,
    collect_pending,
    log,
    pending_evidence,
    project_path,
    resolve_db_and_root,
)

SIGNAL_KIND = "bead_close"

CLOSED_STATES = {"closed", "resolved", "done", "completed"}
REJECTED_STATES = {"deferred", "rejected", "wontfix", "cancelled", "canceled"}


# ─── Bead model ──────────────────────────────────────────────────────────────


class Bead(NamedTuple):
    id: str
    status: str
    started_at: datetime | None
    closed_at: datetime | None
    updated_at: datetime | None


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    s = value.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def load_beads(beads_path: Path) -> list[Bead]:
    """Parse .beads/issues.jsonl into Bead rows. Missing file → empty list."""
    beads: list[Bead] = []
    if not beads_path.is_file():
        return beads
    with beads_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                bid = obj.get("id")
                status = obj.get("status")
                if not bid or not status:
                    continue
                beads.append(
                    Bead(
                        id=str(bid),
                        status=str(status),
                        started_at=_parse_ts(obj.get("started_at")),
                        closed_at=_parse_ts(obj.get("closed_at")),
                        updated_at=_parse_ts(obj.get("updated_at")),
                    )
                )
            except (ArithmeticError, AttributeError, RecursionError, ValueError):
                continue  # one unreadable line must not hide the others
    return beads


# ─── .beads path resolution ──────────────────────────────────────────────────


def resolve_beads_path(project: str) -> Path | None:
    """Find a project's .beads/issues.jsonl.

    ``project`` is a repo path string, and only that project's beads can answer
    for the row. Returns None, which leaves the row pending, when the file is missing, when it
    could belong to another project as well (see project_path), when the name is
    empty or not an absolute path (it would depend on the current directory), or
    when it leads through a symbolic link: the link may have pointed to another
    project at the time of the call.
    """
    root = Path(os.path.expanduser(project))
    if not root.is_absolute() or os.path.realpath(root) != str(root):
        return None
    try:
        path = project_path(root, ".beads/issues.jsonl")
    except ProjectRootError:
        return None
    return path if path.is_file() else None


# ─── Attribution heuristic ───────────────────────────────────────────────────


def attribute_bead(
    beads: list[Bead], invocation_ts: datetime, tie_window_s: int
) -> Bead | None:
    """Pick the bead in_progress at invocation_ts, or None if ambiguous/none.

    Candidate = started_at <= invocation_ts AND not already closed before then.
    Winner = the candidate with the LATEST started_at. If two candidates'
    started_at are within ``tie_window_s`` of each other, the attribution is
    ambiguous → return None (skip).
    """
    candidates = [
        b
        for b in beads
        if b.started_at is not None
        and b.started_at <= invocation_ts
        and (b.closed_at is None or b.closed_at > invocation_ts)
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda b: b.started_at, reverse=True)  # type: ignore[arg-type,return-value]
    winner = candidates[0]
    if len(candidates) > 1:
        runner_up = candidates[1]
        gap = (winner.started_at - runner_up.started_at).total_seconds()  # type: ignore[operator]
        if abs(gap) <= tie_window_s:
            return None  # ambiguous
    return winner


def score_bead(
    bead: Bead, invocation_ts: datetime, window_days: int
) -> tuple[float, float] | None:
    """Map a bead's fate to (value, raw_value), or None to SKIP (still pending).

    Terminal-within-window:
      closed/resolved → (1.0, 1.0); deferred/rejected → (0.0, 0.0).
    Non-terminal, or terminal at any other or unknown time → SKIP.
    """
    horizon = invocation_ts + timedelta(days=window_days)
    status = bead.status.lower()

    # Require the end to land inside the window after the invocation.
    ended = bead.closed_at or bead.updated_at
    if ended is None or not invocation_ts < ended <= horizon:
        return None
    if status in CLOSED_STATES:
        return (1.0, 1.0)
    if status in REJECTED_STATES:
        return (0.0, 0.0)
    # open / in_progress / blocked → no terminal state yet.
    return None


# ─── Collector ───────────────────────────────────────────────────────────────


def collect(
    conn: sqlite3.Connection,
    *,
    dry_run: bool,
    limit: int | None,
    window_days: int,
    tie_window_s: int,
) -> dict[str, int]:
    stats = {
        "pending": 0,
        "written": 0,
        "skipped_no_beads": 0,
        "skipped_no_match": 0,
        "skipped_unresolved": 0,
        "skipped_dup": 0,
        "skipped_error": 0,
    }
    pending = pending_evidence(conn, SIGNAL_KIND)
    stats["pending"] = len(pending)

    # Cache parsed beads per resolved file (many invocations share a project).
    beads_cache: dict[str, list[Bead]] = {}

    def find_answer(ev: SkillEvidence) -> Answer | str:
        beads_path = resolve_beads_path(ev.project)
        if beads_path is None:
            return "skipped_no_beads"
        key = str(beads_path)
        if key not in beads_cache:
            beads_cache[key] = load_beads(beads_path)
        beads = beads_cache[key]

        inv_ts = _parse_ts(ev.ts)
        if inv_ts is None:
            return "skipped_no_match"

        bead = attribute_bead(beads, inv_ts, tie_window_s)
        if bead is None:
            return "skipped_no_match"

        scored = score_bead(bead, inv_ts, window_days)
        if scored is None:
            return "skipped_unresolved"

        value, raw = scored
        return Answer(value, raw, json.dumps({"bead": bead.id, "bead_status": bead.status}))

    collect_pending(
        conn, SIGNAL_KIND, pending, find_answer, stats, dry_run=dry_run, limit=limit
    )
    return stats


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=None, help="Override interspect.db path")
    ap.add_argument("--dry-run", action="store_true", help="Project counts, no writes")
    ap.add_argument("--limit", type=int, default=None, help="Max signals to write")
    ap.add_argument("--repo-root", default=None)
    ap.add_argument("--window-days", type=int, default=7, help="Close window after invocation")
    ap.add_argument(
        "--tie-window-s",
        type=int,
        default=60,
        help="started_at gap (s) below which attribution is ambiguous → skip",
    )
    args = ap.parse_args()

    try:
        db_path, _ = resolve_db_and_root(args.db, args.repo_root)
    except ProjectRootError as exc:
        log(f"collect_bead_close: {exc}")
        return 1
    if not db_path.exists():
        log(f"collect_bead_close: DB not found at {db_path}")
        return 1

    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA busy_timeout=5000;")
    try:
        stats = collect(
            conn,
            dry_run=args.dry_run,
            limit=args.limit,
            window_days=args.window_days,
            tie_window_s=args.tie_window_s,
        )
        if not args.dry_run:
            conn.commit()
    finally:
        conn.close()

    log(
        f"collect_bead_close: pending={stats['pending']} written={stats['written']} "
        f"skipped_no_beads={stats['skipped_no_beads']} "
        f"skipped_no_match={stats['skipped_no_match']} "
        f"skipped_unresolved={stats['skipped_unresolved']} "
        f"skipped_error={stats['skipped_error']}"
        + ("  (dry-run)" if args.dry_run else "")
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
