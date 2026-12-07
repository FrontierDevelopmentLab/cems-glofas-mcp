# syntax=docker/dockerfile:1.7

FROM python:3.12-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    VIRTUAL_ENV=/opt/venv

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libeccodes-dev \
    && rm -rf /var/lib/apt/lists/*

RUN python -m venv "${VIRTUAL_ENV}"
ENV PATH="${VIRTUAL_ENV}/bin:${PATH}"

WORKDIR /build
COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --upgrade pip && pip install .


FROM python:3.12-slim AS runtime

LABEL org.opencontainers.image.title="glofas-mcp" \
      org.opencontainers.image.description="Local MCP server exposing Copernicus CEMS GloFAS forecast services (cems-glofas-forecast)" \
      org.opencontainers.image.source="https://github.com/FrontierDevelopmentLab/cems-glofas-mcp" \
      org.opencontainers.image.licenses="Apache-2.0"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    VIRTUAL_ENV=/opt/venv \
    PATH="/opt/venv/bin:${PATH}" \
    HOME=/home/mcp \
    GLOFAS_CACHE_DIR=/data/cache

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    libeccodes0 \
    libeccodes-data \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd --gid 1000 mcp \
    && useradd --uid 1000 --gid 1000 --create-home --home-dir /home/mcp --shell /usr/sbin/nologin mcp \
    && mkdir -p /data/cache /home/mcp \
    && chown -R mcp:mcp /data/cache /home/mcp \
    && chmod 777 /data/cache

COPY --from=builder /opt/venv /opt/venv
RUN chmod -R a+rX /opt/venv /home/mcp

WORKDIR /home/mcp
USER mcp

ENTRYPOINT ["glofas-mcp"]
