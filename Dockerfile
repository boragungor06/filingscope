# A container that can ingest, build and serve. Deliberately deploy-agnostic:
# the same image runs as a one-shot job (`backfill`, `build`, `export`) or as a
# long-running service (`serve`), so it fits a cron box, a VPS, a container host
# or a CI runner without changing anything.
FROM python:3.12-slim

# uv resolves and installs from the committed lockfile, so a build here matches
# a developer's machine exactly.
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1

# Dependencies first, so editing source does not invalidate the layer.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-install-project --extra mcp

COPY src ./src
COPY scripts ./scripts
RUN uv sync --frozen --extra mcp

# The store and the Layer 0 archive live on a volume: both are large and
# rebuildable, and neither belongs in an image.
VOLUME ["/data"]
ENV FILINGSCOPE_DATA_DIR=/data

# The SEC blocks requests without a declared contact, so this must be supplied
# at run time. There is no sensible default and a wrong one gets an IP banned.
ENV FILINGSCOPE_SEC_USER_AGENT=""

EXPOSE 8000
ENTRYPOINT ["uv", "run", "filingscope"]
CMD ["serve", "--host", "0.0.0.0"]
