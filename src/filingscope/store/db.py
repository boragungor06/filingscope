"""DuckDB connection management and schema bootstrap.

One file, embedded, single-writer / many-reader. That fits the shape of this
workload exactly: a nightly build writes, and every consumer (API, MCP, export)
reads. It also means the whole dataset is a single artefact someone can copy.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from importlib import resources
from pathlib import Path

import duckdb

SCHEMA_VERSION = 1


def schema_sql() -> str:
    return resources.files("filingscope.store").joinpath("schema.sql").read_text("utf-8")


def connect(path: Path | str, *, read_only: bool = False) -> duckdb.DuckDBPyConnection:
    """Open the store, creating and migrating it when opened for writing."""
    path = Path(path)
    if not read_only:
        path.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(path), read_only=read_only)
    if not read_only:
        initialize(con)
    return con


def connect_memory() -> duckdb.DuckDBPyConnection:
    """An initialised in-memory store, for tests."""
    con = duckdb.connect(":memory:")
    initialize(con)
    return con


def initialize(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(schema_sql())
    current = con.execute("SELECT max(version) FROM meta.schema_version").fetchone()
    if current is None or current[0] is None:
        con.execute("INSERT INTO meta.schema_version (version) VALUES (?)", [SCHEMA_VERSION])


@contextmanager
def open_store(path: Path | str, *, read_only: bool = False) -> Iterator[duckdb.DuckDBPyConnection]:
    con = connect(path, read_only=read_only)
    try:
        yield con
    finally:
        con.close()


def rebuild_derived(con: duckdb.DuckDBPyConnection) -> None:
    """Drop Layers 2 and 3 so they can be recomputed from staging.

    Layer 1 and the Layer 0 archive are untouched. This is a routine operation,
    not a migration: parser and normalisation bugs surface for months, and
    amendments keep arriving for roughly six months after a quarter closes.
    """
    for schema in ("mart", "norm"):
        tables = con.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = ?",
            [schema],
        ).fetchall()
        for (name,) in tables:
            con.execute(f'DROP TABLE IF EXISTS {schema}."{name}" CASCADE')
