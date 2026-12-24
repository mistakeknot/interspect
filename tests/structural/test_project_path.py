"""The Python side of two rules: a project file is never reached through a link or a
second hard link, and an invocation without an answer never hides a later one."""

from __future__ import annotations

import importlib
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
ingest = importlib.import_module("ingest-skill-audit")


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


def _collect_beads(conn, limit):
    return collect_bead_close.collect(conn, dry_run=False, limit=limit, window_days=7, tie_window_s=60)


@pytest.mark.parametrize("unanswered,limit", [(200, 200), (205, 200), (450, 200), (30, 1), (0, 1), (30, None)])
def test_unanswered_rows_do_not_hide_a_later_one(tmp_path, unanswered, limit):
    project, conn = _bead_project(tmp_path, unanswered)
    stats = _collect_beads(conn, limit)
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
        _collect_beads(conn, 200)
    stored = [row[0] for row in conn.execute("SELECT invocation_id FROM skill_signals")]
    # A hard link has no original, so neither name is trusted.
    assert stored == ([] if linked == "hard" else [f"inv-{unanswered}"])
    assert f"inv-{unanswered + 1}" in [ev.invocation_id for ev in _common.pending_evidence(conn, "bead_close")]


@pytest.mark.parametrize("unanswered", [0, 200])
@pytest.mark.parametrize("storage", ["own", "private", "other project's own"])
def test_audit_rows_get_no_beads_because_they_name_no_project(tmp_path, storage, unanswered):
    """Projects x/same and y/same each start a session and make one skill call. Only y
    has beads. The audit log names no project, so no way of selecting a project may
    answer either call. A call that does name y is still answered."""
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    calls = [("2026-01-01T00:00:00Z", f"old-{n}", "unknown") for n in range(unanswered)]
    calls += [("2026-03-01T01:00:00Z", f"from-{key}", f"session-{key}") for key in "xy"]
    (home / ".claude/audit.log").write_text("".join(
        json.dumps({"ts": ts, "tool": "Skill", "name": name, "session_id": session, "exit_code": 0}) + "\n"
        for ts, name, session in calls))
    roots = {key: tmp_path / key / "same" for key in "xy"}
    dbs = {key: root / DB for key, root in roots.items()}
    for root in roots.values():
        root.mkdir(parents=True)
    if storage == "private":
        dbs = dict.fromkeys("xy", tmp_path / "private/interspect.db")
    elif storage == "other project's own":
        dbs["x"] = dbs["y"]
    envs = {}
    for key, root in roots.items():
        envs[key] = {k: v for k, v in _env(tmp_path, root).items() if k != "INTERSPECT_PRIVATE_DB"} | {"HOME": str(home)}
        if dbs[key] != root / DB:
            dbs[key].parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            dbs[key].parent.chmod(0o700)
            envs[key]["INTERSPECT_PRIVATE_DB"] = str(dbs[key])
    for key, root in roots.items():
        for command in (
            ["bash", "-c", 'source "$0/hooks/lib-interspect.sh"; _interspect_ensure_db; '
             'name=$(_interspect_project_name); sqlite3 "$_INTERSPECT_DB" "INSERT OR IGNORE INTO sessions '
             "(session_id, start_ts, project) VALUES ('$1', '2026-03-01T00:30:00Z', '$name')\"",
             str(ROOT), f"session-{key}"],
            [sys.executable, str(ROOT / "scripts/ingest-skill-audit.py"), "--db", str(dbs[key])],
        ):
            subprocess.run(command, cwd=root, env=envs[key], check=True, capture_output=True)
    (roots["y"] / ".beads").mkdir()
    (roots["y"] / ".beads/issues.jsonl").write_text(json.dumps({
        "id": "y-only", "status": "closed", "started_at": "2026-03-01T00:00:00Z",
        "updated_at": "2026-03-01T03:00:00Z", "closed_at": "2026-03-01T03:00:00Z"}) + "\n")
    for db in set(dbs.values()):
        conn = sqlite3.connect(db)
        assert conn.execute("SELECT count(*) FROM evidence WHERE project = ''").fetchone()[0] == unanswered + 2
        _invoke(conn, "named", "2026-03-01T01:00:00Z", roots["y"])
        conn.commit()
        for key, root in roots.items():
            selections = [["--db", str(db)], ["--db", str(db), "--repo-root", str(root)]]
            if db == root / DB:
                selections.append([])  # without --db the script reads the project's own database
            for select in selections:
                subprocess.run([sys.executable, str(ROOT / "scripts/signals/collect_bead_close.py"), *select],
                               cwd=root, env=envs[key], check=True, capture_output=True)
        answered = conn.execute("SELECT invocation_id FROM skill_signals WHERE signal_kind = 'bead_close'").fetchall()
        assert answered == [("inv-named",)]
        assert len(_common.pending_evidence(conn, "bead_close")) == unanswered + 2


def test_audit_rows_are_answered_from_the_project_they_name(tmp_path):
    """Both calls go into one database; only y has beads, so only y's call is answered."""
    y, conn = _bead_project(tmp_path, 0)
    conn.execute("DELETE FROM evidence")
    conn.commit()
    x = tmp_path / "x" / y.name
    x.mkdir(parents=True)
    row = {"ts": "2026-03-01T01:00:00Z", "tool": "Skill", "session_id": "s", "exit_code": 0}
    names = {"in-x": str(x), "in-y": str(y), "none": None, "empty": "", "relative": y.name,
             "home": "~/" + y.name, "number": 5, "lone surrogate": f"{y}\ud800", "two lines": f"{y}\n", "not ascii": f"{y}\ufffd"}
    log = tmp_path / "audit.log"
    log.write_text("".join(json.dumps(row | {"name": name, "project": project}) + "\n"
                           for name, project in names.items()) + json.dumps(row | {"name": "old"}) + "\n")
    env = _env(tmp_path, x)
    db = conn.execute("PRAGMA database_list").fetchone()[2]
    for script, args in (("ingest-skill-audit.py", ["--source", str(log), "--format", "audit"]),
                         ("signals/collect_bead_close.py", [])):
        subprocess.run([sys.executable, str(ROOT / "scripts" / script), "--db", db, *args],
                       cwd=x, env=env, check=True, capture_output=True)
    stored = dict(conn.execute("SELECT source, project FROM evidence"))
    assert stored == dict.fromkeys([*names, "old"], "") | {"in-x": str(x), "in-y": str(y)}
    assert conn.execute("SELECT skill_name FROM skill_signals WHERE signal_kind = 'bead_close'").fetchall() == [("in-y",)]


def test_a_project_named_through_a_link_stays_unanswered(tmp_path):
    """The link may have pointed to another project when the call was made."""
    project, conn = _bead_project(tmp_path, 0)
    alias = tmp_path / "current"
    alias.symlink_to(project)
    names = {"root": alias, "parent": tmp_path / "up" / project.name, "direct": project}
    (tmp_path / "up").symlink_to(project.parent)
    assert {k: collect_bead_close.resolve_beads_path(str(p)) is not None for k, p in names.items()} == {
        "root": False, "parent": False, "direct": True}


def test_invalid_bytes_in_the_log_do_not_name_another_project(tmp_path):
    line = b'{"ts":"2026-03-01T01:00:00Z","tool":"Skill","name":"a:b","session_id":"s","project":"/app-\xff"}\n'
    (tmp_path / "audit.log").write_bytes(line)
    text = (tmp_path / "audit.log").read_text(encoding="utf-8", errors="replace")
    assert next(ingest.parse_audit(iter([text]))).project is None


def test_naming_the_project_does_not_change_an_audit_rows_id(tmp_path):
    row = {"ts": "2026-03-01T01:00:00Z", "tool": "Skill", "name": "a:b", "session_id": "s"}
    ids = [next(ingest.parse_audit(iter([json.dumps(r)]))).invocation_id for r in (row, row | {"project": "/p"})]
    assert ids[0] == ids[1]


@pytest.mark.parametrize("status,ended,answered", [
    ("deferred", "2026-02-01T00:00:00Z", 0), ("closed", None, 0), ("deferred", None, 0),
    ("deferred", "2026-03-01T02:00:00+01:00", 0), ("closed", "2026-03-01T02:00:00+01:00", 0),
    ("deferred", "2026-03-02T00:00:00Z", 1), ("closed", "2026-03-02T00:00:00Z", 1),
    ("closed", "2026-03-20T00:00:00Z", 0)])
def test_a_bead_must_end_after_the_call_to_answer_for_it(tmp_path, status, ended, answered):
    """An export that is no longer refreshed must not score every later call."""
    project, conn = _bead_project(tmp_path, 0)
    (project / ".beads/issues.jsonl").write_text(json.dumps(
        {"id": "x-1", "status": status, "started_at": "2026-01-01T00:00:00Z", "updated_at": ended}) + "\n")
    assert _collect_beads(conn, 200)["written"] == answered


def test_unknown_is_not_counted_as_one_more_project_for_skills(tmp_path):
    project = tmp_path / "project"
    conn = sqlite3.connect(_make_db(tmp_path, project))
    for number, name in enumerate(["", "", "", "", project]):
        _invoke(conn, number, f"2026-03-01T0{number}:00:00Z", name, session=f"s{number}")
    conn.commit()

    def pattern():
        out = subprocess.run(["bash", "-c", 'source "$0/hooks/lib-interspect.sh"; _interspect_ensure_db; '
                              "_interspect_get_classified_patterns", str(ROOT)],
                             cwd=project, env=_env(tmp_path, project), check=True, capture_output=True, text=True)
        return out.stdout.strip().split("|")[3:]

    assert pattern() == ["5", "5", "1", "growing"]
    _invoke(conn, 5, "2026-03-01T05:00:00Z", tmp_path / "other", session="s5")
    conn.commit()
    assert pattern() == ["6", "6", "2", "ready"]
    # Any other event keeps counting it, so what can be routed stays the same.
    conn.execute("UPDATE evidence SET event = 'override'")
    conn.commit()
    assert pattern() == ["6", "6", "3", "ready"]


def test_a_named_project_is_answered_without_a_sessions_table(tmp_path):
    project, conn = _bead_project(tmp_path, 0)
    conn.execute("DROP TABLE sessions")
    conn.commit()
    subprocess.run([sys.executable, str(ROOT / "scripts/signals/collect_bead_close.py")],
                   cwd=project, env=_env(tmp_path, project), check=True, capture_output=True)
    assert conn.execute("SELECT invocation_id FROM skill_signals").fetchall() == [("inv-0",)]


def test_broken_bead_lines_do_not_hide_the_others(tmp_path):
    project, conn = _bead_project(tmp_path, 0)
    beads = project / ".beads/issues.jsonl"
    beads.write_text('[]\n{"id": 1\n{"id":"x-2","status":"closed","started_at":5}\nnull\n' + beads.read_text())
    assert _collect_beads(conn, 200)["written"] == 1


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
