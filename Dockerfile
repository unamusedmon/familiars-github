# syntax=docker/dockerfile:1
# Morg's image: slim, non-root, read-only rootfs. Both licenses travel with the build contexts.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    FAMILIARS_DATA_DIR=/data \
    FAMILIARS_GITHUB_HOST=0.0.0.0 \
    FAMILIARS_GITHUB_PORT=8080

COPY --from=familiars-core pyproject.toml README.md LICENSE /tmp/morg/
COPY --from=familiars-core python/familiars /tmp/morg/python/familiars
COPY --from=familiars-core python/morg /tmp/morg/python/morg
COPY . /tmp/familiars-github
RUN pip install --no-cache-dir /tmp/morg /tmp/familiars-github \
    && rm -rf /tmp/morg /tmp/familiars-github \
    && groupadd --gid 10001 familiars \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin familiars \
    && mkdir -p /data /config \
    && chown 10001:10001 /data

USER 10001:10001
WORKDIR /app
VOLUME ["/data"]
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=3).read()"

ENTRYPOINT ["familiars-github"]
CMD ["serve"]
