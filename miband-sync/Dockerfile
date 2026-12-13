FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai

WORKDIR /app

COPY pyproject.toml README.md ./
COPY miband_sync ./miband_sync

# Install core package (add --build-arg INSTALL_BLE=1 to include bleak + cryptography)
ARG INSTALL_BLE=1
RUN if [ "$INSTALL_BLE" = "1" ]; then \
      pip install --no-cache-dir ".[ble]"; \
    else \
      pip install --no-cache-dir "."; \
    fi

EXPOSE 8778

CMD ["miband-sync", "serve"]
