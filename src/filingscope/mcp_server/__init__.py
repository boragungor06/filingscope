"""MCP server — the same store, addressed by an agent instead of a browser.

Kept separate from the HTTP API because the audiences differ. A website renders
a page and wants stable typed payloads; an agent is answering a question and
wants terse, self-describing text it can reason about without a schema in hand.

Both read the same DuckDB file read-only, and both refuse to describe a
difference between two filings as an observed trade.
"""

from filingscope.mcp_server.server import build_server, main

__all__ = ["build_server", "main"]
