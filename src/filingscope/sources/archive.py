"""Layer 0 — the raw archive.

Every byte we fetch is stored here verbatim, keyed by source URL. Nothing above
this layer is allowed to re-fetch something the archive already holds, and every
higher layer must be rebuildable from it. Parser bugs surface for months after a
quarter closes; being able to reparse from disk instead of re-crawling the SEC is
what makes that survivable.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path


def _key_for(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class ArchivedResponse:
    """A response served from — or just written to — the raw archive."""

    url: str
    content: bytes
    status_code: int
    fetched_at: datetime
    from_cache: bool
    path: Path

    def text(self, encoding: str = "utf-8") -> str:
        return self.content.decode(encoding, errors="replace")


class RawArchive:
    """Content-addressed store of fetched bytes plus their retrieval metadata.

    Layout keeps directories shallow enough for a filesystem to stay quick with
    hundreds of thousands of entries:

        <root>/<aa>/<bb>/<sha256>.body
        <root>/<aa>/<bb>/<sha256>.meta.json
    """

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _paths(self, url: str) -> tuple[Path, Path]:
        key = _key_for(url)
        d = self.root / key[:2] / key[2:4]
        return d / f"{key}.body", d / f"{key}.meta.json"

    def has(self, url: str) -> bool:
        body, meta = self._paths(url)
        return body.exists() and meta.exists()

    def get(self, url: str) -> ArchivedResponse | None:
        body_path, meta_path = self._paths(url)
        if not (body_path.exists() and meta_path.exists()):
            return None
        try:
            meta = json.loads(meta_path.read_text("utf-8"))
        except (OSError, json.JSONDecodeError):
            # A torn write from an interrupted run. Treat as a miss so the
            # caller refetches and overwrites cleanly.
            return None
        return ArchivedResponse(
            url=meta.get("url", url),
            content=body_path.read_bytes(),
            status_code=int(meta.get("status_code", 200)),
            fetched_at=datetime.fromisoformat(meta["fetched_at"]),
            from_cache=True,
            path=body_path,
        )

    def put(
        self,
        url: str,
        content: bytes,
        *,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        fetched_at: datetime | None = None,
    ) -> ArchivedResponse:
        body_path, meta_path = self._paths(url)
        body_path.parent.mkdir(parents=True, exist_ok=True)
        stamp = fetched_at or datetime.now(UTC)

        _atomic_write(body_path, content)
        _atomic_write(
            meta_path,
            json.dumps(
                {
                    "url": url,
                    "status_code": status_code,
                    "fetched_at": stamp.isoformat(),
                    "content_length": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "headers": headers or {},
                },
                indent=2,
            ).encode("utf-8"),
        )
        return ArchivedResponse(
            url=url,
            content=content,
            status_code=status_code,
            fetched_at=stamp,
            from_cache=False,
            path=body_path,
        )


def _atomic_write(path: Path, data: bytes) -> None:
    """Write via a temp file + rename so a crash can never leave a half file.

    A truncated body that still looks present is worse than a miss: it would be
    reparsed silently and produce wrong numbers.
    """
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
