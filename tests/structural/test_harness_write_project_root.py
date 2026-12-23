"""Regression tests for unified project-root resolution across Python scripts.

harness_write.py and the standalone skill/audit Python scripts must obey the same project-root rule as _interspect_project_root:
CLAUDE_PROJECT_DIR, else git root, else fail/do nothing; never walk ancestor
.clavain directories, never fall back to CWD, and refuse / and shared temp dirs.
"""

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
HARNESS = SCRIPTS / "harness_write.py"


def _base_env(tmp_path: Path, **overrides: str | None) -> dict[str, str]:
    home = tmp_path / "isolated-home"
    state = tmp_path / "isolated-state"
    home.mkdir(exist_ok=True)
    state.mkdir(exist_ok=True)
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["XDG_STATE_HOME"] = str(state)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    # Restrict PATH to standard system directories so external host tools (like cass)
    # are never invoked against live state during tests.
    env["PATH"] = "/usr/bin:/bin"
    # Prevent git from walking above tmp_path into an enclosing test repo.
    env["GIT_CEILING_DIRECTORIES"] = str(tmp_path.parent)
    for var in ("CLAUDE_PROJECT_DIR", "INTERSPECT_DB", "INTERSPECT_PRIVATE_DB"):
        env.pop(var, None)
    for key, value in overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env


def _git_init(repo: Path, filename: str = "file.txt", body: str = "hello\n") -> str:
    repo.mkdir(parents=True, exist_ok=True)
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, env=git_env)
    (repo / filename).write_text(body, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", filename], check=True, env=git_env)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-qm", f"init {filename}"],
        check=True,
        env=git_env,
    )
    out = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--short", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
        env=git_env,
    )
    return out.stdout.strip()


def _seed_minimal_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                session_id TEXT PRIMARY KEY,
                start_ts TEXT,
                end_ts TEXT,
                project TEXT,
                run_id TEXT,
                source TEXT DEFAULT 'normal',
                last_skill_audit_ts TEXT
            );
            CREATE TABLE IF NOT EXISTS evidence (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                session_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                source TEXT NOT NULL,
                source_version TEXT,
                event TEXT NOT NULL,
                override_reason TEXT,
                context TEXT NOT NULL DEFAULT '{}',
                project TEXT NOT NULL DEFAULT '',
                project_lang TEXT,
                project_type TEXT,
                source_event_id TEXT,
                source_table TEXT,
                raw_override_reason TEXT,
                quarantine_until INTEGER DEFAULT 0,
                source_kind TEXT NOT NULL DEFAULT 'agent',
                low_confidence INTEGER DEFAULT 0,
                gate_version INTEGER NOT NULL DEFAULT 0,
                corroborated_at INTEGER DEFAULT 0
            );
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
            """
        )


def _run(script: Path, args: list[str], *, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


# ─── harness_write.py isolation and root precedence ──────────────────────────


def test_harness_list_in_nongit_dir_refuses_ancestor_clavain_without_touching_it(tmp_path):
    """Keeps another project's database untouched, using only tmp_path."""
    ancestor = tmp_path / "shared-parent"
    ancestor_db = ancestor / ".clavain" / "interspect" / "interspect.db"
    _seed_minimal_db(ancestor_db)
    before_bytes = ancestor_db.read_bytes()
    before_mtime_ns = ancestor_db.stat().st_mtime_ns

    disposable = ancestor / "disposable-nongit"
    disposable.mkdir()

    env = _base_env(tmp_path)
    result = _run(HARNESS, ["list"], cwd=disposable, env=env)

    assert result.returncode != 0, f"expected refusal, got stdout={result.stdout!r}"
    assert "project root" in result.stderr.lower()
    assert ancestor_db.read_bytes() == before_bytes
    assert ancestor_db.stat().st_mtime_ns == before_mtime_ns
    assert not (disposable / ".clavain").exists()


def test_harness_write_in_nongit_dir_refuses_and_creates_nothing(tmp_path):
    ancestor = tmp_path / "shared-parent"
    ancestor_db = ancestor / ".clavain" / "interspect" / "interspect.db"
    _seed_minimal_db(ancestor_db)
    before_mtime_ns = ancestor_db.stat().st_mtime_ns

    disposable = ancestor / "disposable-nongit"
    disposable.mkdir()
    target = disposable / "note.md"

    env = _base_env(tmp_path)
    result = _run(
        HARNESS,
        [
            "write",
            "--kind", "memory",
            "--name", "x",
            "--scope", "local",
            "--session", "s1",
            "--path", str(target),
            "--content", "hello",
            "--evidence", "observed twice",
            "--expected-outcome", "drops errors",
        ],
        cwd=disposable,
        env=env,
    )

    assert result.returncode != 0
    assert not target.exists()
    assert not (disposable / ".clavain").exists()
    assert ancestor_db.stat().st_mtime_ns == before_mtime_ns


@pytest.mark.parametrize(
    "bad_root",
    [
        "/",
        "/tmp",
        "/tmp/",
        "/tmp///",
        "/var/tmp",
        "/private/tmp",
        "/private/var/tmp",
        "/dev/shm",
        "   ",
    ],
)
def test_harness_refuses_root_and_shared_temp_dirs_even_from_git_cwd(tmp_path, bad_root):
    repo = tmp_path / "valid-git-cwd"
    _git_init(repo)

    env = _base_env(tmp_path, CLAUDE_PROJECT_DIR=bad_root)
    result = _run(HARNESS, ["list"], cwd=repo, env=env)

    assert result.returncode != 0, f"expected refusal for {bad_root!r}, got stdout={result.stdout!r}"
    assert not (repo / ".clavain").exists()


def test_harness_refuses_symlink_to_shared_temp_dir(tmp_path):
    repo = tmp_path / "valid-git-cwd"
    _git_init(repo)
    link = tmp_path / "link-to-tmp"
    link.symlink_to("/tmp")

    env = _base_env(tmp_path, CLAUDE_PROJECT_DIR=str(link))
    result = _run(HARNESS, ["list"], cwd=repo, env=env)

    assert result.returncode != 0
    assert not (repo / ".clavain").exists()


def test_harness_honors_claude_project_dir_over_cwd_and_ancestor_clavain(tmp_path):
    """CLAUDE_PROJECT_DIR wins even before it has .clavain or .git, and records its project."""
    parent = tmp_path / "parent-with-clavain"
    (parent / ".clavain" / "interspect").mkdir(parents=True)
    proj_a = parent / "proj-a"
    proj_a.mkdir()

    repo_b = tmp_path / "repo-b"
    _git_init(repo_b)
    (repo_b / ".clavain" / "interspect").mkdir(parents=True)

    env = _base_env(tmp_path, CLAUDE_PROJECT_DIR=str(proj_a))
    write_res = _run(
        HARNESS,
        [
            "write",
            "--kind", "memory",
            "--name", "lesson-a",
            "--scope", "local",
            "--session", "s-a",
            "--content", "scoped to A",
            "--evidence", "3 failures",
            "--expected-outcome", "0 failures",
        ],
        cwd=repo_b,
        env=env,
    )
    assert write_res.returncode == 0, write_res.stderr

    db_a = proj_a / ".clavain" / "interspect" / "interspect.db"
    assert db_a.is_file()
    assert not (parent / ".clavain" / "interspect" / "interspect.db").exists()
    assert not (repo_b / ".clavain" / "interspect" / "interspect.db").exists()

    list_res = _run(HARNESS, ["list", "--json"], cwd=repo_b, env=env)
    assert list_res.returncode == 0, list_res.stderr
    rows = json.loads(list_res.stdout)
    assert len(rows) == 1
    assert rows[0]["name"] == "lesson-a"
    assert rows[0]["project"] == str(proj_a)
    assert rows[0]["path"].startswith(str(proj_a / ".clavain" / "interspect"))


def test_harness_uses_git_root_from_subdir_when_claude_project_dir_unset(tmp_path):
    repo = tmp_path / "git-repo"
    _git_init(repo)
    subdir = repo / "nested" / "pkg"
    subdir.mkdir(parents=True)

    env = _base_env(tmp_path)
    write_res = _run(
        HARNESS,
        [
            "write",
            "--kind", "memory",
            "--name", "from-sub",
            "--scope", "local",
            "--session", "s-sub",
            "--content", "sub content",
            "--evidence", "e",
            "--expected-outcome", "o",
        ],
        cwd=subdir,
        env=env,
    )
    assert write_res.returncode == 0, write_res.stderr
    assert (repo / ".clavain" / "interspect" / "interspect.db").is_file()
    assert not (subdir / ".clavain").exists()

    list_res = _run(HARNESS, ["list", "--json"], cwd=subdir, env=env)
    assert list_res.returncode == 0, list_res.stderr
    rows = json.loads(list_res.stdout)
    assert rows[0]["project"] == str(repo)


def test_harness_explicit_interspect_db_does_not_leak_cwd_as_project(tmp_path):
    nongit = tmp_path / "nongit-cwd"
    nongit.mkdir()
    explicit_db = tmp_path / "override" / "interspect.db"
    target = tmp_path / "note.md"

    env = _base_env(tmp_path, INTERSPECT_DB=str(explicit_db))
    write_res = _run(
        HARNESS,
        [
            "write",
            "--kind", "memory",
            "--name", "explicit-db-write",
            "--scope", "local",
            "--session", "s-ov",
            "--path", str(target),
            "--content", "hello",
            "--evidence", "e",
            "--expected-outcome", "o",
        ],
        cwd=nongit,
        env=env,
    )
    assert write_res.returncode == 0, write_res.stderr
    list_res = _run(HARNESS, ["list", "--json"], cwd=nongit, env=env)
    assert list_res.returncode == 0, list_res.stderr
    rows = json.loads(list_res.stdout)
    assert len(rows) == 1
    assert rows[0]["project"] == ""
    assert not (nongit / ".clavain").exists()


# ─── Other standalone Python root readers ────────────────────────────────────


PYTHON_ROOT_SCRIPTS = [
    ("calibrate-audit.py", ["--dry-run-safe"]),
    ("infer-skill-goals.py", ["--mock", "--dry-run"]),
    ("ingest-skill-audit.py", ["--dry-run"]),
    ("score-skills.py", ["--dry-run"]),
    ("signals/collect_error.py", ["--dry-run"]),
    ("signals/collect_bead_close.py", ["--dry-run"]),
    ("signals/collect_no_redirect.py", ["--dry-run"]),
    ("signals/collect_tokens.py", ["--dry-run"]),
]


@pytest.mark.parametrize("rel_script,extra_args", PYTHON_ROOT_SCRIPTS)
def test_python_scripts_refuse_ancestor_clavain_without_project_root(tmp_path, rel_script, extra_args):
    ancestor = tmp_path / "ancestor-with-clavain"
    ancestor_db = ancestor / ".clavain" / "interspect" / "interspect.db"
    _seed_minimal_db(ancestor_db)
    (ancestor / ".clavain" / "interspect" / "routing-calibration.json").write_text(
        json.dumps({"schema_version": 2, "agents": {}}), encoding="utf-8"
    )
    before_mtime_ns = ancestor_db.stat().st_mtime_ns

    disposable = ancestor / "disposable"
    disposable.mkdir()

    env = _base_env(tmp_path)
    args = list(extra_args)
    if rel_script == "ingest-skill-audit.py":
        audit_log = tmp_path / "audit.log"
        audit_log.write_text('{"event":"PostToolUse","tool":"Bash"}\n', encoding="utf-8")
        args = ["--source", str(audit_log), "--format", "audit", *args]
    res = _run(SCRIPTS / rel_script, args, cwd=disposable, env=env)

    assert res.returncode != 0, f"{rel_script} unexpectedly succeeded: stdout={res.stdout!r} stderr={res.stderr!r}"
    assert ancestor_db.stat().st_mtime_ns == before_mtime_ns
    assert not (disposable / ".clavain").exists()


@pytest.mark.parametrize("rel_script,extra_args", PYTHON_ROOT_SCRIPTS)
def test_python_scripts_refuse_shared_temp_claude_project_dir(tmp_path, rel_script, extra_args):
    repo = tmp_path / "valid-repo"
    _git_init(repo)
    _seed_minimal_db(repo / ".clavain" / "interspect" / "interspect.db")

    env = _base_env(tmp_path, CLAUDE_PROJECT_DIR="/tmp")
    args = list(extra_args)
    if rel_script == "ingest-skill-audit.py":
        audit_log = tmp_path / "audit.log"
        audit_log.write_text('{"event":"PostToolUse","tool":"Bash"}\n', encoding="utf-8")
        args = ["--source", str(audit_log), "--format", "audit", *args]
    res = _run(SCRIPTS / rel_script, args, cwd=repo, env=env)

    assert res.returncode != 0, f"{rel_script} accepted CLAUDE_PROJECT_DIR=/tmp"


def test_score_skills_and_calibrate_audit_prefer_claude_project_dir_over_cwd(tmp_path):
    repo_a = tmp_path / "repo-a"
    repo_b = tmp_path / "repo-b"
    _git_init(repo_a)
    _git_init(repo_b)
    db_a = repo_a / ".clavain" / "interspect" / "interspect.db"
    db_b = repo_b / ".clavain" / "interspect" / "interspect.db"
    _seed_minimal_db(db_a)
    _seed_minimal_db(db_b)

    # Seed distinct evidence counts so dry-run output proves which DB was read.
    with sqlite3.connect(db_a) as conn:
        conn.execute(
            "INSERT INTO evidence (ts, session_id, seq, source, event, context, project, source_kind) "
            "VALUES (datetime('now'), 's1', 1, 'fd-a', 'agent_dispatch', '{}', 'repo-a', 'agent')"
        )
    with sqlite3.connect(db_b) as conn:
        for i in range(5):
            conn.execute(
                "INSERT INTO evidence (ts, session_id, seq, source, event, context, project, source_kind) "
                "VALUES (datetime('now'), ?, 1, 'fd-b', 'agent_dispatch', '{}', 'repo-b', 'agent')",
                (f"sb-{i}",),
            )

    env = _base_env(tmp_path, CLAUDE_PROJECT_DIR=str(repo_a))

    audit_res = _run(SCRIPTS / "calibrate-audit.py", ["--dry-run-safe"], cwd=repo_b, env=env)
    assert audit_res.returncode == 0, audit_res.stderr
    point = json.loads(audit_res.stdout)
    assert point["evidence_n"] == 1

    score_res = _run(SCRIPTS / "score-skills.py", ["--dry-run"], cwd=repo_b, env=env)
    assert score_res.returncode == 0, score_res.stderr
    assert f"db={db_a}" in score_res.stderr


def test_python_scripts_with_explicit_db_still_work_without_project_root(tmp_path):
    """Hook and private-DB invocations pass --db directly and must not require a git root."""
    private_dir = tmp_path / "private-db-dir"
    private_db = private_dir / "interspect.db"
    _seed_minimal_db(private_db)

    nongit = tmp_path / "nongit-cwd"
    nongit.mkdir()
    env = _base_env(tmp_path)

    for rel_script, extra_args in (
        ("score-skills.py", ["--db", str(private_db), "--dry-run"]),
        ("signals/collect_error.py", ["--db", str(private_db), "--dry-run"]),
        ("signals/collect_bead_close.py", ["--db", str(private_db), "--dry-run"]),
        ("signals/collect_no_redirect.py", ["--db", str(private_db), "--dry-run"]),
        ("signals/collect_tokens.py", ["--db", str(private_db), "--dry-run"]),
    ):
        res = _run(SCRIPTS / rel_script, extra_args, cwd=nongit, env=env)
        assert res.returncode == 0, f"{rel_script} failed with explicit --db: {res.stderr}"


# ─── project_root.py: Git variables and exact folder names ───────────────────


def _resolve(cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[bytes]:
    """Print the resolved root's exact bytes."""
    code = (
        "import os, sys; sys.path.insert(0, sys.argv[1]); import project_root; "
        "sys.stdout.buffer.write(os.fsencode(str(project_root.resolve_project_root())))"
    )
    return subprocess.run(
        [sys.executable, "-c", code, str(SCRIPTS)], cwd=cwd, env=env, capture_output=True, timeout=30
    )


@pytest.mark.parametrize(
    "variables",
    [
        {"GIT_DIR": "{b}/.git", "GIT_WORK_TREE": "{b}"},
        {"GIT_DIR": "{b}/.git"},
        {"GIT_WORK_TREE": "{b}"},
        {"GIT_COMMON_DIR": "{b}/.git"},
        {"GIT_OBJECT_DIRECTORY": "{b}/.git/objects"},
        {"GIT_DIR": "/nonexistent"},
    ],
    ids=lambda v: "+".join(v) + ("-missing" if "/nonexistent" in v.values() else ""),
)
def test_inherited_git_variables_do_not_redirect_the_project(tmp_path, variables):
    repo_a, repo_b, linked = tmp_path / "a", tmp_path / "b", tmp_path / "a-linked"
    _git_init(repo_a)
    _git_init(repo_b)
    subprocess.run(["git", "-C", str(repo_a), "worktree", "add", "-q", str(linked)], check=True)
    env = _base_env(tmp_path, **{k: v.format(b=repo_b) for k, v in variables.items()})
    for repo in (repo_a, linked):
        res = _resolve(repo, env)
        assert res.returncode == 0, res.stderr
        assert res.stdout == os.fsencode(str(repo))


@pytest.mark.parametrize("name", [b"x ", b"x  ", b"x\t", b"x\r", b" x", b"x..y", b"x\xff"])
def test_git_root_name_is_kept_exactly(tmp_path, name):
    neighbour = tmp_path / "x"
    _git_init(neighbour)
    repo = tmp_path / os.fsdecode(name)
    _git_init(repo)
    res = _resolve(repo, _base_env(tmp_path))
    assert res.returncode == 0, res.stderr
    assert res.stdout == os.fsencode(tmp_path) + b"/" + name


def test_root_with_a_newline_or_a_relative_path_is_refused(tmp_path):
    repo = tmp_path / "x\n"
    _git_init(repo)
    _git_init(tmp_path / "x")
    for cwd, project in ((repo, None), (tmp_path, str(repo)), (tmp_path, "x")):
        res = _resolve(cwd, _base_env(tmp_path, CLAUDE_PROJECT_DIR=project))
        assert res.returncode != 0
        assert res.stdout == b""
        assert b"ProjectRootError" in res.stderr
