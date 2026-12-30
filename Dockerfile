FROM python:3.13-slim

WORKDIR /app

# Install system dependencies
RUN apt-get update \
    && apt-get upgrade -y \
    && apt-get install -y \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Copy standalone uv binary instead of bootstrapping via system pip,
# and remove unused system pip to avoid retaining vendored CVEs in the base image.
COPY --from=ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 /uv /usr/local/bin/uv
RUN python -m pip uninstall -y pip && rm -rf /usr/local/lib/python*/site-packages/pip* /usr/local/bin/pip*

COPY . .

# Install Python dependencies using uv sync
# --extra otel ships the OpenTelemetry SDK/exporter so tracing can be enabled at
# runtime via OTEL_* env vars; it stays a no-op unless an OTLP endpoint is set.
# --extra valkey backs WORKSPACE_MCP_OAUTH_PROXY_STORAGE_BACKEND=valkey.
RUN uv sync --frozen --no-dev --extra disk --extra otel --extra valkey

# Create non-root user for security
RUN useradd --create-home --shell /bin/bash app \
    && chown -R app:app /app

# Give read and write access to the store_creds volume
RUN mkdir -p /app/store_creds \
    && chown -R app:app /app/store_creds \
    && chmod 755 /app/store_creds

USER app

# Expose port (use default of 8000 if PORT not set)
EXPOSE 8000
# Expose additional port if PORT environment variable is set to a different value
ARG PORT
EXPOSE ${PORT:-8000}

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD sh -c 'curl -f http://localhost:${PORT:-8000}/health || exit 1'

# Set environment variables for Python startup args
ENV TOOL_TIER=""
ENV TOOLS=""

# Return freed blocks of 128 KiB and larger to the OS; glibc otherwise raises
# this threshold at runtime and keeps them, so resident memory only grows.
ENV MALLOC_MMAP_THRESHOLD_=131072

# Use entrypoint for the base command and CMD for args
ENTRYPOINT ["/bin/sh", "-c"]
CMD ["exec /app/.venv/bin/python main.py --transport streamable-http ${TOOL_TIER:+--tool-tier \"$TOOL_TIER\"} ${TOOLS:+--tools $TOOLS}"]
