"""The Python side of two rules: a project file is never reached through a link or a
second hard link, and an invocation without an answer never hides a later one."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
sys.path[:0] = [str(SCRIPTS), str(SCRIPTS / "signals")]

import _common  # noqa: E402
import collect_bead_close  # noqa: E402
import collect_tokens  # noqa: E402
from project_root import ProjectRootError, project_db, project_path  # noqa: E402

DB = ".clavain/interspect/interspect.db"


def _env(tmp_path: Path, project: Path) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("INTERSPECT_")}
    return env | {"HOME": str(home), "CLAUDE_PROJECT_DIR": str(project),
                  "PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"}


def _make_db(tmp_path: Path, project: Path) -> Path:
    project.mkdir(parents=True, exist_ok=True)
    subprocess.run(["bash", "-c", 'source "$0/hooks/lib-interspect.sh"; _interspect_ensure_db', str(ROOT)],
                   cwd=project, env=_env(tmp_path, project), check=True, capture_output=True)
    return project / DB


def _invoke(conn: sqlite3.Connection, number: int, ts: str, project: Path, session: str = "s") -> None:
    conn.execute(
        "INSERT INTO evidence (ts, session_id, seq, source, event, context, project, source_kind, source_event_id)"
        " VALUES (?, ?, ?, 'skill:x', 'skill_invocation', '{}', ?, 'skill', ?)",
        (ts, session, number, str(project), f"inv-{number}"))


# ─── Links ───────────────────────────────────────────────────────────────────

LINKS = {
    "folder": lambda p, o: (p / ".clavain/interspect").symlink_to(o / ".clavain/interspect"),
    "parent folder": lambda p, o: (p / ".clavain").rmdir() or (p / ".clavain").symlink_to(o / ".clavain"),
    "file": lambda p, o: (p / DB).parent.mkdir() or (p / DB).symlink_to(o / DB),
    "hard link": lambda p, o: (p / DB).parent.mkdir() or (p / DB).hardlink_to(o / DB),
    "dangling": lambda p, o: (p / DB).parent.mkdir() or (p / DB).symlink_to(o / "new.db"),
    "linked wal": lambda p, o: (p / DB).parent.mkdir() or (p / f"{DB}-wal").symlink_to(o / "wal"),
    "linked lock": lambda p, o: (p / DB).parent.mkdir() or (p / f"{DB}.collect.lock").symlink_to(o / DB),
    "file as folder": lambda p, o: (p / ".clavain/interspect").write_text("x"),
}


@pytest.fixture
def two_projects(tmp_path):
    other = tmp_path / "other"
    _make_db(tmp_path, other)
    project = tmp_path / "project"
    (project / ".clavain").mkdir(parents=True)
    return project, other


def _contents(folder: Path) -> dict[str, bytes]:
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


@pytest.mark.parametrize("link", LINKS)
def test_linked_project_database_is_refused(two_projects, link):
    project, other = two_projects
    LINKS[link](project, other)
    with pytest.raises(ProjectRootError, match=r"refused \.clavain/interspect"):
        project_db(project, DB)


COMMANDS = {
    "score-skills.py": [],
    "ingest-skill-audit.py": [],
    "infer-skill-goals.py": ["--mock"],
    "calibrate-audit.py": [],
    "signals/collect_error.py": [],
    "signals/collect_bead_close.py": [],
    "signals/collect_no_redirect.py": [],
    "signals/collect_tokens.py": [],
    "harness_write.py": ["write", "--kind", "memory", "--name", "n", "--content", "c",
                         "--evidence", "e", "--expected-outcome", "o"],
}


@pytest.mark.parametrize("script", COMMANDS)
@pytest.mark.parametrize("link", ["folder", "parent folder", "hard link"])
def test_scripts_refuse_linked_database(tmp_path, two_projects, script, link):
    project, other = two_projects
    LINKS[link](project, other)
    before = _contents(other)
    run = subprocess.run([sys.executable, str(SCRIPTS / script), *COMMANDS[script]], cwd=project,
                         env=_env(tmp_path, project), capture_output=True, text=True, timeout=60)
    assert run.returncode != 0
    assert "refused" in run.stderr and "Traceback" not in run.stderr
    assert _contents(other) == before


def test_alias_of_the_root_still_works(tmp_path, two_projects):
    _, other = two_projects
    alias = tmp_path / "alias"
    alias.symlink_to(other)
    assert project_db(alias, DB).samefile(other / DB)


@pytest.mark.parametrize("rel", ["", "/etc/x", "../other/x", "a/../../x", "a//b", "a/./b", "a\nb"])
def test_path_outside_the_project_is_refused(tmp_path, rel):
    with pytest.raises(ProjectRootError):
        project_path(tmp_path, rel)


# ─── Unanswered invocations ──────────────────────────────────────────────────

def _bead_project(tmp_path: Path, unanswered: int) -> tuple[Path, sqlite3.Connection]:
    project = tmp_path / "project"
    conn = sqlite3.connect(_make_db(tmp_path, project))
    (project / ".beads").mkdir()
    (project / ".beads/issues.jsonl").write_text(json.dumps({
        "id": "x-1", "status": "closed", "started_at": "2026-03-01T00:00:00Z",
        "updated_at": "2026-03-01T03:00:00Z", "closed_at": "2026-03-01T03:00:00Z"}) + "\n")
    for number in range(unanswered):
        _invoke(conn, number, "2026-01-01T00:00:00Z", project)
    _invoke(conn, unanswered, "2026-03-01T01:00:00Z", project)
    conn.commit()
    return project, conn


def _collect_beads(conn, project, limit):
    return collect_bead_close.collect(conn, project, dry_run=False, limit=limit, window_days=7, tie_window_s=60)


@pytest.mark.parametrize("unanswered,limit", [(200, 200), (205, 200), (450, 200), (30, 1), (0, 1), (30, None)])
def test_unanswered_rows_do_not_hide_a_later_one(tmp_path, unanswered, limit):
    project, conn = _bead_project(tmp_path, unanswered)
    stats = _collect_beads(conn, project, limit)
    assert stats["written"] == 1
    assert conn.execute("SELECT invocation_id FROM skill_signals").fetchall() == [(f"inv-{unanswered}",)]
    # The others stay pending, and may get an answer later.
    assert len(_common.pending_evidence(conn, "bead_close")) == unanswered


def _pending(tmp_path, count):
    project = tmp_path / "project"
    conn = sqlite3.connect(_make_db(tmp_path, project))
    for number in range(count):
        _invoke(conn, number, f"2026-01-01T00:00:0{number}Z", project)
    conn.commit()
    return conn, _common.pending_evidence(conn, "error")


def _stats():
    return dict.fromkeys(("written", "skipped", "skipped_dup", "skipped_error"), 0)


@pytest.mark.parametrize("limit,written", [(0, 0), (1, 1), (2, 2), (9, 4), (None, 4)])
def test_limit_counts_signals_written(tmp_path, limit, written):
    conn, pending = _pending(tmp_path, 5)
    stats = _stats()
    _common.collect_pending(
        conn, "error", pending, lambda ev: "skipped" if ev.invocation_id == "inv-0" else _common.Answer(1.0),
        stats, dry_run=False, limit=limit)
    assert stats["written"] == written


def test_unreadable_row_is_counted_and_passed(tmp_path):
    conn, pending = _pending(tmp_path, 3)
    stats = _stats()

    def find_answer(ev):
        if ev.invocation_id == "inv-0":
            raise ValueError("broken")
        return _common.Answer(1.0)

    _common.collect_pending(conn, "error", pending, find_answer, stats, dry_run=False, limit=None)
    assert (stats["written"], stats["skipped_error"]) == (2, 1)


def test_stopped_pass_keeps_its_signals(tmp_path):
    conn, pending = _pending(tmp_path, 3)

    def find_answer(ev):
        if ev.invocation_id == "inv-2":
            raise KeyboardInterrupt
        return _common.Answer(1.0)

    with pytest.raises(KeyboardInterrupt):
        _common.collect_pending(conn, "error", pending, find_answer, _stats(), dry_run=False, limit=None)
    conn.rollback()
    assert [ev.invocation_id for ev in _common.pending_evidence(conn, "error")] == ["inv-2"]


@pytest.mark.parametrize("unanswered", [0, 200])
@pytest.mark.parametrize("linked", [".beads", ".beads/issues.jsonl", "hard"])
def test_linked_beads_do_not_answer_for_the_project_that_links_to_them(tmp_path, unanswered, linked):
    other, conn = _bead_project(tmp_path, unanswered)
    mine = tmp_path / "mine"
    mine.mkdir()
    if linked == ".beads":
        (mine / linked).symlink_to(other / linked)
    else:
        (mine / ".beads").mkdir()
        link = os.link if linked == "hard" else os.symlink
        link(other / ".beads/issues.jsonl", mine / ".beads/issues.jsonl")
    _invoke(conn, unanswered + 1, "2026-03-01T01:00:00Z", mine)
    conn.commit()
    for _ in range(2):
        _collect_beads(conn, other, 200)
    stored = [row[0] for row in conn.execute("SELECT invocation_id FROM skill_signals")]
    # A hard link has no original, so neither name is trusted.
    assert stored == ([] if linked == "hard" else [f"inv-{unanswered}"])
    assert f"inv-{unanswered + 1}" in [ev.invocation_id for ev in _common.pending_evidence(conn, "bead_close")]


def _audit_projects(tmp_path, monkeypatch, *, shared, unanswered):
    """Projects x/same and y/same. Only y has beads. Each starts one session, and the
    common audit log holds one skill call from each, which names no project."""
    monkeypatch.delenv("INTERSPECT_PRIVATE_DB", raising=False)
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    calls = [("2026-01-01T00:00:00Z", f"old-{n}", "unknown") for n in range(unanswered)]
    calls += [("2026-03-01T01:00:00Z", f"from-{key}", f"session-{key}") for key in "xy"]
    (home / ".claude/audit.log").write_text("".join(
        json.dumps({"ts": ts, "tool": "Skill", "name": name, "session_id": session, "exit_code": 0}) + "\n"
        for ts, name, session in calls))
    if shared:
        (tmp_path / "private").mkdir(mode=0o700)
        monkeypatch.setenv("INTERSPECT_PRIVATE_DB", str(tmp_path / "private/interspect.db"))
    roots = {key: tmp_path / key / "same" for key in "xy"}
    for key, root in roots.items():
        root.mkdir(parents=True)
        env = _env(tmp_path, root) | {"HOME": str(home)}
        if shared:
            env["INTERSPECT_PRIVATE_DB"] = os.environ["INTERSPECT_PRIVATE_DB"]
        db = tmp_path / "private/interspect.db" if shared else root / DB
        for command in (
            ["bash", "-c", 'source "$0/hooks/lib-interspect.sh"; _interspect_ensure_db; '
             'name=$(_interspect_project_name); sqlite3 "$_INTERSPECT_DB" "INSERT OR IGNORE INTO sessions '
             "(session_id, start_ts, project) VALUES ('$1', '2026-03-01T00:30:00Z', '$name')\"",
             str(ROOT), f"session-{key}"],
            [sys.executable, str(ROOT / "scripts/ingest-skill-audit.py"), "--db", str(db)],
        ):
            subprocess.run(command, cwd=root, env=env, check=True, capture_output=True)
    (roots["y"] / ".beads").mkdir()
    (roots["y"] / ".beads/issues.jsonl").write_text(json.dumps({
        "id": "y-only", "status": "closed", "started_at": "2026-03-01T00:00:00Z",
        "updated_at": "2026-03-01T03:00:00Z", "closed_at": "2026-03-01T03:00:00Z"}) + "\n")
    return roots


def _answered(conn):
    return [row[0] for row in conn.execute(
        "SELECT e.source FROM skill_signals s JOIN evidence e ON e.source_event_id = s.invocation_id"
        " WHERE s.signal_kind = 'bead_close'")]


@pytest.mark.parametrize("unanswered", [0, 200])
def test_audit_row_is_answered_only_by_the_project_of_its_session(tmp_path, monkeypatch, unanswered):
    roots = _audit_projects(tmp_path, monkeypatch, shared=False, unanswered=unanswered)
    for key, expected in (("y", ["from-y"]), ("x", [])):
        conn = sqlite3.connect(roots[key] / DB)
        assert conn.execute("SELECT count(*) FROM evidence WHERE project = ''").fetchone()[0] == unanswered + 2
        for _ in range(2):
            _collect_beads(conn, roots[key], 200)
        assert _answered(conn) == expected
        # Another project's root proves nothing about this database's sessions.
        _collect_beads(conn, roots["y" if key == "x" else "x"], 200)
        _collect_beads(conn, None, 200)
        assert _answered(conn) == expected


@pytest.mark.parametrize("unanswered", [0, 200])
def test_audit_rows_in_a_shared_database_stay_pending(tmp_path, monkeypatch, unanswered):
    roots = _audit_projects(tmp_path, monkeypatch, shared=True, unanswered=unanswered)
    conn = sqlite3.connect(tmp_path / "private/interspect.db")
    assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 2
    for root in (*roots.values(), *roots.values()):
        _collect_beads(conn, root, 200)
    assert _answered(conn) == []
    assert len(_common.pending_evidence(conn, "bead_close")) == unanswered + 2


def test_broken_bead_lines_do_not_hide_the_others(tmp_path):
    project, conn = _bead_project(tmp_path, 0)
    beads = project / ".beads/issues.jsonl"
    beads.write_text('[]\n{"id": 1\n{"id":"x-2","status":"closed","started_at":5}\nnull\n' + beads.read_text())
    assert _collect_beads(conn, project, 200)["written"] == 1


def test_token_rows_without_a_session_do_not_hide_a_later_one(tmp_path, monkeypatch):
    project = tmp_path / "project"
    conn = sqlite3.connect(_make_db(tmp_path, project))
    sessions = []
    store = tmp_path / "transcripts" / "-workspace"
    store.mkdir(parents=True)
    for number in range(6):
        path = store / f"session-{number}.jsonl"
        path.write_text(json.dumps({"type": "assistant", "message": {
            "id": f"m{number}", "usage": {"input_tokens": 10 + number, "output_tokens": 5}}}) + "\n")
        sessions.append({"source_path": str(path), "started_at": 1_772_000_000_000})
    for number in range(205):
        _invoke(conn, number, "2026-01-01T00:00:00Z", project, session="gone")
    _invoke(conn, 205, "2026-03-01T00:00:00Z", project, session="session-0")
    conn.commit()
    monkeypatch.setattr(collect_tokens, "cass_available", lambda: True)
    monkeypatch.setattr(collect_tokens, "cass_timeline", lambda days: sessions)
    stats = collect_tokens.collect(conn, dry_run=False, limit=200, window_days=30, min_cohort=3)
    assert (stats["written"], stats["skipped_no_session_tokens"]) == (1, 205)
