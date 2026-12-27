#!/usr/bin/env bash
# Deploys what countdown-server runs in Docker (docker-compose.yml: Telegraf and the ways between Docker and the host's
# cluster) to one host from the runner, through the Docker daemon on the host (DOCKER_HOST=ssh://...), without running
# anything on the host: the compose file, the settings and the secrets are read here, and only containers, images and
# the backups are on the host. The broker and the rest run on the host's cluster, from nvor-labs/cluster. Used by
# deploy-compose.yml (release.yml).
# Usage: deploy-context.sh <target> <tag> <secrets dir>     (target: dev or prod; secrets dir: the openbao-secrets action's output)
#
# The project is called countdown-server. Its directory here is a fixed path, /opt/countdown-server: nothing in
# docker-compose.yml reads the host's filesystem through it, but Compose labels each container with a hash of its
# configuration, which may include the paths of the env files, so a path that doesn't change keeps a deploy from
# recreating what it doesn't have to.
#
# DRY_RUN=true pulls the images and prints what `docker compose up` would do, but changes no container and backs
# nothing up: to see what a deploy to a host would do before it does it.
#
# Every image is upstream's, pinned in docker-compose.yml, so a deploy leaves alone what hasn't changed since the last.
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
# Where Pocket ID's backups go, on the host (the daemon reads this path there, not on the runner).
host_dir=/opt/countdown-server
host_backups="$host_dir/backups"
dry_run="${DRY_RUN:-false}"

[ -w "$dir" ] || { echo "$dir must exist here and be writable: the project directory is kept at the host's path" >&2; exit 1; }
cd "$dir"
export COMPOSE_PROJECT_NAME=countdown-server

# The project: the compose file, this environment's secrets, and the .env Compose reads its own settings from. No secret
# goes in .env: the secrets are in the *.env files, which the services list as env_file and Compose reads here and
# gives the containers.
cp "$release/docker-compose.yml" docker-compose.yml
# Only one broker may have the database open, and that's the cluster's. A release from before Compose stopped running
# one still has it in its compose file, and would start a second one here, so it is refused.
if grep -q '^  countdown-server:' docker-compose.yml; then
  echo "The cluster runs the broker, and $tag would start another here" >&2
  exit 1
fi
settings="$release/config/$target.env"
(umask 077 && cp "$secrets"/*.env .)
edge_owned="$(sed -n 's/^EDGE_OWNED=//p' "$settings")"
mqtt="$(sed -n 's/^MQTT=//p' "$settings")"
# The compose profiles this environment runs: `mqtt` where MQTT is on.
profiles=""
if [ "$mqtt" = true ]; then profiles="${profiles:+$profiles,}mqtt"; fi
(
  umask 077
  printf 'COMPOSE_PROFILES=%s\n' "$profiles" > .env
  # Whose the Docker network `edge` is: this project's to create, or the host's to join.
  if [ "$edge_owned" = true ]; then
    printf 'EDGE_NETWORK_EXTERNAL=false\n' >> .env
  else
    printf 'EDGE_NETWORK_EXTERNAL=true\n' >> .env
  fi
)
echo "Staged $tag for $target ($(docker compose config --services | wc -l | tr -d ' ') services, DOCKER_HOST=${DOCKER_HOST%%://*}://...)"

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

# --wait: the step ends once the containers are running, and healthy where they have a healthcheck, so a container that
# won't start fails the deploy. The services start in the order of their depends_on (Telegraf after the socket proxy).
# --remove-orphans takes down this project's containers for services the release no longer has: the ones that moved to
# the cluster, say. A service in a profile that is off is not one of those: its container, if an earlier release
# started one, stays as it is. --pull never, as the pull above has just fetched every image.
retry_lost_lease docker compose up -d --pull never --wait --wait-timeout 600 --remove-orphans
docker compose ps
