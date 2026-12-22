#!/usr/bin/env bash
# Deploys a release to one host from the runner, through the Docker daemon on the host (DOCKER_HOST=ssh://...), without
# running anything on the host: the compose file, the settings and the secrets are read here, and only containers,
# images and the data directory are on the host. Used by deploy-compose.yml (release.yml and promote.yml).
# Usage: deploy-context.sh <target> <tag> <secrets dir>     (target: dev or prod; secrets dir: the openbao-secrets action's output)
#
# The project is called countdown-server. Its directory here is a fixed path, /opt/countdown-server: nothing in
# docker-compose.yml reads the host's filesystem through it (the database is the broker_data volume), but Compose labels
# each container with a hash of its configuration, which may include the paths of the env files, so a path that doesn't
# change keeps a deploy from recreating what it doesn't have to.
#
# DRY_RUN=true pulls the images and prints what `docker compose up` would do, but changes no container, backs nothing up
# and removes no image: to see what a deploy to a host would do before it does it.
#
# The database's pre-migration backup is the app's own (broker/db.py), and the broker's healthcheck is what `--wait`
# waits on, so no command runs inside a container here.
#
# Every release builds all its images, so each deploy recreates every service that runs one (Caddy included: its sites
# are cut off for a few seconds) and leaves alone only what is upstream's, pinned in docker-compose.yml, and unchanged.
set -euo pipefail

target="$1"
tag="$2"
secrets="$3"
: "${DOCKER_HOST:?}"
# The release's compose file and settings: this checkout's unless RELEASE_DIR is another one (the tag being deployed).
release="${RELEASE_DIR:-$(cd "$(dirname "$0")/.." && pwd)}"
dir="${PROJECT_DIR:-/opt/countdown-server}"
BACKUPS_KEPT=5
# The user Pocket ID runs as in its image (since Pocket ID 3), who must own its data volume.
POCKET_ID_USER=65532:65532
# The user the broker and the bikes map provider run as (Dockerfile), who must own what they write.
BROKER_USER=10002:10002
# Where Pocket ID's backups go, on the host (the daemon reads this path there, not on the runner).
host_dir=/opt/countdown-server
host_backups="$host_dir/backups"
dry_run="${DRY_RUN:-false}"

[ -w "$dir" ] || { echo "$dir must exist here and be writable: the project directory is kept at the host's path" >&2; exit 1; }
cd "$dir"
export COMPOSE_PROJECT_NAME=countdown-server

# The project: the compose file, this environment's settings and secrets, and the .env Compose fills the compose file
# from. No secret goes in .env: Compose would copy it into labels, where `docker inspect` shows it. The secrets are in
# the *.env files, which the services list as env_file and Compose reads here and gives the containers.
cp "$release/docker-compose.yml" docker-compose.yml
cp "$release/config/$target.env" settings.env
(umask 077 && cp "$secrets"/*.env .)
edge_owned="$(sed -n 's/^EDGE_OWNED=//p' settings.env)"
db_viewer="$(sed -n 's/^DB_VIEWER=//p' settings.env)"
redis_viewer="$(sed -n 's/^REDIS_VIEWER=//p' settings.env)"
mqtt="$(sed -n 's/^MQTT=//p' settings.env)"
in_cluster="$(sed -n 's/^IN_CLUSTER=//p' settings.env)"
# The compose profiles this environment runs: `edge` where it owns the reverse proxy, `db-viewer` where DB_VIEWER is on,
# `redis-viewer` where REDIS_VIEWER is, `mqtt` where MQTT is.
profiles=""
if [ "$edge_owned" = true ]; then profiles="edge"; fi
if [ "$db_viewer" = true ]; then profiles="${profiles:+$profiles,}db-viewer"; fi
if [ "$redis_viewer" = true ]; then profiles="${profiles:+$profiles,}redis-viewer"; fi
if [ "$mqtt" = true ]; then profiles="${profiles:+$profiles,}mqtt"; fi
(
  umask 077
  # Every version pin the compose file has, at the release's tag.
  # shellcheck disable=SC2016  # the pattern is a literal ${
  grep -o '\${[A-Z_]*_VERSION' docker-compose.yml | cut -c3- | sort -u | sed "s/\$/=$tag/" > .env
  grep -E '^[A-Z][A-Z0-9_]*=' settings.env >> .env
  printf 'COMPOSE_PROFILES=%s\n' "$profiles" >> .env
  # Where the broker runs on the host's cluster, the file that stands in for it here.
  if [ "$in_cluster" = true ]; then
    cp "$release/docker-compose.cluster.yml" docker-compose.cluster.yml
    printf 'COMPOSE_FILE=docker-compose.yml:docker-compose.cluster.yml\n' >> .env
  fi
  if [ "$edge_owned" = true ]; then
    printf 'EDGE_NETWORK_EXTERNAL=false\n' >> .env
  else
    printf 'EDGE_NETWORK_EXTERNAL=true\n' >> .env
  fi
)
echo "Staged $tag for $target ($(docker compose config --services | wc -l | tr -d ' ') services, DOCKER_HOST=${DOCKER_HOST%%://*}://...)"

# WAIT_FOR_IMAGES=true (release.yml's dev deploy): the job starts alongside the builds, so the tailnet, the secrets and
# the staging above are done by the time the images are, and this waits here for this release's tag of every image the
# environment runs to be in the registry. The registry is asked from the runner, not through the host's daemon. A build
# that fails fails the release run anyway; the wait gives up after WAIT_FOR_IMAGES_TIMEOUT seconds.
if [ "${WAIT_FOR_IMAGES:-false}" = true ]; then
  mapfile -t waiting < <(docker compose config --images | grep -F ":$tag" | sort -u)
  deadline=$((SECONDS + ${WAIT_FOR_IMAGES_TIMEOUT:-900}))
  echo "Waiting for ${#waiting[@]} images at $tag"
  while [ "${#waiting[@]}" -gt 0 ]; do
    still=()
    for image in "${waiting[@]}"; do
      env -u DOCKER_HOST docker buildx imagetools inspect "$image" >/dev/null 2>&1 || still+=("$image")
    done
    waiting=("${still[@]}")
    [ "${#waiting[@]}" -eq 0 ] && break
    if [ "$SECONDS" -ge "$deadline" ]; then
      echo "Gave up waiting for: ${waiting[*]}" >&2
      exit 1
    fi
    sleep 5
  done
  echo "Every image is in the registry"
fi

# docker compose commands that pull (pull itself, and up, which pulls again what it thinks is missing) now and then fail
# with containerd's "lease does not exist: not found". Another try works, so this runs the command up to three times, but
# only for that error: anything else (a container that never gets healthy) fails at once, not after three timeouts.
retry_lost_lease() {
  local attempt log
  log="$(mktemp)"
  for attempt in 1 2 3; do
    if "$@" >"$log" 2>&1; then
      cat "$log"
      rm -f "$log"
      return 0
    fi
    cat "$log"
    if ! grep -qF 'lease does not exist' "$log" || [ "$attempt" -eq 3 ]; then
      rm -f "$log"
      return 1
    fi
    echo "Lost a containerd lease (attempt $attempt of 3); trying again"
    sleep 5
  done
}

if [ "$dry_run" != true ] && docker volume inspect pocket_id_data >/dev/null 2>&1; then
  # Pocket ID's data volume holds every user and passkey, so it is copied before each deploy, whether or not Pocket ID
  # changes: a tarball in backups/ on the host (the newest $BACKUPS_KEPT are kept). A copy taken mid-write could be
  # unreadable; the earlier ones are kept. Copy backups/ off the host as well (see "Backups" in the README).
  backup="pocket-id-$tag-$(date -u +%Y%m%dT%H%M%SZ).tar.gz"
  docker run --rm -v pocket_id_data:/data:ro -v "$host_backups:/backup" docker.io/library/alpine:3.22 \
    tar -czf "/backup/$backup" -C /data .
  echo "Backed up Pocket ID's data to backups/$backup"
  docker run --rm -v "$host_backups:/backup" docker.io/library/alpine:3.22 \
    sh -c "ls -1t /backup/pocket-id-*.tar.gz | tail -n +$((BACKUPS_KEPT + 1)) | xargs -r rm -f"
  # Pocket ID 3 runs as $POCKET_ID_USER, not as root, and won't start on a data folder it can't write. Pocket ID 2 wrote
  # it as its PUID (1000), and a restored backup keeps the owners it was taken with, so hand it over on every deploy,
  # after the backup above, but only when something in it has another owner: Pocket ID is still running from the last
  # deploy, and the volume is left alone once it has been handed over.
  # shellcheck disable=SC2016  # expanded by the container's shell
  docker run --rm -v pocket_id_data:/data docker.io/library/alpine:3.22 sh -c \
    'if [ -n "$(find /data \( ! -user "${1%:*}" -o ! -group "${1#*:}" \) | head -n 1)" ]; then
       chown -R "$1" /data && echo "Handed the Pocket ID data volume to $1"
     fi' sh "$POCKET_ID_USER"
fi

retry_lost_lease docker compose pull

if [ "$dry_run" = true ]; then
  echo "Dry run: this is what a deploy would do (containers: Recreate = replaced, Running = left alone)"
  docker compose --dry-run up -d --no-build --pull never
  exit 0
fi

# Only one broker may have the database open. On dev that's the cluster's, so a release from before it moved there, which
# would start one here too, is refused while the cluster's answers (docker-compose.cluster.yml has its address).
if [ "$target" = dev ] && [ "$in_cluster" != true ] &&
  docker run --rm --network host docker.io/library/alpine:3.22 nc -z -w 2 172.17.0.1 15000; then
  echo "The cluster runs dev's broker: turn it off there before deploying $tag, which would start another" >&2
  exit 1
fi

# The broker's image ran as root once, a restored database may have any owner, and the host's directory is made by hand or
# by server-config: hand them all to $BROKER_USER, but only when something in them has another owner. Both services are
# stopped for it, as a broker from an older release, still root, would go on adding files of root's. A named volume that
# doesn't exist yet is left for Compose to make, with the owner the image gives it.
broker_volumes=(-v "$host_dir/data:/volumes/broker_data")
for volume in db_viewer_snapshot countdown_wizard countdown_bikes_map; do
  if docker volume inspect "$volume" >/dev/null 2>&1; then broker_volumes+=(-v "$volume:/volumes/$volume"); fi
done
# shellcheck disable=SC2016  # expanded by the container's shell
not_the_brokers="$(docker run --rm "${broker_volumes[@]}" docker.io/library/alpine:3.22 sh -c \
  'find /volumes -mindepth 1 \( ! -user "${1%:*}" -o ! -group "${1#*:}" \) | head -n 1' sh "$BROKER_USER")"
if [ -n "$not_the_brokers" ]; then
  docker compose stop countdown-server bikes-map-provider
  # shellcheck disable=SC2016
  docker run --rm "${broker_volumes[@]}" docker.io/library/alpine:3.22 sh -c 'chown -R "$1" /volumes/*' sh "$BROKER_USER"
  echo "Handed the broker's data to $BROKER_USER"
fi

# --wait: the step ends once the containers are running, and healthy where they have a healthcheck (Caddy listening on
# 443), so whatever runs after finds them serving, and a container that won't start fails the deploy. The services start
# in the order of their depends_on (Caddy after the socket proxy). --remove-orphans takes down this project's containers
# for services the release no longer has: a renamed service (tinyauth -> countdown-tinyauth) would otherwise leave the
# old one running, and an old and a new Pocket ID would both write to pocket_id_data. --pull never, as the pull above has
# just fetched every image: the release images' pull_policy: always would otherwise make `up` check and pull them all
# again over SSH (about 15s a deploy).
retry_lost_lease docker compose up -d --pull never --wait --wait-timeout 600 --remove-orphans
docker compose ps

# Every release pulls new tags of this project's images, so drop the older ones: of each, keep the tag just deployed and
# the newest other one (to roll back to), and remove the rest along with its untagged layers. Only
# ghcr.io/nvor-labs/countdown-server* is touched, and `docker image rm` refuses an image a container uses, so the
# upstream images (alpine for the backups above) stay, and a countdown deploy running at once on the same host never
# loses an image it has just pulled.
IMAGES_KEPT=2
for repo in $(docker images --format '{{.Repository}}' | grep '^ghcr\.io/nvor-labs/countdown-server' | sort -u); do
  docker images "$repo" --filter dangling=false --format '{{.Repository}}:{{.Tag}}' |
    { grep -vxF "$repo:$tag" || true; } | tail -n +"$IMAGES_KEPT" |
    while read -r old; do
      docker image rm "$old" >/dev/null 2>&1 && echo "Removed old image $old" || true
    done
  docker images "$repo" --filter dangling=true --quiet | xargs -r docker image rm >/dev/null 2>&1 || true
done
