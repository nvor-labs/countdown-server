# sqlite-web (https://github.com/coleifer/sqlite-web): a browser view of the broker's SQLite database, for dev/QA only
# (the compose profile `db-viewer`, which config/<environment>.env's DB_VIEWER turns on). Upstream publishes only an
# unversioned `latest` image, so it is built here from PyPI, pinned with hashes in requirements.txt
# (`uv pip compile --generate-hashes requirements.in -o requirements.txt` to bump it).
# UV_PYTHON is .tool-versions' Python, which the workflows pass in.
ARG UV_PYTHON
FROM python:${UV_PYTHON}-slim
LABEL org.opencontainers.image.source="https://github.com/nvor-labs/countdown-server"

# Debian's security fixes the base image hasn't been rebuilt on yet, then sqlite-web, then pip goes: nothing runs it
# after the install, and Trivy flags the copies of msgpack, setuptools and urllib3 inside it.
COPY requirements.txt /tmp/requirements.txt
# APT_UPGRADES (a hash of the base image's pending Debian upgrades, from the workflows) rebuilds this layer when one
# ships: without it the build cache kept an upgrade from before a fix, OpenSSL's 3.5.10 among them.
ARG APT_UPGRADES
RUN apt-get update && apt-get upgrade -y --no-install-recommends && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt && rm /tmp/requirements.txt \
    && python -m pip uninstall --yes pip \
    && useradd --system --no-create-home --uid 10001 --user-group sqlite-web

# Not root. /app/data/broker.db is the copy of the database the broker makes for it (broker/services/db_viewer.py, the
# db_viewer_snapshot volume), readable by everyone: the live database is in WAL mode, which this user couldn't read on
# a read-only mount, as it can't write the -shm file every WAL reader needs.
USER 10001:10001

EXPOSE 8080

# Read-only: the database is opened with mode=ro (compose mounts it read-only as well), so the query tab can't write.
# On the container's own address: Caddy reaches it over the edge network, behind the login, and nothing is published.
# Werkzeug's own server, which is enough for a few people looking.
ENTRYPOINT ["sqlite_web"]
CMD ["--host", "0.0.0.0", "--port", "8080", "--no-browser", "--read-only", "/app/data/broker.db"]
