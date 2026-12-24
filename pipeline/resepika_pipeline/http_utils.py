from __future__ import annotations

from typing import Any, Iterator


BROWSER_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


def iter_bounded(
    response: Any, max_bytes: int, chunk_size: int = 64 * 1024
) -> Iterator[bytes]:
    """Yield response chunks until EOF, enforcing a hard maximum byte count."""
    total = 0
    while True:
        chunk = response.read(chunk_size)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"Response exceeds limit of {max_bytes} bytes")
        yield chunk


def read_limited(response: Any, max_bytes: int, chunk_size: int = 64 * 1024) -> bytes:
    """Read a response until EOF, enforcing a hard maximum byte count."""
    return b"".join(iter_bounded(response, max_bytes, chunk_size))
