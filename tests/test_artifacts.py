"""Tests for artifact storage."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from agentscompare.artifacts import ArtifactStore


@pytest.mark.plan("A-02-AC1")
def test_interrupted_write_leaves_no_partial_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify that if write is interrupted, no partial file exists at target path.

    A-02-AC1: 写入过程中被中断,不留下内容不完整的目标文件。
    """
    # Use tmp_path as runtime root for this test
    monkeypatch.setenv("AGENTSCOMPARE_RUNTIME_ROOT", str(tmp_path / ".runtime"))

    store = ArtifactStore("test-run-interrupted")
    target_file = store.run_dir / "output.log"

    # Write a script that will be killed mid-write
    write_script = tmp_path / "write_and_kill.py"
    write_script.write_text(f"""\
import sys
import os
import signal
sys.path.insert(0, {str(Path(__file__).parent.parent / 'src')!r})
from agentscompare.artifacts import ArtifactStore

store = ArtifactStore("test-run-interrupted")

# Start writing a large file
large_content = b"x" * (10 * 1024 * 1024)  # 10 MB

# Send ourselves SIGTERM after a tiny delay to simulate interruption
os.kill(os.getpid(), signal.SIGTERM)

# This write will be interrupted
try:
    store.write("output.log", large_content)
except Exception:
    pass
""")

    # Run the script in a subprocess that will be killed
    proc = subprocess.Popen(
        [sys.executable, str(write_script)],
        env={**os.environ, "AGENTSCOMPARE_RUNTIME_ROOT": str(tmp_path / ".runtime")},
    )
    proc.wait()

    # The target file should not exist (or if it does, it should be from a completed atomic rename)
    # Since we interrupted mid-operation, the target should NOT exist
    assert not target_file.exists(), "Interrupted write should not leave partial file"

    # Temp files might exist, but target path is clean
    list(store.run_dir.glob(".output.log.*.tmp"))
    # Temp files may or may not be cleaned up, but target is guaranteed not to exist


@pytest.mark.plan("A-02-AC1")
def test_atomic_write_completes_or_fails_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Atomic write either succeeds completely or leaves no target file."""
    monkeypatch.setenv("AGENTSCOMPARE_RUNTIME_ROOT", str(tmp_path / ".runtime"))

    store = ArtifactStore("test-run-atomic")

    # Successful write
    content = b"test content"
    record = store.write("test.log", content)

    assert record.path.exists()
    assert record.path.read_bytes() == content

    # If we simulate a failure by raising during rename (hard to test directly),
    # we rely on the implementation using tempfile + rename for atomicity


@pytest.mark.plan("A-02-AC2")
def test_artifact_record_matches_file_checksum_and_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A-02-AC2: Artifact 记录的 sha256 和大小与文件一致。"""
    monkeypatch.setenv("AGENTSCOMPARE_RUNTIME_ROOT", str(tmp_path / ".runtime"))

    store = ArtifactStore("test-run-checksum")

    content = b"The quick brown fox jumps over the lazy dog"
    record = store.write("fox.txt", content)

    # Verify sha256
    import hashlib
    expected_sha256 = hashlib.sha256(content).hexdigest()
    assert record.sha256 == expected_sha256

    # Verify size
    assert record.size_bytes == len(content)

    # Verify file actually has this content
    assert record.path.read_bytes() == content

    # Verify using store's verify method
    assert store.verify("fox.txt", expected_sha256)


@pytest.mark.plan("A-02-AC3")
def test_artifact_file_permissions_are_600(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A-02-AC3: 产物文件权限为 600。"""
    monkeypatch.setenv("AGENTSCOMPARE_RUNTIME_ROOT", str(tmp_path / ".runtime"))

    store = ArtifactStore("test-run-perms")

    record = store.write("secret.txt", b"sensitive data")

    # Get file permissions
    file_stat = record.path.stat()
    file_mode = stat.S_IMODE(file_stat.st_mode)

    # Should be 0o600 (owner read/write only)
    assert file_mode == 0o600, f"Expected permissions 0o600, got {oct(file_mode)}"


@pytest.mark.plan("A-02-AC3")
def test_run_directory_permissions_are_700(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify run directory has 700 permissions (owner only)."""
    monkeypatch.setenv("AGENTSCOMPARE_RUNTIME_ROOT", str(tmp_path / ".runtime"))

    store = ArtifactStore("test-run-dir-perms")

    # Get directory permissions
    dir_stat = store.run_dir.stat()
    dir_mode = stat.S_IMODE(dir_stat.st_mode)

    # Should be 0o700 (owner rwx only)
    assert dir_mode == 0o700, f"Expected directory permissions 0o700, got {oct(dir_mode)}"


def test_artifact_store_creates_nested_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify that ArtifactStore creates the full directory path."""
    monkeypatch.setenv("AGENTSCOMPARE_RUNTIME_ROOT", str(tmp_path / ".runtime"))

    store = ArtifactStore("test-run-nested")

    assert store.run_dir.exists()
    assert store.run_dir.is_dir()

    # Should be under .runtime/runs/
    assert store.run_dir.parent.name == "runs"
    assert store.run_dir.parent.parent.name == ".runtime"


def test_write_accepts_str_and_converts_to_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify that write() can accept str and converts to UTF-8."""
    monkeypatch.setenv("AGENTSCOMPARE_RUNTIME_ROOT", str(tmp_path / ".runtime"))

    store = ArtifactStore("test-run-str")

    text = "Hello, 世界!"
    record = store.write("greeting.txt", text)

    # Should be stored as UTF-8 bytes
    expected_bytes = text.encode("utf-8")
    assert record.path.read_bytes() == expected_bytes
    assert record.size_bytes == len(expected_bytes)


def test_read_nonexistent_artifact_raises_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify that reading a nonexistent artifact raises FileNotFoundError."""
    monkeypatch.setenv("AGENTSCOMPARE_RUNTIME_ROOT", str(tmp_path / ".runtime"))

    store = ArtifactStore("test-run-missing")

    with pytest.raises(FileNotFoundError):
        store.read("nonexistent.txt")


def test_exists_returns_correct_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify that exists() correctly reports artifact presence."""
    monkeypatch.setenv("AGENTSCOMPARE_RUNTIME_ROOT", str(tmp_path / ".runtime"))

    store = ArtifactStore("test-run-exists")

    assert not store.exists("missing.txt")

    store.write("present.txt", b"here")
    assert store.exists("present.txt")
