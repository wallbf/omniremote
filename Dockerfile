FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends bluez dbus libusb-1.0-0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY omniremote ./omniremote
RUN pip install --no-cache-dir ".[ble]"

VOLUME ["/data", "/share"]
EXPOSE 8787

ENTRYPOINT ["omniremote"]
CMD ["serve", "--config", "/data/config.yaml"]
