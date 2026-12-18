# caddy-docker-proxy: Caddy with the plugin that builds its config from Docker labels (docker-compose.yml). Both
# versions are pinned, so Renovate's bump is what changes them: until then each release's build comes from the build
# cache in the registry (release.yml) instead of compiling Caddy again. No DNS plugin: certificates come from the HTTP
# challenge, the records are DNS-only (infra/cloudflare).
FROM caddy:2.11.9-builder AS builder
# golang.org/x/net raised past what Caddy 2.11.9 requires (v0.60.0) to v0.64.0, which fixes CVE-2026-78661 (a DoS in
# x/net/html), CVE-2026-97044 (a DoS through DNS label lengths) and CVE-2026-97047 (a DoS through a backend's
# trailers). github.com/klauspost/compress raised past v1.20.1 to v1.20.5, which fixes CVE-2026-116591 (a DoS in its
# zstd decoder). Drop each --replace once a Caddy release requires that version or later itself.
RUN xcaddy build --with github.com/lucaslorentz/caddy-docker-proxy/v2@v2.13.1 \
    --replace golang.org/x/net=golang.org/x/net@v0.64.0 \
    --replace github.com/klauspost/compress=github.com/klauspost/compress@v1.20.5

FROM caddy:2.11.9-alpine
LABEL org.opencontainers.image.source="https://github.com/nvor-labs/countdown-server"
# Alpine's security fixes the base image hasn't been rebuilt on yet (busybox CVE-2026-140044, openssl CVE-2026-107494
# and CVE-2026-124709). APK_UPGRADES (a hash of the base image's pending Alpine upgrades, from the workflows) rebuilds
# this layer when one ships, rather than keeping the build cache's.
ARG APK_UPGRADES
RUN apk upgrade --no-cache
COPY --from=builder /usr/bin/caddy /usr/bin/caddy

# caddy as the entrypoint, like the other infra images, so CI's check is just `docker run --rm <image> <args>`. The
# default command is the plugin's: watch Docker (through DOCKER_HOST, the socket proxy) and serve what the labels say.
ENTRYPOINT ["caddy"]
CMD ["docker-proxy"]
