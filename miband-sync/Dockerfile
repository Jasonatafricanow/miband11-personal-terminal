FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai

WORKDIR /app

COPY pyproject.toml README.md ./
COPY miband_sync ./miband_sync

# Install core package (add --build-arg INSTALL_BLE=1 to include bleak + cryptography)
ARG INSTALL_BLE=1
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

EXPOSE 8778

CMD ["miband-sync", "serve"]
