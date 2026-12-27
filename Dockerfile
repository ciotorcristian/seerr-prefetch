FROM python:3.12.12-slim-bookworm

LABEL org.opencontainers.image.title="seerr-prefetch" \
      org.opencontainers.image.description="Automatically request the next TV season in Seerr based on active Jellyfin playback" \
      org.opencontainers.image.source="https://github.com/ciotorcristian/seerr-prefetch" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

RUN groupadd --gid 1000 seerr-prefetch \
    && useradd --uid 1000 --gid 1000 --no-create-home --shell /usr/sbin/nologin seerr-prefetch

COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir . \
    && rm -rf /root/.cache /tmp/*

USER 1000:1000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-m", "seerr_prefetch.healthcheck"]

ENTRYPOINT ["python", "-m", "seerr_prefetch"]
