#!/usr/bin/env python3
"""Shared helpers for skill-signal collectors.

Each collector under ``scripts/signals/`` reads *pending* skill evidence rows —
``evidence`` rows with ``source_kind='skill'`` whose matching
``(invocation_id, signal_kind)`` pair is not yet in ``skill_signals`` — and
writes one normalized ``[0,1]`` signal row (1.0 = good) per invocation. All
writes go through ``INSERT OR IGNORE`` on the
``UNIQUE(invocation_id, signal_kind)`` constraint so reruns are idempotent.

The invocation_id lives in ``evidence.source_event_id`` (set by
``ingest-skill-audit.py``); session_id / skill_name / ts / project come from the
evidence row directly. This module centralizes repo-root and DB discovery
(mirroring ``ingest-skill-audit.py`` and ``calibrate-audit.py``), the
pending-row query, and the idempotent signal writer so every collector behaves
identically.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

_SCRIPTS_DIR = str(Path(__file__).resolve().parents[1])
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)
from interspect_gate import eligible_sql
from project_root import ProjectRootError, default_db_path, project_path, resolve_project_root


# ─── Repo-root / DB discovery (shared project_root rule) ─────────────────────


def find_repo_root(start: Path | None = None) -> Path:
    return resolve_project_root(start)


def resolve_db_and_root(
    db_arg: str | None,
    repo_root_arg: str | None,
    *,
    need_root_with_db: bool = False,
) -> tuple[Path, Path | None]:
    """Resolve DB path and optional project root without CWD or ancestor .clavain fallback."""
    if db_arg:
        db_path = Path(os.path.expanduser(db_arg))
        repo_root: Path | None = None
        if repo_root_arg is not None:
            repo_root = resolve_project_root(repo_root_arg)
        elif need_root_with_db:
            try:
                repo_root = resolve_project_root()
            except ProjectRootError:
                repo_root = None
        return db_path, repo_root
    repo_root = resolve_project_root(repo_root_arg)
    return default_db_path(repo_root), repo_root


# ─── Pending skill evidence ──────────────────────────────────────────────────


class SkillEvidence(NamedTuple):
    """A skill invocation awaiting one specific signal_kind."""

    invocation_id: str
    session_id: str
    skill_name: str
    ts: str
    project: str  # path string ('' if unknown)


def pending_evidence(
    conn: sqlite3.Connection, signal_kind: str
) -> list[SkillEvidence]:
    """Return skill evidence rows lacking a ``signal_kind`` signal.

    A row is pending when it is a skill evidence row (``source_kind='skill'``,
    ``source_event_id`` populated) and no ``skill_signals`` row exists for that
    ``(invocation_id, signal_kind)`` pair. ``evidence.source`` holds the skill
    name; ``evidence.source_event_id`` holds the invocation_id.

    All of them, oldest first: a limit here would let rows that never get an
    answer hide the later ones. ``collect_pending`` applies the limit.
    """
    sql = (
        "SELECT e.source_event_id, e.session_id, e.source, e.ts, e.project "
        "FROM evidence e "
        "WHERE e.source_kind = 'skill' "
        f"  AND {eligible_sql('e')} "
        "  AND e.event = 'skill_invocation' "
        "  AND e.source_event_id IS NOT NULL "
        "  AND NOT EXISTS ("
        "    SELECT 1 FROM skill_signals s "
        "    WHERE s.invocation_id = e.source_event_id "
        "      AND s.signal_kind = ?"
        "  ) "
        "ORDER BY e.ts ASC, e.id ASC"
    )
    rows = conn.execute(sql, (signal_kind,)).fetchall()
    return [
        SkillEvidence(
            invocation_id=r[0],
            session_id=r[1],
            skill_name=r[2],
            ts=r[3],
            project=r[4] or "",
        )
        for r in rows
    ]


# ─── Idempotent signal writer ────────────────────────────────────────────────


def write_signal(
    conn: sqlite3.Connection,
    ev: SkillEvidence,
    signal_kind: str,
    value: float,
    *,
    raw_value: float | None = None,
    metadata: str | None = None,
) -> bool:
    """INSERT OR IGNORE one signal row. Returns True if a row was written.

    Idempotent via ``UNIQUE(invocation_id, signal_kind)``. ``observed_at`` is the
    invocation ts (so the signal sorts with the evidence, not wall-clock now).
    """
    cur = conn.execute(
        "INSERT OR IGNORE INTO skill_signals "
        "(skill_name, session_id, invocation_id, signal_kind, value, "
        " raw_value, observed_at, metadata) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            ev.skill_name,
            ev.session_id,
            ev.invocation_id,
            signal_kind,
            value,
            raw_value,
            ev.ts,
            metadata,
        ),
    )
    return bool(cur.rowcount and cur.rowcount > 0)


class Answer(NamedTuple):
    """The signal found for one invocation."""

    value: float
    raw: float | None = None
    metadata: str | None = None


def collect_pending(
    conn: sqlite3.Connection,
    signal_kind: str,
    pending: list[SkillEvidence],
    find_answer: Callable[[SkillEvidence], Answer | str],
    stats: dict[str, int],
    *,
    dry_run: bool,
    limit: int | None,
    duplicate: str = "skipped_dup",
) -> None:
    """Write the signal of each pending row that has an answer now.

    ``find_answer`` returns an ``Answer``, or the name of the ``stats`` counter
    that says why there is none. Such a row stays pending and does not count
    towards ``limit``, which bounds the signals written. A row whose data cannot
    be read counts as ``skipped_error`` and does not stop the rows after it. Each
    signal is saved at once, so a pass that is killed keeps what it found.
    """
    for ev in pending:
        if limit is not None and 0 <= limit <= stats["written"]:
            break
        try:
            answer = find_answer(ev)
        except (ArithmeticError, AttributeError, LookupError, OSError,
                RecursionError, TypeError, ValueError):
            answer = "skipped_error"
        if isinstance(answer, str):
            stats[answer] += 1
        elif dry_run:
            stats["written"] += 1
        elif write_signal(
            conn, ev, signal_kind, answer.value, raw_value=answer.raw, metadata=answer.metadata
        ):
            conn.commit()
            stats["written"] += 1
        else:
            stats[duplicate] += 1


# ─── Shared logging ──────────────────────────────────────────────────────────


def log(msg: str) -> None:
    print(msg, file=sys.stderr)
