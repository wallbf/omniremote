ARG BUILD_FROM
FROM ${BUILD_FROM}

RUN apt-get update \
    && apt-get install -y --no-install-recommends bluez dbus libusb-1.0-0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY . /app
RUN pip install --no-cache-dir --break-system-packages /app/wheels/omniremote-*.whl "bumble==0.0.236"

COPY run.sh /run.sh
RUN chmod 0755 /run.sh

CMD ["/run.sh"]
