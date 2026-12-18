FROM victoriametrics/victoria-metrics:v1.158.0
LABEL org.opencontainers.image.source="https://github.com/nvor-labs/countdown-server"

# Alpine's security fixes the base image hasn't been rebuilt on yet (busybox CVE-2026-140044, openssl CVE-2026-107494
# and CVE-2026-124709). APK_UPGRADES (a hash of the base image's pending Alpine upgrades, from the workflows) rebuilds
# this layer when one ships, rather than keeping the build cache's.
ARG APK_UPGRADES
RUN apk upgrade --no-cache

# The vmui dashboards (its Dashboards tab), read from here each time the page loads.
COPY dashboards/ /vmui-dashboards/

# It scrapes nothing: metrics are pushed to it. Otherwise upstream's defaults,
# including the one-month retention. On the container's own address: compose publishes it
# on the host's loopback only and puts it on the edge network, where Caddy is the one way in.
CMD ["-httpListenAddr=0.0.0.0:8428", \
     "-storageDataPath=/victoria-metrics-data", \
     "-vmui.customDashboardsPath=/vmui-dashboards", \
     "-loggerFormat=json"]
