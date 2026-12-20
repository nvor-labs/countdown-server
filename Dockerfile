# The IP location data the settings page suggests a weather place from (broker/services/geoip.py).
# Data, not code, so it is fetched once on the build machine whatever platform the image is for.
# UV_PYTHON and UV_VERSION are the Python and uv versions in .tool-versions, which the workflows pass in: the ones the
# tests run on.
ARG UV_PYTHON
ARG UV_VERSION
FROM --platform=$BUILDPLATFORM python:${UV_PYTHON}-slim AS fetch
COPY scripts/fetch_geodata.py /

# One stage and one layer per file, each keyed on its version on the server (`fetch_geodata.py versions`, which the
# release and test builds pass in): a build cache keeps a file until it changes there, and the image's layer for it
# with it, so a host pulls the 60 MB DB-IP layer again only when DB-IP publishes a new month. GeoNames' small file
# changes daily. Left empty (a local build), the first download is kept.
FROM fetch AS dbip
ARG DBIP_VERSION
RUN python /fetch_geodata.py dbip /geodata "$DBIP_VERSION"

FROM fetch AS places
ARG PLACES_VERSION
RUN python /fetch_geodata.py places /geodata

# The US ZIP codes' centres, counties and boundaries (the Census's, rarely changed; the boundaries, a 20 MB layer from
# a 66 MB download, only with each census) and New York's subway stations (MTA's static GTFS, a few times a year).
FROM fetch AS zctas
ARG ZCTAS_VERSION
RUN python /fetch_geodata.py zctas /geodata

FROM fetch AS zcta_shapes
ARG ZCTA_SHAPES_VERSION
RUN python /fetch_geodata.py zcta_shapes /geodata

FROM fetch AS mta
ARG MTA_VERSION
RUN python /fetch_geodata.py mta /geodata

# Los Angeles's Metro Rail stations and bus stops (LA Metro's static GTFS): about 650 kB from 24 MB of downloads.
FROM fetch AS lametro
ARG LAMETRO_VERSION
RUN python /fetch_geodata.py lametro /geodata

# The pmtiles CLI (protomaps/go-pmtiles), which the bikes map provider cuts the Bikes tab's maps with
# (broker/services/bikes_map.py). Built from the source of a pinned release (its tag's archive, checked against its
# SHA-256 before it is unpacked; v1.31.2 is commit a3e4951), not the release's own binary: that one is built with Go
# 1.26.1 and modules that Trivy finds 47 fixed HIGH CVEs in (Go's stdlib, x/crypto, x/net, x/text, gRPC, OpenTelemetry's
# SDK, go-jose). So, as caddy/Dockerfile does, it is built with the Go image below (Renovate bumps it) and those modules
# raised to fixed versions, which go.sum and Go's checksum database check. Drop each raise once a go-pmtiles release
# requires that version or later itself. Cross-compiled for the image's architecture on the build machine's. Go's module
# and build caches are cleaned in the same step: left in, they make this layer about 1 GB, which every release then
# downloads from the registry's build cache just to copy the binary out.
FROM --platform=$BUILDPLATFORM golang:1.27.5-trixie AS pmtiles
ARG TARGETARCH
ARG PMTILES_VERSION=1.31.2
ARG PMTILES_COMMIT=a3e4951ea6a0477b784c27c1dcbfd9c130878c5a
ARG PMTILES_SOURCE_SHA256=022386795fae441dd35927e4061daaed8cda7e21ba0a2e2253c8fd0d85bc482f
ENV CGO_ENABLED=0 GOTOOLCHAIN=local
WORKDIR /src
RUN curl -fsSL -o /source.tar.gz "https://github.com/protomaps/go-pmtiles/archive/refs/tags/v${PMTILES_VERSION}.tar.gz" \
    && printf '%s  %s\n' "$PMTILES_SOURCE_SHA256" /source.tar.gz > /source.sha256 \
    && sha256sum --check --strict /source.sha256 \
    && tar -xzf /source.tar.gz --strip-components=1 \
    && go get \
      github.com/go-jose/go-jose/v4@v4.1.6 \
      go.opentelemetry.io/otel/sdk@v1.44.0 \
      golang.org/x/crypto@v0.60.0 \
      golang.org/x/net@v0.64.0 \
      golang.org/x/text@v0.44.0 \
      google.golang.org/grpc@v1.83.2 \
    && go mod tidy \
    && GOOS=linux GOARCH="$TARGETARCH" go build -trimpath \
      -ldflags "-s -w -X main.version=${PMTILES_VERSION} -X main.commit=${PMTILES_COMMIT}" \
      -o /pmtiles/pmtiles . \
    && go clean -cache -modcache

FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv

# The Python .tool-versions pins (UV_PYTHON, above), which the tests run on.
FROM python:${UV_PYTHON}-slim
LABEL org.opencontainers.image.source="https://github.com/nvor-labs/countdown-server"
# Again in this stage, so uv picks that Python too.
ARG UV_PYTHON

# Debian's security fixes the base image hasn't been rebuilt on yet (`.trivyignore` lists none for it), and no pip: the
# app runs from /app/.venv, which uv fills, so the base interpreter's pip (and the copies of msgpack, setuptools and
# urllib3 inside it, which Trivy flags) is never used.
# APT_UPGRADES (a hash of the base image's pending Debian upgrades, from the workflows) rebuilds this layer when one
# ships: without it the build cache kept an upgrade from before a fix, OpenSSL's 3.5.10 among them.
ARG APT_UPGRADES
RUN apt-get update && apt-get upgrade -y --no-install-recommends && rm -rf /var/lib/apt/lists/* \
    && python -m pip uninstall --yes pip

WORKDIR /app

ENV PYTHONUNBUFFERED=1

# The dependencies as uv.lock pins them (no dev or lint group), in /app/.venv. vendor/countdown-api (the store
# contract) is installed editable, so it has to stay where it is. uv is only mounted and keeps no cache, so neither is
# left behind.
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY vendor/countdown-api/ vendor/countdown-api/
COPY pyproject.toml uv.lock ./
RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv uv sync --locked --no-default-groups --no-cache
ENV PATH="/app/.venv/bin:$PATH"

COPY --from=dbip /geodata/ geodata/
COPY --from=places /geodata/ geodata/
COPY --from=zctas /geodata/ geodata/
COPY --from=zcta_shapes /geodata/ geodata/
COPY --from=mta /geodata/ geodata/
COPY --from=lametro /geodata/ geodata/
COPY --from=pmtiles /pmtiles/pmtiles /usr/local/bin/pmtiles
COPY broker/ broker/
COPY wsgi.py gunicorn.conf.py ./

# Not root. The directories its volumes are mounted at are its own, so a new named volume is too; an older one, and the
# database's directory on the host, are handed over by scripts/deploy-context.sh (BROKER_USER). It has a home directory
# because sigstore keeps its trust root there, without which no phone wizard can be verified (clients/attestations.py).
RUN groupadd --system --gid 10002 broker \
    && useradd --system --create-home --uid 10002 --gid broker broker \
    && install -d -o broker -g broker data db-viewer /srv/wizard /srv/bikes-map
USER 10002:10002

# 5000 for everything, 5001 for the internal API only (broker/internal_auth.py), as docker-compose.yml runs it.
EXPOSE 5000 5001

CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--bind", "0.0.0.0:5001", "wsgi:app"]
