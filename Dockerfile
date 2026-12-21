# syntax=docker/dockerfile:1.7@sha256:a57df69d0ea827fb7266491f2813635de6f17269be881f696fbfdf2d83dda33e
FROM ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 AS uv
FROM python:3.14.11-alpine3.25@sha256:9d944bbbe74e157fd2489f44c5217fdf29c5edde90a11f1a99626570ae0ce193 AS python-upstream

FROM python-upstream AS cpython-stdlib-patch
RUN apk add --no-cache patch=2.8.1-r0
COPY scripts/cpython-stdlib/ /tmp/cpython-stdlib/
RUN --network=none sh /tmp/cpython-stdlib/apply.sh

FROM python-upstream AS base
COPY --from=cpython-stdlib-patch /usr/local/lib/python3.14/http/client.py /usr/local/lib/python3.14/http/client.py
COPY --from=cpython-stdlib-patch /usr/local/lib/python3.14/ssl.py /usr/local/lib/python3.14/ssl.py
# Keep the reviewed SQLite library until Alpine 3.25 offers the same release.
RUN rm -f /usr/local/lib/python3.14/http/__pycache__/client.*.pyc /usr/local/lib/python3.14/__pycache__/ssl.*.pyc \
    && apk add --no-cache busybox=1.38.0-r13 busybox-binsh=1.38.0-r13 ssl_client=1.38.0-r13 \
    && apk add --no-cache --repository=https://dl-cdn.alpinelinux.org/alpine/edge/main sqlite-libs=3.55.0-r0
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH="/app/.venv/bin:$PATH"

FROM base AS dependencies
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1
COPY pyproject.toml uv.lock ./
COPY LICENSE NOTICE.md README.md ./
COPY src ./src
COPY servers ./servers
RUN uv sync --frozen --no-dev \
    && uv --offline --no-cache pip check --python /app/.venv/bin/python

FROM dependencies AS test
RUN apk add --no-cache bash=5.3.9-r2 git=2.56.1-r0 procps-ng=4.0.7-r2
COPY tests ./tests
COPY scripts ./scripts
COPY docs ./docs
COPY .github ./.github
COPY README.md CONTRIBUTING.md server.json ./
COPY Dockerfile .dockerignore .gitignore CHANGELOG.md ./
RUN uv sync --frozen --group dev
CMD ["uv", "run", "--frozen", "--no-sync", "pytest", "tests", "-q"]

FROM base AS runtime
COPY --from=dependencies /app /app
LABEL org.opencontainers.image.source="https://github.com/unibio-intelligence/biomedmcp" \
      org.opencontainers.image.licenses="Apache-2.0" \
      io.modelcontextprotocol.server.name="io.github.unibio-intelligence/biomedmcp"
RUN /usr/local/bin/python -m pip uninstall -y pip \
    && /usr/local/bin/python -c "import ensurepip, os, shutil; shutil.rmtree(os.path.dirname(ensurepip.__file__))" \
    && ! /usr/local/bin/python -c "import ensurepip" 2>/dev/null \
    && ! /usr/local/bin/python -c "import pip" 2>/dev/null \
    && adduser -D -u 10001 ubi
USER ubi
ENV UBI_PROFILE=local UBI_LOCAL_CONTAINER=1 MCP_TRANSPORT=http FASTMCP_SERVER_HOST=0.0.0.0 FASTMCP_SERVER_PORT=8000
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/readyz',timeout=3)"
CMD ["biomedmcp-server", "--transport", "http"]
