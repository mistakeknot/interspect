#!/usr/bin/env python3
"""Unified project-root resolution for Interspect Python scripts.

Matches _interspect_project_root in hooks/lib-interspect.sh:
  1. Explicit --repo-root (when provided by the caller), else
  2. CLAUDE_PROJECT_DIR (when set and non-empty), else
  3. Git repository root (`git rev-parse --show-toplevel`), else
  4. Refuse (raise ProjectRootError).

Never walks ancestor `.clavain` directories, never falls back to the current
working directory, and refuses `/`, shared temporary roots, non-directories,
and whitespace-only paths.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from pathlib import Path

REFUSED_ROOTS = frozenset(
    {
        "",
        "/",
        "/tmp",
        "/var/tmp",
        "/private/tmp",
        "/private/var/tmp",
        "/dev/shm",
    }
)


class ProjectRootError(RuntimeError):
    """Raised when no valid project root can be resolved."""


def _strip_trailing_slashes(raw: str) -> str:
    while len(raw) > 1 and raw.endswith("/"):
        raw = raw[:-1]
    return raw


def _normalize_for_refusal(raw: str) -> str:
    stripped = _strip_trailing_slashes(raw)
    if not stripped:
        return ""
    p = Path(stripped)
    try:
        if p.exists() or p.is_symlink():
            return _strip_trailing_slashes(str(p.resolve()))
    except OSError:
        pass
    collapsed = stripped
    while collapsed.startswith("//"):
        collapsed = collapsed[1:]
    return _strip_trailing_slashes(collapsed)


def is_refused_root(raw: str | os.PathLike[str] | None) -> bool:
    if raw is None:
        return True
    text = os.fspath(raw)
    # The shell resolver refuses newlines, because `$(...)` would drop them.
    if not text.strip() or "\n" in text:
        return True
    p = Path(text)
    try:
        if p.exists() and not p.is_dir():
            return True
    except OSError:
        return True
    return _normalize_for_refusal(text) in REFUSED_ROOTS


def validate_project_root(raw: str | os.PathLike[str]) -> Path:
    text = os.fspath(raw)
    if is_refused_root(text):
        raise ProjectRootError(
            f"refused project root {text!r}: run inside a git repository or set CLAUDE_PROJECT_DIR"
        )
    if ".." in text.split("/"):
        # Settle ".." after a link once, as the shell resolver does, so that no
        # later step can read the path another way.
        try:
            resolved = str(Path(text).resolve(strict=True))
        except (OSError, RuntimeError):
            resolved = ""
        if is_refused_root(resolved):
            raise ProjectRootError(f"refused project root {text!r}: cannot resolve '..'")
        text = resolved
    return Path(_strip_trailing_slashes(text))


def _without_git_repo_env(env: Mapping[str, str]) -> dict[str, str] | None:
    """Drop the variables Git lists as local to one repository.

    GIT_DIR, GIT_WORK_TREE and the like override the working directory, so
    inherited ones would select another project. None if Git cannot list them.
    """
    proc = subprocess.run(
        ["git", "rev-parse", "--local-env-vars"],
        env=dict(env),
        capture_output=True,
        timeout=10,
    )
    names = proc.stdout.decode("ascii", "replace").split()
    if proc.returncode != 0 or "GIT_DIR" not in names:
        return None
    return {key: value for key, value in env.items() if key not in names}


def _git_toplevel(
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    try:
        clean_env = _without_git_repo_env(os.environ if env is None else env)
        if clean_env is None:
            return None
        proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=os.fspath(cwd) if cwd is not None else None,
            env=clean_env,
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    # Bytes, minus only the newline Git adds: other whitespace belongs to the name.
    return os.fsdecode(proc.stdout.removesuffix(b"\n")) or None


def resolve_project_root(
    explicit: str | os.PathLike[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
) -> Path:
    """Resolve the project root using the single Interspect rule.

    If `explicit` is provided (for CLI `--repo-root`), validate it directly
    without falling back to CLAUDE_PROJECT_DIR or git discovery.
    Otherwise check CLAUDE_PROJECT_DIR; if unset/empty, discover git root.
    """
    if explicit is not None:
        exp_text = os.fspath(explicit)
        if not exp_text.strip():
            raise ProjectRootError(
                "no project root: empty --repo-root; run inside a git repository or set CLAUDE_PROJECT_DIR"
            )
        p = Path(os.path.expanduser(exp_text))
        if not p.is_absolute():
            base = Path(os.fspath(cwd)) if cwd is not None else Path.cwd()
            p = base / p
        return validate_project_root(p)

    environ = os.environ if env is None else env
    proj_env = environ.get("CLAUDE_PROJECT_DIR")
    if proj_env is not None and proj_env != "":
        # A relative path would select a project by the working directory.
        if not os.path.isabs(proj_env):
            raise ProjectRootError(
                f"refused project root {proj_env!r}: CLAUDE_PROJECT_DIR must be absolute"
            )
        return validate_project_root(proj_env)

    git_root = _git_toplevel(cwd=cwd, env=environ)
    if git_root is None:
        raise ProjectRootError(
            "no project root: run inside a git repository or set CLAUDE_PROJECT_DIR"
        )
    return validate_project_root(git_root)


def default_db_path(project_root: Path) -> Path:
    return project_root / ".clavain" / "interspect" / "interspect.db"
