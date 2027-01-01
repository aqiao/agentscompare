import hashlib
import json
import os
import stat
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from agentscompare import candidate as candidate_module
from agentscompare.candidate import (
    candidate_branch_name,
    collect_candidate,
)
from agentscompare.errors import AgentsCompareError
from agentscompare.sandbox import _git_config_digests, create_sandbox, load_sandbox


@pytest.fixture(autouse=True)
def isolated_git(tmp_path, monkeypatch):
    for name in tuple(os.environ):
        if name.startswith("GIT_"):
            monkeypatch.delenv(name, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def run_git(*args: str) -> str:
    result = subprocess.run(
        ["git", *args], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def git(repo: Path, *args: str) -> str:
    return run_git("-C", str(repo), *args)


@pytest.fixture
def source_repo(tmp_path):
    path = tmp_path / "source"
    run_git("init", "-b", "main", str(path))
    git(path, "config", "user.name", "Candidate Tests")
    git(path, "config", "user.email", "tests@example.invalid")
    (path / ".gitignore").write_text("*.tmp\nignored-dir/\n", encoding="utf-8")
    (path / "tracked.txt").write_text("baseline\n", encoding="utf-8")
    (path / "tracked.tmp").write_text("tracked despite ignore\n", encoding="utf-8")
    (path / "deleted.txt").write_text("delete me\n", encoding="utf-8")
    (path / "binary.bin").write_bytes(b"\x00\x01baseline\xff")
    (path / "script.sh").write_text("#!/bin/sh\necho baseline\n", encoding="utf-8")
    git(path, "add", ".")
    git(path, "add", "-f", "tracked.tmp")
    git(path, "commit", "-m", "baseline")
    return path


@pytest.fixture
def sandbox(source_repo, tmp_path):
    base = git(source_repo, "rev-parse", "HEAD")
    return create_sandbox(source_repo, base, root=tmp_path / "sandboxes")


def collect(sandbox):
    return collect_candidate(
        sandbox, requirement_id="REQ-1", task_id="TASK-1", run_id="RUN-1"
    )


def worktree_state(repo: Path, excluded=()):
    excluded = tuple(excluded)
    state = {}
    for path in repo.rglob("*"):
        relative = path.relative_to(repo).as_posix()
        if ".git" in path.relative_to(repo).parts:
            continue
        if any(
            relative == name or relative.startswith(f"{name.rstrip('/')}/")
            for name in excluded
        ):
            continue
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            continue
        if stat.S_ISLNK(mode):
            state[relative] = ("symlink", os.readlink(path))
        else:
            state[relative] = (bool(mode & 0o111), path.read_bytes())
    return state


def apply_patch(source_repo: Path, patch: bytes, tmp_path: Path) -> Path:
    clone = tmp_path / "clone"
    run_git("clone", "--no-hardlinks", str(source_repo), str(clone))
    patch_path = tmp_path / "patch.diff"
    patch_path.write_bytes(patch)
    git(clone, "apply", "--index", str(patch_path))
    return clone


def manifest_bytes(snapshot) -> bytes:
    manifest = snapshot.manifest(
        patch_sha256=hashlib.sha256(snapshot.patch).hexdigest(),
        patch_size=len(snapshot.patch),
    )
    return (json.dumps(manifest, ensure_ascii=True, indent=2, sort_keys=False) + "\n").encode()


def add_baseline_submodule(source_repo: Path, tmp_path: Path) -> str:
    submodule = tmp_path / "submodule-source"
    run_git("init", "-b", "main", str(submodule))
    git(submodule, "config", "user.name", "Submodule Tests")
    git(submodule, "config", "user.email", "submodule@example.invalid")
    (submodule / "library.txt").write_text("library\n", encoding="utf-8")
    git(submodule, "add", "library.txt")
    git(submodule, "commit", "-m", "library baseline")
    git(
        source_repo,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        str(submodule),
        "vendor/lib",
    )
    git(source_repo, "commit", "-m", "add baseline submodule")
    return git(source_repo, "rev-parse", "HEAD")


@pytest.mark.plan("A-14-AC1")
@pytest.mark.plan("A-14-AC3")
def test_patch_reproduces_all_worktree_changes_on_new_baseline_clone(
    sandbox, source_repo, tmp_path
):
    (sandbox.repo_dir / "tracked.txt").write_text("changed\n", encoding="utf-8")
    (sandbox.repo_dir / "tracked.tmp").write_text("still tracked\n", encoding="utf-8")
    (sandbox.repo_dir / "deleted.txt").unlink()
    (sandbox.repo_dir / "binary.bin").write_bytes(b"\x00\xff\x10changed\x00")
    (sandbox.repo_dir / "script.sh").chmod(0o755)
    (sandbox.repo_dir / "nested").mkdir()
    (sandbox.repo_dir / "nested" / "new.txt").write_text("new file\n", encoding="utf-8")
    (sandbox.repo_dir / "ignored.tmp").write_text("ignored\n", encoding="utf-8")
    (sandbox.repo_dir / "ignored-dir").mkdir()
    (sandbox.repo_dir / "ignored-dir" / "new.txt").write_text("ignored\n", encoding="utf-8")

    snapshot = collect(sandbox)

    assert snapshot.base_commit == git(source_repo, "rev-parse", "HEAD")
    assert snapshot.agent_head == snapshot.base_commit
    assert snapshot.agent_commits == ()
    assert snapshot.has_changes is True
    assert snapshot.branch == "agent/REQ-1/TASK-1/RUN-1"
    assert snapshot.commit is not None
    assert snapshot.git_config.changed is False
    files = {file.path: file for file in snapshot.files}
    assert set(files) == {
        "binary.bin",
        "deleted.txt",
        "nested/new.txt",
        "script.sh",
        "tracked.tmp",
        "tracked.txt",
    }
    assert files["binary.bin"].binary is True
    assert files["deleted.txt"].status == "D"
    assert files["deleted.txt"].old_mode == "100644"
    assert files["deleted.txt"].new_mode is None
    assert files["nested/new.txt"].status == "A"
    assert files["nested/new.txt"].old_mode is None
    assert files["script.sh"].old_mode == "100644"
    assert files["script.sh"].new_mode == "100755"
    assert b"GIT binary patch" in snapshot.patch
    assert b"ignored.tmp" not in snapshot.patch
    assert b"ignored-dir" not in snapshot.patch

    clone = apply_patch(source_repo, snapshot.patch, tmp_path)

    assert git(clone, "write-tree") == snapshot.tree
    assert worktree_state(clone) == worktree_state(
        sandbox.repo_dir, excluded=("ignored.tmp", "ignored-dir")
    )
    assert git(source_repo, "for-each-ref", "--format=%(refname)", "refs/heads/agent") == ""
    assert git(sandbox.repo_dir, "rev-parse", f"refs/heads/{snapshot.branch}") == snapshot.commit


@pytest.mark.plan("A-14-AC1")
def test_patch_preserves_crlf_with_worktree_text_attributes(sandbox, source_repo, tmp_path):
    content = b"first\r\nsecond\r\n"
    (sandbox.repo_dir / ".gitattributes").write_text("* text=auto\n", encoding="utf-8")
    (sandbox.repo_dir / "crlf.txt").write_bytes(content)

    snapshot = collect(sandbox)
    clone = apply_patch(source_repo, snapshot.patch, tmp_path)

    assert (clone / "crlf.txt").read_bytes() == content
    assert worktree_state(clone) == worktree_state(sandbox.repo_dir)
    assert git(clone, "write-tree") == snapshot.tree


@pytest.mark.plan("A-14-AC1")
@pytest.mark.parametrize(
    ("attributes", "filename"),
    [
        ("*.bat text eol=crlf\n", "a.bat"),
        ("* text=auto eol=crlf\n", "a.txt"),
        ("*.c ident\n", "a.c"),
    ],
)
def test_checkout_converted_baseline_files_do_not_create_candidate(
    source_repo, tmp_path, attributes, filename
):
    (source_repo / ".gitattributes").write_text(attributes, encoding="utf-8")
    (source_repo / filename).write_bytes(b"first\n$Id$\nsecond\n")
    git(source_repo, "add", ".gitattributes", filename)
    git(source_repo, "commit", "-m", "checkout conversion baseline")
    base = git(source_repo, "rev-parse", "HEAD")
    sandbox = create_sandbox(source_repo, base, root=tmp_path / "sandboxes")
    checked_out = (sandbox.repo_dir / filename).read_bytes()
    if "ident" in attributes:
        assert b"$Id: " in checked_out
    else:
        assert b"\r\n" in checked_out

    snapshot = collect(sandbox)

    assert snapshot.has_changes is False
    assert snapshot.commit is None
    assert snapshot.branch is None
    assert snapshot.files == ()
    assert snapshot.patch == b""


@pytest.mark.plan("A-14-AC1")
@pytest.mark.parametrize(
    ("attributes", "filename"),
    [
        ("*.bat text eol=crlf\n", "a.bat"),
        ("* text=auto eol=crlf\n", "a.txt"),
    ],
)
def test_crlf_single_line_change_has_minimal_patch_and_reproduces_worktree(
    source_repo, tmp_path, attributes, filename
):
    (source_repo / ".gitattributes").write_text(attributes, encoding="utf-8")
    (source_repo / filename).write_bytes(b"first\nsecond\nthird\n")
    git(source_repo, "add", ".gitattributes", filename)
    git(source_repo, "commit", "-m", "CRLF baseline")
    base = git(source_repo, "rev-parse", "HEAD")
    sandbox = create_sandbox(source_repo, base, root=tmp_path / "sandboxes")
    path = sandbox.repo_dir / filename
    original = path.read_bytes()
    assert original == b"first\r\nsecond\r\nthird\r\n"
    path.write_bytes(original.replace(b"second\r\n", b"changed\r\n"))

    snapshot = collect(sandbox)

    assert [file.path for file in snapshot.files] == [filename]
    assert b"\n-second\n+changed\n" in snapshot.patch
    assert b"\n-first\n" not in snapshot.patch
    assert b"\n-third\n" not in snapshot.patch
    clone = apply_patch(source_repo, snapshot.patch, tmp_path)
    assert git(clone, "write-tree") == snapshot.tree
    assert worktree_state(clone) == worktree_state(sandbox.repo_dir)


@pytest.mark.plan("A-14-AC1")
@pytest.mark.parametrize(
    ("attributes", "initial_content", "changed_content"),
    [
        ("*.txt text eol=crlf\n", b"a\nb\n", b"a\r\nb\r\n"),
        ("*.txt ident\n", b"$Id$\n", None),
    ],
)
@pytest.mark.parametrize("committed", [False, True])
def test_agent_attribute_changes_preserve_tracked_worktree_bytes(
    source_repo, tmp_path, attributes, initial_content, changed_content, committed
):
    (source_repo / "t.txt").write_bytes(initial_content)
    git(source_repo, "add", "t.txt")
    git(source_repo, "commit", "-m", "attribute change baseline")
    base = git(source_repo, "rev-parse", "HEAD")
    if changed_content is None:
        blob = git(source_repo, "hash-object", "t.txt")
        changed_content = f"$Id: {blob} $\n".encode()
    sandbox = create_sandbox(source_repo, base, root=tmp_path / "sandboxes")
    (sandbox.repo_dir / ".gitattributes").write_text(attributes, encoding="utf-8")
    (sandbox.repo_dir / "t.txt").write_bytes(changed_content)
    if committed:
        git(sandbox.repo_dir, "config", "user.name", "Agent")
        git(sandbox.repo_dir, "config", "user.email", "agent@example.invalid")
        git(sandbox.repo_dir, "add", ".gitattributes", "t.txt")
        git(sandbox.repo_dir, "commit", "-m", "change attributes and tracked content")

    snapshot = collect(sandbox)
    clone = apply_patch(source_repo, snapshot.patch, tmp_path)

    assert {file.path for file in snapshot.files} == {".gitattributes", "t.txt"}
    assert git(clone, "write-tree") == snapshot.tree
    assert worktree_state(clone) == worktree_state(sandbox.repo_dir)


@pytest.mark.plan("A-14-AC1")
def test_host_autocrlf_does_not_change_sandbox_checkout(source_repo, tmp_path):
    git(source_repo, "config", "--global", "core.autocrlf", "true")
    base = git(source_repo, "rev-parse", "HEAD")

    sandbox = create_sandbox(source_repo, base, root=tmp_path / "sandboxes")

    assert (sandbox.repo_dir / "tracked.txt").read_bytes() == b"baseline\n"
    snapshot = collect(sandbox)
    assert snapshot.has_changes is False
    assert snapshot.patch == b""


def test_lossy_eol_normalization_falls_back_to_raw_worktree_bytes(source_repo, tmp_path):
    (source_repo / ".gitattributes").write_text("*.txt text eol=crlf\n", encoding="utf-8")
    (source_repo / "mixed.txt").write_bytes(b"first\nsecond\nthird\n")
    git(source_repo, "add", ".gitattributes", "mixed.txt")
    git(source_repo, "commit", "-m", "CRLF baseline")
    base = git(source_repo, "rev-parse", "HEAD")
    sandbox = create_sandbox(source_repo, base, root=tmp_path / "sandboxes")
    mixed = b"first\r\nsecond\nthird\r\n"
    (sandbox.repo_dir / "mixed.txt").write_bytes(mixed)

    snapshot = collect(sandbox)

    result = subprocess.run(
        ["git", "-C", str(sandbox.repo_dir), "show", f"{snapshot.tree}:mixed.txt"],
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == mixed


@pytest.mark.plan("A-14-AC2")
def test_agent_commits_and_uncommitted_changes_are_rebased_onto_base(
    sandbox, source_repo, tmp_path
):
    git(sandbox.repo_dir, "config", "user.name", "Agent")
    git(sandbox.repo_dir, "config", "user.email", "agent@example.invalid")
    (sandbox.repo_dir / "tracked.txt").write_text("first commit\n", encoding="utf-8")
    git(sandbox.repo_dir, "add", "tracked.txt")
    git(sandbox.repo_dir, "commit", "-m", "agent first")
    first = git(sandbox.repo_dir, "rev-parse", "HEAD")
    (sandbox.repo_dir / "committed.txt").write_text("second commit\n", encoding="utf-8")
    git(sandbox.repo_dir, "add", "committed.txt")
    git(sandbox.repo_dir, "commit", "-m", "agent second")
    second = git(sandbox.repo_dir, "rev-parse", "HEAD")
    (sandbox.repo_dir / "tracked.txt").write_text("uncommitted final\n", encoding="utf-8")
    (sandbox.repo_dir / "uncommitted.txt").write_text("not committed\n", encoding="utf-8")

    snapshot = collect(sandbox)

    assert snapshot.agent_head == second
    assert snapshot.agent_commits == (first, second)
    parents = git(sandbox.repo_dir, "show", "-s", "--format=%P", snapshot.commit)
    assert parents == sandbox.base_commit
    assert b"uncommitted final" in snapshot.patch
    assert b"not committed" in snapshot.patch
    assert {file.path for file in snapshot.files} == {
        "committed.txt",
        "tracked.txt",
        "uncommitted.txt",
    }
    clone = apply_patch(source_repo, snapshot.patch, tmp_path)
    assert git(clone, "write-tree") == snapshot.tree


def test_repeated_collection_is_deterministic_and_rejects_branch_conflict(sandbox):
    (sandbox.repo_dir / "tracked.txt").write_text("deterministic\n", encoding="utf-8")

    first = collect(sandbox)
    second = collect(sandbox)

    assert first == second
    assert first.commit == second.commit
    assert manifest_bytes(first) == manifest_bytes(second)
    assert b"created_at" not in manifest_bytes(first)

    git(
        sandbox.repo_dir,
        "update-ref",
        f"refs/heads/{first.branch}",
        sandbox.base_commit,
    )
    with pytest.raises(AgentsCompareError) as error:
        collect(sandbox)
    assert error.value.code == "candidate_conflict"


def test_git_config_audit_reports_changes_and_supports_legacy_metadata(sandbox):
    unchanged = collect(sandbox)
    assert unchanged.has_changes is False
    assert unchanged.commit is None
    assert unchanged.branch is None
    assert unchanged.patch == b""
    assert unchanged.files == ()
    assert unchanged.git_config.baseline_recorded is True
    assert unchanged.git_config.changed is False
    assert unchanged.git_config.changed_paths == ()

    with (sandbox.repo_dir / ".git" / "config").open("a", encoding="utf-8") as stream:
        stream.write("\n[agent]\n\tchanged = true\n")
    (sandbox.repo_dir / ".git" / "hooks").mkdir(exist_ok=True)
    (sandbox.repo_dir / ".git" / "hooks" / "x").write_text("hook\n", encoding="utf-8")
    baseline = dict(sandbox.git_config_digests)
    baseline["info/removed"] = "0" * 64
    changed = collect(replace(sandbox, git_config_digests=baseline))
    assert changed.git_config.changed is True
    assert changed.git_config.changed_paths == ("config", "hooks/x", "info/removed")

    metadata_path = sandbox.path / "sandbox.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    del metadata["git_config_digests"]
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    legacy = load_sandbox(sandbox.path, root=sandbox.path.parent)
    legacy_snapshot = collect(legacy)
    assert legacy.git_config_digests is None
    assert legacy_snapshot.git_config.baseline_recorded is False
    assert legacy_snapshot.git_config.changed is None
    assert legacy_snapshot.git_config.changed_paths == ()


def test_agent_git_hooks_and_fsmonitor_are_never_executed(
    sandbox, tmp_path, monkeypatch
):
    marker = tmp_path / "marker"
    monkeypatch.setenv("CANDIDATE_TEST_MARKER", str(marker))
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    script = "#!/bin/sh\nprintf 'ran\\n' >> \"$CANDIDATE_TEST_MARKER\"\n"
    for name in (
        "applypatch-msg",
        "commit-msg",
        "fsmonitor-watchman",
        "post-checkout",
        "post-commit",
        "post-rewrite",
        "pre-auto-gc",
        "pre-commit",
    ):
        hook = hooks / name
        hook.write_text(script, encoding="utf-8")
        hook.chmod(0o755)
    git(sandbox.repo_dir, "config", "core.hooksPath", str(hooks))
    git(sandbox.repo_dir, "config", "core.fsmonitor", str(hooks / "fsmonitor-watchman"))
    git(sandbox.repo_dir, "config", "diff.external", str(hooks / "post-commit"))
    (sandbox.repo_dir / "tracked.txt").write_text("safe collection\n", encoding="utf-8")

    snapshot = collect(sandbox)

    assert snapshot.has_changes is True
    assert snapshot.git_config.changed is True
    assert snapshot.git_config.changed_paths == ("config",)
    assert not marker.exists()


def test_collection_preserves_real_index_worktree_and_source_repository(
    sandbox, source_repo
):
    (sandbox.repo_dir / "tracked.txt").write_text("changed\n", encoding="utf-8")
    (sandbox.repo_dir / "new.txt").write_text("new\n", encoding="utf-8")
    index = sandbox.repo_dir / ".git" / "index"
    index_before = index.read_bytes()
    worktree_before = worktree_state(sandbox.repo_dir)
    source_refs_before = git(source_repo, "for-each-ref")

    snapshot = collect(sandbox)

    assert snapshot.has_changes is True
    assert index.read_bytes() == index_before
    assert worktree_state(sandbox.repo_dir) == worktree_before
    assert git(source_repo, "for-each-ref") == source_refs_before
    assert git(source_repo, "for-each-ref", "refs/heads/agent") == ""


def test_unresolvable_agent_head_falls_back_to_base_tree(sandbox):
    (sandbox.repo_dir / ".git" / "HEAD").unlink()
    (sandbox.repo_dir / "tracked.txt").write_text("without head\n", encoding="utf-8")

    snapshot = collect(sandbox)

    assert snapshot.agent_head is None
    assert snapshot.agent_commits == ()
    assert snapshot.has_changes is True
    (sandbox.repo_dir / ".git" / "HEAD").write_text(
        f"{sandbox.base_commit}\n", encoding="ascii"
    )
    parents = git(sandbox.repo_dir, "show", "-s", "--format=%P", snapshot.commit)
    assert parents == sandbox.base_commit


def test_unchanged_baseline_submodule_does_not_create_candidate(source_repo, tmp_path):
    base = add_baseline_submodule(source_repo, tmp_path)
    sandbox = create_sandbox(source_repo, base, root=tmp_path / "sandboxes")

    snapshot = collect(sandbox)

    assert snapshot.has_changes is False
    assert snapshot.commit is None
    assert snapshot.files == ()
    assert snapshot.patch == b""


@pytest.mark.plan("A-14-AC1")
def test_submodule_pointer_is_collected_when_gitmodules_ignores_changes(
    source_repo, tmp_path
):
    add_baseline_submodule(source_repo, tmp_path)
    gitmodules = source_repo / ".gitmodules"
    gitmodules.write_text(
        gitmodules.read_text(encoding="utf-8") + "\tignore = all\n",
        encoding="utf-8",
    )
    git(source_repo, "add", ".gitmodules")
    git(source_repo, "commit", "-m", "ignore submodule changes")
    base = git(source_repo, "rev-parse", "HEAD")
    sandbox = create_sandbox(source_repo, base, root=tmp_path / "sandboxes")
    git(
        sandbox.repo_dir,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "update",
        "--init",
        "vendor/lib",
    )
    submodule = sandbox.repo_dir / "vendor" / "lib"
    git(submodule, "config", "user.name", "Submodule Agent")
    git(submodule, "config", "user.email", "agent@example.invalid")
    (submodule / "library.txt").write_text("agent commit\n", encoding="utf-8")
    git(submodule, "add", "library.txt")
    git(submodule, "commit", "-m", "advance submodule")
    agent_head = git(submodule, "rev-parse", "HEAD")

    snapshot = collect(sandbox)

    assert snapshot.has_changes is True
    assert len(snapshot.files) == 1
    assert snapshot.files[0].path == "vendor/lib"
    assert snapshot.files[0].status == "M"
    assert snapshot.files[0].old_mode == "160000"
    assert snapshot.files[0].new_mode == "160000"
    assert f"Subproject commit {agent_head}".encode() in snapshot.patch
    clone = apply_patch(source_repo, snapshot.patch, tmp_path)
    assert git(clone, "write-tree") == snapshot.tree


@pytest.mark.plan("A-14-AC1")
def test_uninitialized_baseline_submodule_with_agent_files_fails_collection(
    source_repo, tmp_path
):
    base = add_baseline_submodule(source_repo, tmp_path)
    sandbox = create_sandbox(source_repo, base, root=tmp_path / "sandboxes")
    (sandbox.repo_dir / "vendor" / "lib" / "new.py").write_text(
        "agent change\n", encoding="utf-8"
    )
    index_before = (sandbox.repo_dir / ".git" / "index").read_bytes()

    with pytest.raises(AgentsCompareError) as error:
        collect(sandbox)

    assert error.value.code == "changed_files_failed"
    assert error.value.details["run_id"] == "RUN-1"
    assert error.value.details["submodule"] == "vendor/lib"
    assert (sandbox.repo_dir / ".git" / "index").read_bytes() == index_before
    assert (sandbox.repo_dir / "vendor" / "lib" / "new.py").read_text(
        encoding="utf-8"
    ) == "agent change\n"


def test_baseline_submodule_is_absent_from_unrelated_file_patch(source_repo, tmp_path):
    base = add_baseline_submodule(source_repo, tmp_path)
    sandbox = create_sandbox(source_repo, base, root=tmp_path / "sandboxes")
    (sandbox.repo_dir / "tracked.txt").write_text("changed outside submodule\n", encoding="utf-8")

    snapshot = collect(sandbox)

    assert snapshot.has_changes is True
    assert [file.path for file in snapshot.files] == ["tracked.txt"]
    assert b"vendor/lib" not in snapshot.patch
    assert b"Subproject commit" not in snapshot.patch


def test_checked_out_baseline_submodule_must_not_have_uncommitted_changes(
    source_repo, tmp_path
):
    base = add_baseline_submodule(source_repo, tmp_path)
    sandbox = create_sandbox(source_repo, base, root=tmp_path / "sandboxes")
    git(
        sandbox.repo_dir,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "update",
        "--init",
        "vendor/lib",
    )

    unchanged = collect(sandbox)
    assert unchanged.has_changes is False

    (sandbox.repo_dir / "vendor" / "lib" / "library.txt").write_text(
        "uncommitted submodule change\n", encoding="utf-8"
    )
    with pytest.raises(AgentsCompareError) as error:
        collect(sandbox)
    assert error.value.code == "changed_files_failed"


def test_ignored_nested_repository_is_skipped_without_failing_collection(sandbox):
    nested = sandbox.repo_dir / "ignored-dir" / "pkg"
    nested.mkdir(parents=True)
    run_git("init", str(nested))
    (nested / "dependency.txt").write_text("ignored dependency\n", encoding="utf-8")

    snapshot = collect(sandbox)

    assert snapshot.has_changes is False
    assert snapshot.files == ()
    assert b"ignored-dir" not in snapshot.patch


def test_tracked_files_in_ignored_nested_repository_are_still_updated(source_repo, tmp_path):
    nested = source_repo / "ignored-dir" / "pkg"
    nested.mkdir(parents=True)
    (nested / "tracked.txt").write_text("baseline\n", encoding="utf-8")
    git(source_repo, "add", "-f", "ignored-dir/pkg/tracked.txt")
    git(source_repo, "commit", "-m", "track file in ignored directory")
    base = git(source_repo, "rev-parse", "HEAD")
    sandbox = create_sandbox(source_repo, base, root=tmp_path / "sandboxes")
    nested_sandbox = sandbox.repo_dir / "ignored-dir" / "pkg"
    run_git("init", str(nested_sandbox))
    (nested_sandbox / "tracked.txt").write_text("changed\n", encoding="utf-8")
    (nested_sandbox / "untracked.txt").write_text("ignored\n", encoding="utf-8")

    snapshot = collect(sandbox)

    assert [file.path for file in snapshot.files] == ["ignored-dir/pkg/tracked.txt"]
    assert b"changed" in snapshot.patch
    assert b"untracked.txt" not in snapshot.patch


def test_nested_repository_preserves_checkout_converted_tracked_files(
    source_repo, tmp_path
):
    (source_repo / ".gitattributes").write_text("*.bat text eol=crlf\n", encoding="utf-8")
    nested = source_repo / "d"
    nested.mkdir()
    (nested / "a.bat").write_bytes(b"first\nsecond\n")
    git(source_repo, "add", ".gitattributes", "d/a.bat")
    git(source_repo, "commit", "-m", "CRLF file in nested directory")
    base = git(source_repo, "rev-parse", "HEAD")
    sandbox = create_sandbox(source_repo, base, root=tmp_path / "sandboxes")
    assert (sandbox.repo_dir / "d" / "a.bat").read_bytes() == b"first\r\nsecond\r\n"
    run_git("init", str(sandbox.repo_dir / "d"))

    snapshot = collect(sandbox)

    assert snapshot.has_changes is False
    assert snapshot.commit is None
    assert snapshot.branch is None
    assert snapshot.files == ()
    assert snapshot.patch == b""


def test_replace_refs_cannot_hide_agent_commits(sandbox):
    git(sandbox.repo_dir, "config", "user.name", "Agent")
    git(sandbox.repo_dir, "config", "user.email", "agent@example.invalid")
    (sandbox.repo_dir / "tracked.txt").write_text("visible despite replace\n", encoding="utf-8")
    git(sandbox.repo_dir, "add", "tracked.txt")
    git(sandbox.repo_dir, "commit", "-m", "agent commit")
    head = git(sandbox.repo_dir, "rev-parse", "HEAD")
    git(sandbox.repo_dir, "replace", sandbox.base_commit, head)

    snapshot = collect(sandbox)

    assert snapshot.agent_head == head
    assert snapshot.agent_commits == (head,)
    assert snapshot.has_changes is True
    assert [file.path for file in snapshot.files] == ["tracked.txt"]
    assert b"visible despite replace" in snapshot.patch
    parents = git(sandbox.repo_dir, "show", "-s", "--format=%P", snapshot.commit)
    assert parents == sandbox.base_commit


@pytest.mark.plan("A-14-AC1")
@pytest.mark.parametrize("committed", [False, True])
def test_nested_repositories_are_flattened_without_executing_their_config(
    sandbox, source_repo, tmp_path, monkeypatch, committed
):
    nested = sandbox.repo_dir / "nested"
    run_git("init", str(nested))
    git(nested, "config", "user.name", "Nested Agent")
    git(nested, "config", "user.email", "nested@example.invalid")
    (nested / ".gitattributes").write_text("*.py filter=agent\n", encoding="utf-8")
    (nested / "f.py").write_text("print('nested')\n", encoding="utf-8")
    (nested / "ignored.tmp").write_text("ignored\n", encoding="utf-8")
    if committed:
        git(nested, "add", ".gitattributes", "f.py")
        git(nested, "commit", "-m", "nested commit")
        git(sandbox.repo_dir, "config", "user.name", "Outer Agent")
        git(sandbox.repo_dir, "config", "user.email", "outer@example.invalid")
        git(sandbox.repo_dir, "add", "nested")
        git(sandbox.repo_dir, "commit", "-m", "record nested gitlink")
        (nested / "f.py").write_text("print('changed after commit')\n", encoding="utf-8")

    marker = tmp_path / "nested-config-marker"
    monkeypatch.setenv("CANDIDATE_TEST_MARKER", str(marker))
    script = tmp_path / "nested-command.sh"
    script.write_text(
        "#!/bin/sh\nprintf 'ran\\n' >> \"$CANDIDATE_TEST_MARKER\"\n/bin/cat\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    git(nested, "config", "core.fsmonitor", str(script))
    git(nested, "config", "filter.agent.clean", str(script))
    run_git("init", str(sandbox.repo_dir / "empty"))
    (sandbox.repo_dir / "tracked.txt").write_text("outer change\n", encoding="utf-8")
    index_before = (sandbox.repo_dir / ".git" / "index").read_bytes()
    nested_config_before = (nested / ".git" / "config").read_bytes()

    snapshot = collect(sandbox)

    assert not marker.exists()
    assert (sandbox.repo_dir / ".git" / "index").read_bytes() == index_before
    assert (nested / ".git" / "config").read_bytes() == nested_config_before
    assert {file.path for file in snapshot.files} == {
        "nested/.gitattributes",
        "nested/f.py",
        "tracked.txt",
    }
    assert all(file.new_mode != "160000" for file in snapshot.files)
    assert b"nested/ignored.tmp" not in snapshot.patch
    assert b"empty" not in snapshot.patch

    clone = apply_patch(source_repo, snapshot.patch, tmp_path)
    assert git(clone, "write-tree") == snapshot.tree
    assert worktree_state(clone) == worktree_state(
        sandbox.repo_dir,
        excluded=("ignored-dir", "nested/ignored.tmp"),
    )


def test_patch_and_manifest_do_not_depend_on_process_cwd(
    sandbox, tmp_path, monkeypatch
):
    (sandbox.repo_dir / "tracked.txt").write_text("cwd independent\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    first = collect(sandbox)
    attributes_dir = tmp_path / "attributes"
    attributes_dir.mkdir()
    (attributes_dir / ".gitattributes").write_text("*.txt binary\n", encoding="utf-8")

    monkeypatch.chdir(attributes_dir)
    second = collect(sandbox)

    assert first.patch == second.patch
    assert first.files == second.files
    assert manifest_bytes(first) == manifest_bytes(second)
    assert first.files[0].binary is False


@pytest.mark.parametrize("name", ["objects", "refs"])
def test_git_metadata_symlinks_are_rejected_before_writing_to_source(
    sandbox, source_repo, name
):
    (sandbox.repo_dir / "tracked.txt").write_text("no source writes\n", encoding="utf-8")
    metadata_path = sandbox.repo_dir / ".git" / name
    metadata_path.rename(sandbox.repo_dir / ".git" / f"{name}-real")
    metadata_path.symlink_to(source_repo / ".git" / name, target_is_directory=True)
    source_refs_before = git(source_repo, "for-each-ref")

    with pytest.raises(AgentsCompareError) as error:
        collect(sandbox)

    assert error.value.code == "changed_files_failed"
    assert git(source_repo, "for-each-ref") == source_refs_before
    assert git(source_repo, "for-each-ref", "refs/heads/agent") == ""


def test_candidate_branch_parent_symlink_is_rejected(sandbox, source_repo):
    (sandbox.repo_dir / "tracked.txt").write_text("no source branch\n", encoding="utf-8")
    agent_refs = sandbox.repo_dir / ".git" / "refs" / "heads" / "agent"
    agent_refs.symlink_to(source_repo / ".git" / "refs" / "heads", target_is_directory=True)

    with pytest.raises(AgentsCompareError) as error:
        collect(sandbox)

    assert error.value.code == "changed_files_failed"
    assert git(source_repo, "for-each-ref", "refs/heads/agent") == ""


def test_git_config_audit_detects_all_symlink_changes(sandbox, tmp_path):
    hooks = sandbox.repo_dir / ".git" / "hooks"
    hooks.mkdir()
    target = tmp_path / "same-content"
    target.write_text("same content\n", encoding="utf-8")
    same = hooks / "same"
    same.write_bytes(target.read_bytes())
    sandbox = replace(sandbox, git_config_digests=_git_config_digests(sandbox.repo_dir))
    same.unlink()
    same.symlink_to(target)
    (hooks / "directory-link").symlink_to(tmp_path, target_is_directory=True)
    (hooks / "dangling").symlink_to(tmp_path / "missing")

    snapshot = collect(sandbox)

    assert snapshot.git_config.changed is True
    assert snapshot.git_config.changed_paths == (
        "hooks/dangling",
        "hooks/directory-link",
        "hooks/same",
    )


def test_candidate_branch_validation_and_missing_git(monkeypatch, tmp_path):
    assert candidate_branch_name("REQ", "TASK", "RUN") == "agent/REQ/TASK/RUN"
    with pytest.raises(AgentsCompareError) as error:
        candidate_branch_name("REQ", "..", "RUN")
    assert error.value.code == "candidate_branch_invalid"

    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    with pytest.raises(AgentsCompareError) as error:
        candidate_branch_name("REQ", "TASK", "RUN")
    assert error.value.code == "git_not_found"

def test_unchanged_files_are_not_restored_in_separate_git_processes(sandbox, monkeypatch):
    (sandbox.repo_dir / "tracked.txt").write_text("one changed file\n", encoding="utf-8")
    checkout_inputs = []
    original_run_git = candidate_module._run_git

    def record_checkout(env, *args, **kwargs):
        if "checkout-index" in args:
            checkout_inputs.append(kwargs["input"])
        return original_run_git(env, *args, **kwargs)

    monkeypatch.setattr(candidate_module, "_run_git", record_checkout)

    snapshot = collect(sandbox)

    assert [file.path for file in snapshot.files] == ["tracked.txt"]
    assert len(checkout_inputs) == 2
    for input_bytes in checkout_inputs:
        assert b"tracked.txt\0" in input_bytes
        assert b"binary.bin" not in input_bytes
        assert b"deleted.txt" not in input_bytes
        assert b"script.sh" not in input_bytes
        assert b"tracked.tmp" not in input_bytes


def test_new_files_are_batched_except_symlinks_and_newline_paths(
    sandbox, source_repo, tmp_path, monkeypatch
):
    for index in range(20):
        (sandbox.repo_dir / f"new-{index}.txt").write_text(f"new {index}\n", encoding="utf-8")
    (sandbox.repo_dir / "line\nbreak.txt").write_text("newline path\n", encoding="utf-8")
    (sandbox.repo_dir / "link").symlink_to("new-0.txt")
    git_calls = []
    original_run_git = candidate_module._run_git

    def record_git(env, *args, **kwargs):
        if "hash-object" in args or "update-index" in args:
            git_calls.append(args)
        return original_run_git(env, *args, **kwargs)

    monkeypatch.setattr(candidate_module, "_run_git", record_git)

    snapshot = collect(sandbox)
    clone = apply_patch(source_repo, snapshot.patch, tmp_path)

    assert sum("hash-object" in args for args in git_calls) == 2
    assert sum("--index-info" in args for args in git_calls) == 1
    assert sum("--cacheinfo" in args for args in git_calls) == 1
    assert worktree_state(clone) == worktree_state(sandbox.repo_dir)


@pytest.mark.plan("A-14-AC1")
def test_batch_paths_preserve_quoted_and_carriage_return_names(
    sandbox, source_repo, tmp_path
):
    contents = {
        "a": b"OTHER\n",
        '"a".txt': b"REAL\n",
        '"x': b"quoted\n",
        "icon": b"plain icon\n",
        "icon\r": b"carriage return icon\n",
    }
    for name, content in contents.items():
        (sandbox.repo_dir / name).write_bytes(content)

    snapshot = collect(sandbox)
    clone = apply_patch(source_repo, snapshot.patch, tmp_path)

    assert {file.path for file in snapshot.files} == set(contents)
    assert worktree_state(clone) == worktree_state(sandbox.repo_dir)
    assert git(clone, "write-tree") == snapshot.tree


def test_only_owner_execute_bit_makes_new_file_executable(sandbox):
    path = sandbox.repo_dir / "group-executable.sh"
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    path.chmod(0o654)

    snapshot = collect(sandbox)

    assert len(snapshot.files) == 1
    assert snapshot.files[0].path == path.name
    assert snapshot.files[0].new_mode == "100644"
    assert git(sandbox.repo_dir, "ls-tree", snapshot.tree, path.name).startswith("100644 blob ")
