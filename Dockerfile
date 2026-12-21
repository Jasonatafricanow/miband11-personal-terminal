FROM python:3.12-slim

LABEL io.modelcontextprotocol.server.name="io.github.Jasonatafricanow/miband-mcp" \
      org.opencontainers.image.source="https://github.com/Jasonatafricanow/miband11-personal-terminal"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    MIBAND_DATA_DIR=/data

WORKDIR /app

COPY miband-sync/pyproject.toml miband-sync/README.md ./
COPY miband-sync/miband_sync ./miband_sync

# Zero-dep core install by default for fast, portable MCP stdio containers.
# Pass --build-arg INSTALL_BLE=1 for NAS direct Bluetooth builds.
ARG INSTALL_BLE=0
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && if [ "$INSTALL_BLE" = "1" ]; then \
      pip install --no-cache-dir ".[ble]"; \
    else \
      pip install --no-cache-dir "."; \
    fi \
    && useradd --create-home --uid 10001 miband \
    && mkdir -p /data \
    && chown -R miband:miband /data /app

USER miband
VOLUME ["/data"]

ENTRYPOINT ["miband-sync"]
CMD ["mcp-serve"]
