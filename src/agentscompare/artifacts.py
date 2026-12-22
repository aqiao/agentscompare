"""Artifact storage manager.

Handles writing run artifacts to .runtime/runs/<run-id>/ with atomic operations,
checksum calculation, and permission control.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path
from typing import NamedTuple

from agentscompare.paths import runtime_root


class ArtifactRecord(NamedTuple):
    """Metadata for a stored artifact."""

    path: Path
    sha256: str
    size_bytes: int


class ArtifactStore:
    """Manages artifact storage for a Run."""

    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        self.run_dir = runtime_root() / "runs" / run_id
        self.run_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    def write(self, name: str, content: bytes | str) -> ArtifactRecord:
        """Write an artifact file atomically with checksum and permissions.

        Args:
            name: Filename within the run directory (e.g. "stdout.log")
            content: Content to write (bytes or str)

        Returns:
            ArtifactRecord with path, sha256, and size

        The write is atomic: a temporary file is written first, then renamed.
        If interrupted, no partial file is left at the target path.
        """
        if isinstance(content, str):
            content = content.encode("utf-8")

        target = self.run_dir / name
        sha256_hash = hashlib.sha256(content).hexdigest()
        size_bytes = len(content)

        # Write to temporary file in the same directory (ensures same filesystem)
        fd, temp_path = tempfile.mkstemp(dir=self.run_dir, prefix=f".{name}.", suffix=".tmp")
        try:
            os.write(fd, content)
            os.close(fd)

            # Set file permissions to 600 (owner read/write only)
            os.chmod(temp_path, 0o600)

            # Atomic rename
            os.rename(temp_path, target)

        except Exception:
            # Clean up temp file on failure
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise

        return ArtifactRecord(path=target, sha256=sha256_hash, size_bytes=size_bytes)

    def read(self, name: str) -> bytes:
        """Read an artifact file.

        Args:
            name: Filename within the run directory

        Returns:
            File content as bytes

        Raises:
            FileNotFoundError: If the artifact does not exist
        """
        return (self.run_dir / name).read_bytes()

    def exists(self, name: str) -> bool:
        """Check if an artifact exists."""
        return (self.run_dir / name).exists()

    def verify(self, name: str, expected_sha256: str) -> bool:
        """Verify an artifact's checksum.

        Args:
            name: Filename within the run directory
            expected_sha256: Expected SHA256 hex digest

        Returns:
            True if checksum matches, False otherwise
        """
        if not self.exists(name):
            return False
        content = self.read(name)
        actual_sha256 = hashlib.sha256(content).hexdigest()
        return actual_sha256 == expected_sha256
