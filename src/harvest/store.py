"""The raw store: every page body received (2xx), compressed, named by its SHA-256. Identical bodies are stored once.

The fetch log in the database says which URL, headers and time each body came with. Together they are what
`harvest reparse` reads, so a parser fixed today can be run over pages fetched weeks ago.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import zstandard


class RawStore:
    def __init__(self, root: Path, level: int = 9) -> None:
        self.root = root
        self._level = level

    def path(self, sha: str) -> Path:
        return self.root / sha[:2] / f"{sha}.zst"

    def put(self, body: bytes) -> str:
        sha = hashlib.sha256(body).hexdigest()
        target = self.path(sha)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(f".tmp{os.getpid()}")
            tmp.write_bytes(zstandard.ZstdCompressor(level=self._level).compress(body))
            tmp.replace(target)  # atomic: a crash never leaves a half-written blob under the real name
        return sha

    def get(self, sha: str) -> bytes:
        try:
            data = self.path(sha).read_bytes()
        except FileNotFoundError:
            raise KeyError(f"raw store has no body {sha[:12]} (looked in {self.path(sha)})") from None
        body = zstandard.ZstdDecompressor().decompress(data)
        if hashlib.sha256(body).hexdigest() != sha:
            raise ValueError(f"raw store body {sha[:12]} is corrupt")
        return body

    def __contains__(self, sha: str) -> bool:
        return self.path(sha).exists()

    def stats(self) -> tuple[int, int]:
        """(blobs, compressed bytes)."""
        files = list(self.root.glob("*/*.zst"))
        return len(files), sum(f.stat().st_size for f in files)
