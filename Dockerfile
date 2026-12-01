FROM python:3.13-slim

ARG PIP_INDEX_URL=https://artifactory.chrobinson.com/artifactory/api/pypi/pypi/simple
ENV UV_DEFAULT_INDEX=${PIP_INDEX_URL} \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1

COPY --from=ghcr.io/astral-sh/uv:0.12 /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev

RUN useradd --create-home kb && mkdir -p /data/spool /data/models && chown -R kb /data
USER kb

# Pre-download the embedding model so the first search is fast. Best effort: behind a proxy that blocks the
# host, set HF_ENDPOINT to a mirror, or the model is fetched on first use (cached in the models volume).
ARG HF_ENDPOINT
ENV KB_EMBED_CACHE=/data/models HF_HUB_DISABLE_XET=1
RUN HF_ENDPOINT=${HF_ENDPOINT:-https://huggingface.co} /app/.venv/bin/python -c \
    "from fastembed import TextEmbedding; TextEmbedding('BAAI/bge-small-en-v1.5', cache_dir='/data/models')" \
    || echo "model pre-download skipped; it will download on first use"

EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
    CMD ["/app/.venv/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8765/health', timeout=4)"]
CMD ["/app/.venv/bin/kb"]
