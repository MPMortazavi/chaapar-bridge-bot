FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 BRIDGE_DB=/data/bridge.sqlite3
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY chaapy_bridge ./chaapy_bridge
RUN pip install ".[socks]" && useradd -m bridge && mkdir /data && chown bridge /data
USER bridge
VOLUME ["/data"]
# mount the config at /config/config.toml and pass TELEGRAM_TOKEN / CHAAPAR_TOKEN as env vars
CMD ["chaapy-bridge", "-c", "/config/config.toml"]
