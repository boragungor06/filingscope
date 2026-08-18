from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from filingscope.sources.archive import RawArchive

URL = "https://www.sec.gov/Archives/edgar/data/1067983/000095012325000123/infotable.xml"


def test_miss_returns_none(tmp_path: Path) -> None:
    assert RawArchive(tmp_path).get(URL) is None
    assert RawArchive(tmp_path).has(URL) is False


def test_round_trip_preserves_bytes(tmp_path: Path) -> None:
    archive = RawArchive(tmp_path)
    payload = b"<infoTable><cusip>037833100</cusip></infoTable>"

    written = archive.put(URL, payload)
    assert written.from_cache is False

    read = archive.get(URL)
    assert read is not None
    assert read.content == payload
    assert read.from_cache is True
    assert read.url == URL
    assert archive.has(URL)


def test_metadata_records_provenance(tmp_path: Path) -> None:
    archive = RawArchive(tmp_path)
    stamp = datetime(2026, 5, 15, 16, 0, tzinfo=UTC)
    archive.put(
        URL,
        b"body",
        status_code=200,
        headers={"content-type": "text/xml"},
        fetched_at=stamp,
    )

    meta_files = list(tmp_path.rglob("*.meta.json"))
    assert len(meta_files) == 1
    meta = json.loads(meta_files[0].read_text())

    assert meta["url"] == URL
    assert meta["status_code"] == 200
    assert meta["content_length"] == 4
    assert meta["fetched_at"] == stamp.isoformat()
    assert meta["headers"]["content-type"] == "text/xml"
    # sha256 of the body lets a later integrity sweep detect bit rot.
    assert meta["sha256"] == "230d8358dc8e8890b4c58deeb62912ee2f20357ae92a5cc861b98e68fe31acb5"


def test_distinct_urls_do_not_collide(tmp_path: Path) -> None:
    archive = RawArchive(tmp_path)
    a = "https://www.sec.gov/Archives/edgar/data/1/a/infotable.xml"
    b = "https://www.sec.gov/Archives/edgar/data/2/b/infotable.xml"
    archive.put(a, b"AAA")
    archive.put(b, b"BBB")
    assert archive.get(a).content == b"AAA"  # type: ignore[union-attr]
    assert archive.get(b).content == b"BBB"  # type: ignore[union-attr]


def test_torn_metadata_reads_as_a_miss(tmp_path: Path) -> None:
    """A crash mid-write must not surface a half-written entry as valid cache."""
    archive = RawArchive(tmp_path)
    archive.put(URL, b"body")
    meta_path = next(tmp_path.rglob("*.meta.json"))
    meta_path.write_text("{ truncated")

    assert archive.get(URL) is None


def test_put_overwrites_in_place(tmp_path: Path) -> None:
    archive = RawArchive(tmp_path)
    archive.put(URL, b"old")
    archive.put(URL, b"new")
    assert archive.get(URL).content == b"new"  # type: ignore[union-attr]
    assert len(list(tmp_path.rglob("*.body"))) == 1
