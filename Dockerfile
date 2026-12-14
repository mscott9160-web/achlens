# achlens as a shared MCP server over Streamable HTTP.
#   docker build -t achlens .
#   docker run -p 8000:8000 -e ACHLENS_HTTP_TOKENS="team:$(openssl rand -hex 32)" achlens
# The server refuses to start without a token because it listens beyond loopback.

FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /usr/local/bin/uv
WORKDIR /src
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
# Runtime dependencies pinned exactly as in uv.lock, plus the achlens wheel.
RUN uv export --frozen --no-dev --no-emit-project --no-hashes -o /dist/requirements.txt \
    && uv build --wheel --out-dir /dist

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ACHLENS_HTTP_HOST=0.0.0.0 \
    ACHLENS_HTTP_PORT=8000
COPY --from=build /dist /tmp/dist
RUN pip install --no-cache-dir -r /tmp/dist/requirements.txt \
    && pip install --no-cache-dir --no-deps /tmp/dist/*.whl \
    && rm -rf /tmp/dist \
    && groupadd --system achlens && useradd --system --gid achlens --home-dir /home/achlens achlens
USER achlens
WORKDIR /home/achlens
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).status == 200 else 1)"
ENTRYPOINT ["achlens", "serve", "--transport", "streamable-http"]
