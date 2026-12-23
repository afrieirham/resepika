from __future__ import annotations

from typing import Any


def read_limited(response: Any, max_bytes: int, chunk_size: int = 64 * 1024) -> bytes:
    """Read a response until EOF, enforcing a hard maximum byte count."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = response.read(chunk_size)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"Response exceeds limit of {max_bytes} bytes")
        chunks.append(chunk)
    return b"".join(chunks)
