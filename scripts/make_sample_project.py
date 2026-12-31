#!/usr/bin/env python3
"""Generate the deterministic sample-duration baseline repository.

Baseline HEAD: 7947fd3ca633958237118a1cbe32c3843af780ed

Usage:
    python3 scripts/make_sample_project.py [--dest PATH] [--force]

Uses only the Python standard library and Git.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURE_ROOT = ROOT / "tests" / "fixtures" / "sample-project"
EXPECTED_HEAD = "7947fd3ca633958237118a1cbe32c3843af780ed"
COMMIT_MESSAGE = "Initial sample-duration baseline"
AUTHOR = "AgentsCompare Sample"
EMAIL = "sample@agentscompare.invalid"
COMMIT_DATE = "2026-01-01T00:00:00+00:00"
GIT_ENV_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")


class SampleProjectError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise SampleProjectError("invalid_arguments", message)


def git_environment() -> dict[str, str]:
    env = os.environ.copy()
    for name in GIT_ENV_VARS:
        env.pop(name, None)
    env.update(
        {
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": AUTHOR,
            "GIT_AUTHOR_EMAIL": EMAIL,
            "GIT_AUTHOR_DATE": COMMIT_DATE,
            "GIT_COMMITTER_NAME": AUTHOR,
            "GIT_COMMITTER_EMAIL": EMAIL,
            "GIT_COMMITTER_DATE": COMMIT_DATE,
        }
    )
    return env


def run_git(
    arguments: list[str], env: dict[str, str], *, check: bool = True
) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(
            ["git", *arguments],
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
    except FileNotFoundError as exc:
        raise SampleProjectError("git_not_found", "The git executable was not found") from exc
    if check and proc.returncode != 0:
        reason = proc.stderr.strip() or proc.stdout.strip() or "unknown Git error"
        raise SampleProjectError(
            "git_command_failed", f"git {' '.join(arguments)} failed: {reason}"
        )
    return proc


def git(repo: Path, env: dict[str, str], *args: str, check: bool = True):
    return run_git(["-C", str(repo), *args], env, check=check)


def workspace_root() -> Path:
    override = os.environ.get("AGENTSCOMPARE_WORKSPACE")
    if override:
        candidate = Path(override).expanduser().resolve()
        candidates = [candidate]
    else:
        here = Path.cwd().resolve()
        candidates = [here, *here.parents]
    for candidate in candidates:
        if (candidate / "pyproject.toml").is_file() and (candidate / "control").is_dir():
            return candidate
    raise SampleProjectError(
        "workspace_not_found",
        "Could not find a workspace containing both pyproject.toml and control/",
    )


def repository_root(dest: Path, env: dict[str, str]) -> Path | None:
    if not dest.is_dir():
        return None
    proc = git(dest, env, "rev-parse", "--show-toplevel", check=False)
    if proc.returncode != 0:
        return None
    return Path(proc.stdout.strip()).resolve()


def fixture_files() -> list[Path]:
    if not FIXTURE_ROOT.is_dir():
        raise SampleProjectError(
            "fixture_not_found", f"Fixture directory is missing: {FIXTURE_ROOT}"
        )
    files = []
    for path in FIXTURE_ROOT.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(FIXTURE_ROOT)
        if "__pycache__" in relative.parts or path.name.endswith(".pyc"):
            continue
        files.append(path)
    return sorted(files, key=lambda path: path.relative_to(FIXTURE_ROOT).as_posix())


def copy_fixture(dest: Path) -> list[str]:
    relative_files = []
    for source in fixture_files():
        relative = source.relative_to(FIXTURE_ROOT)
        target = dest / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        contents = source.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        target.write_bytes(contents)
        target.chmod(0o644)
        relative_files.append(relative.as_posix())
    return relative_files


def repository_result(dest: Path, env: dict[str, str]) -> dict[str, object]:
    head = git(dest, env, "rev-parse", "HEAD").stdout.strip()
    tree = git(dest, env, "rev-parse", "HEAD^{tree}").stdout.strip()
    branch = git(dest, env, "symbolic-ref", "--short", "HEAD").stdout.strip()
    return {
        "ok": True,
        "path": str(dest),
        "head": head,
        "tree": tree,
        "branch": branch,
    }


def generate(dest: Path, force: bool) -> dict[str, object]:
    env = git_environment()
    if dest.exists():
        if repository_root(dest, env) != dest:
            raise SampleProjectError(
                "destination_not_git_root",
                f"Refusing to replace a destination that is not a Git repository root: {dest}",
            )
        current = git(dest, env, "rev-parse", "HEAD", check=False)
        if current.returncode == 0 and current.stdout.strip() == EXPECTED_HEAD:
            return repository_result(dest, env)
        if not force:
            raise SampleProjectError(
                "destination_changed",
                "Destination HEAD differs from the sample baseline; "
                f"use --force to rebuild: {dest}",
            )
        shutil.rmtree(dest)

    dest.mkdir(parents=True, exist_ok=False)
    relative_files = copy_fixture(dest)
    run_git(["init", "--quiet", str(dest)], env)
    git(dest, env, "symbolic-ref", "HEAD", "refs/heads/main")
    git(dest, env, "-c", "core.autocrlf=false", "add", "--", *relative_files)
    git(
        dest,
        env,
        "-c",
        "commit.gpgsign=false",
        "-c",
        "core.autocrlf=false",
        "commit",
        "--no-verify",
        "-m",
        COMMIT_MESSAGE,
    )
    result = repository_result(dest, env)
    if EXPECTED_HEAD and result["head"] != EXPECTED_HEAD:
        raise SampleProjectError(
            "unexpected_head",
            f"Generated HEAD {result['head']} does not match frozen HEAD {EXPECTED_HEAD}",
        )
    return result


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--dest", type=Path, help="Destination repository path")
    parser.add_argument("--force", action="store_true", help="Rebuild a changed Git repository")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    try:
        args = parse_args(argv)
        dest = (
            args.dest.expanduser().resolve()
            if args.dest is not None
            else workspace_root() / "projects" / "sample-duration"
        )
        result = generate(dest, args.force)
    except SampleProjectError as exc:
        print(json.dumps({"ok": False, "error": {"code": exc.code, "message": exc.message}}))
        return 1
    except OSError as exc:
        print(json.dumps({"ok": False, "error": {"code": "io_error", "message": str(exc)}}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
