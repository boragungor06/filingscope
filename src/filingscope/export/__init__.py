"""Static snapshots — the integration path that needs no backend.

A consumer that reads files at build time has no service to deploy, no uptime to
worry about, and no way to be rate-limited. For a site that rebuilds when the
data changes — which is once a quarter, plus a tail of amendments — that is the
whole integration.

Two formats, because they answer different questions:

* **Parquet** for the full tables. Columnar, typed, and readable by DuckDB,
  pandas, polars, Arrow and every warehouse, so a consumer can run their own
  queries without reimplementing anything here.
* **JSON** per manager, for a site that renders a page per fund and wants to
  read exactly one file to do it.

Every JSON payload carries its own disclosure block. That is deliberate: the
staleness window, the coverage caveat and the option-basis warning are
correctness features, and a consumer that only ever reads the JSON must not have
to know to look somewhere else for them.
"""

from filingscope.export.snapshot import (
    SNAPSHOT_VERSION,
    ExportReport,
    export_all,
    export_json,
    export_parquet,
    manifest,
)

__all__ = [
    "SNAPSHOT_VERSION",
    "ExportReport",
    "export_all",
    "export_json",
    "export_parquet",
    "manifest",
]
