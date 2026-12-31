# Images for the API, the MCP server and the workers: build with --target api|mcp|worker.
# No secret is read at build time; settings arrive as environment variables at run time.
# Base images are pinned by digest (multi-platform). Update both lines together with the tags.
FROM ghcr.io/astral-sh/uv:0.12.23@sha256:61d393e44e249f2e4b526b6c7ddcecce245946826e608e11c93ad4f5bba55b21 AS uv

FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS build
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /src
COPY pyproject.toml uv.lock ./
COPY packages packages
COPY apps apps
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy
RUN uv sync --frozen --no-dev --all-packages --no-editable --no-cache

FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS runtime
RUN useradd --system --uid 10001 --create-home app && install -d -o app -g app /models
COPY --from=build /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    FASTEMBED_CACHE_PATH=/models
USER 10001:10001
WORKDIR /home/app

# Public models are downloaded while building, so a task does not depend on the model host
# at start-up. BAKE_MODELS=0 leaves them out (smaller image, downloaded on first use).
FROM runtime AS embedder
ARG BAKE_MODELS=1
RUN if [ "$BAKE_MODELS" = 1 ]; then \
      python -c "from rbac_index import FastEmbedEmbedder; FastEmbedEmbedder()"; fi

FROM embedder AS reranker
RUN if [ "$BAKE_MODELS" = 1 ]; then \
      python -c "from rbac_retrieval.rerank import CrossEncoderReranker; CrossEncoderReranker()"; fi

# The ingest worker by default; the ACL worker overrides the command.
FROM embedder AS worker
CMD ["python", "-m", "rbac_ingest", "worker"]

FROM reranker AS api
EXPOSE 8000
CMD ["python", "-m", "rbac_api"]

FROM reranker AS mcp
EXPOSE 8001
CMD ["python", "-m", "rbac_mcp"]
