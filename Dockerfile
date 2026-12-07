FROM python:3.12-slim AS builder

WORKDIR /build
COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

FROM python:3.12-slim

LABEL org.opencontainers.image.title="papra-streamable-mcp" \
      org.opencontainers.image.description="Lightweight Papra MCP server (streamable HTTP) for AI agents" \
      org.opencontainers.image.version="1.2.0" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN groupadd -r -g 10001 mcp && useradd -r -u 10001 -g mcp -s /usr/sbin/nologin mcp
WORKDIR /app

COPY --from=builder /install /usr/local
COPY src/server.py .

USER 10001:10001
EXPOSE 8001

# stdlib only: avoids importing httpx in a second process on every check
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import os,sys,urllib.request as u; sys.exit(0 if u.urlopen('http://127.0.0.1:%s/health' % os.getenv('MCP_PORT','8001'), timeout=3).status == 200 else 1)"

CMD ["python", "server.py"]
