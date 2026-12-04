#!/bin/bash
# Run ON UNRAID: move the ollama-queue container to the newest image CI published, keeping all of its settings.
#   ./update.sh           refresh this script, pull the image, recreate the container only if a newer image came down
#   ./update.sh --check   pull and report, change nothing
#   ./update.sh --recreate  recreate the container once even when the image is current
# Works for both installs: the Unraid template (Docker tab) and docker compose (docker-compose.yml + .env).
# New images come from CI (queue-pre branch -> tag standby, main -> latest); nothing is built here.
set -euo pipefail
SELF="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"
NAME=${QUEUE_CONTAINER:-ollama-queue}
SRC=https://raw.githubusercontent.com/frindle/llm-offload/main/bin/queue-image/update.sh
CHECK=0
RECREATE=0
for a in "$@"; do case "$a" in --check) CHECK=1;; --recreate) RECREATE=1;; --no-self-update) ;; *) echo "unknown option: $a"; exit 2;; esac; done

# 1. Keep this script current (same idea as git pull in the other update.sh scripts).
case " $* " in *" --no-self-update "*) ;; *)
  if tmp=$(mktemp) && curl -fsSL -m 20 "$SRC" -o "$tmp" 2>/dev/null && head -1 "$tmp" | grep -q '^#!/bin/bash' \
     && ! cmp -s "$tmp" "$SELF"; then
    echo "=== this script changed upstream; using the new copy ==="
    cat "$tmp" > "$SELF"; rm -f "$tmp"; exec "$SELF" --no-self-update "$@"
  fi
  rm -f "${tmp:-}";;
esac

docker inspect "$NAME" >/dev/null 2>&1 || { echo "no container named $NAME"; exit 1; }
IMG=$(docker inspect -f '{{.Config.Image}}' "$NAME")
OLD=$(docker inspect -f '{{.Image}}' "$NAME")
# A compose install follows its .env (QUEUE_IMAGE): pull what compose would run, not the tag the container was
# made from, or a tag changed in .env never takes effect.
CDIR=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' "$NAME")
if [ -n "$CDIR" ] && [ -f "$CDIR/docker-compose.yml" ]; then
  CIMG=$(cd "$CDIR" && { docker compose config --images 2>/dev/null || docker-compose config --images 2>/dev/null; } | grep -m1 'llm-offload-queue' || true)
  [ -n "$CIMG" ] && [ "$CIMG" != "$IMG" ] && { echo "=== compose .env names $CIMG (container was made from $IMG) ==="; IMG=$CIMG; }
fi
case "$IMG" in
  *:pre-*|*@sha256:*) echo "note: $NAME is pinned to one build ($IMG). Set the tag to :standby in its template to follow new builds.";;
esac
# The Settings page owns one file, settings.env, in a folder of its own that is mounted read-write at SETMNT. Docker turns a
# missing bind-mount source into a root-owned directory, so make sure the folder exists, owned by the container user
# (99:100), mode 0700, with settings.env 0600, before any create. Runs as root, on every run. The compose project's own
# .env is never mounted into the container, never chowned and never written here: compose reads it for its own
# configuration (COMPOSE_FILE, image, paths) and the container must not be able to change it.
SETMNT=${QUEUE_SETTINGS_MOUNT:-/home/queue/settings}
as_owner() {   # as_owner CMD... : run as the container user, never as root
  local u=${QUEUE_PUID:-99} g=${QUEUE_PGID:-100}
  if [ "$(id -u)" = "$u" ]; then "$@"
  elif command -v setpriv >/dev/null 2>&1; then setpriv --reuid="$u" --regid="$g" --clear-groups "$@"
  else return 1; fi
}
ensure_settings_dir() {   # ensure_settings_dir HOST_DIR : refuses before changing anything; with --check it only verifies
  local d=$1 f=$1/settings.env
  if [ -L "$d" ]; then echo "ERROR: $d is a symlink; refusing to use it as the settings folder (nothing changed)"; exit 1; fi
  if [ -e "$d" ] && [ ! -d "$d" ]; then echo "ERROR: $d exists and is not a directory (nothing changed)"; exit 1; fi
  if [ -L "$f" ]; then echo "ERROR: $f is a symlink; refusing to use it as the settings file (nothing changed)"; exit 1; fi
  if [ -e "$f" ] && [ ! -f "$f" ]; then echo "ERROR: $f exists and is not a regular file (nothing changed)"; exit 1; fi
  if [ "$CHECK" = 1 ]; then
    [ -d "$d" ] && [ -f "$f" ] || echo "--check: would create $d with settings.env (99:100, 0700/0600)"
    return 0
  fi
  [ -d "$d" ] || { mkdir -m 0700 "$d" && echo "=== created $d ==="; }
  if [ -L "$d" ] || [ -L "$f" ]; then echo "ERROR: $d or $f became a symlink; stopping"; exit 1; fi
  chown -h "${QUEUE_PUID:-99}:${QUEUE_PGID:-100}" "$d" && chmod 0700 "$d" \
    || echo "WARNING: could not set owner/mode on $d"
  # The folder is writable by the container user, so root never runs a path-following call (: >, chmod, chown) on a path
  # inside it: a job in the container could swap settings.env for a symlink between the check and the call. The file is
  # created and chmodded as the container user instead, who can only touch what that user already owns.
  if as_owner sh -c 'umask 077; [ -e "$1" ] || { : > "$1" && echo created; }; [ -L "$1" ] || chmod 0600 "$1"' sh "$f" 2>/dev/null; then
    :
  else
    echo "WARNING: could not create or chmod $f as ${QUEUE_PUID:-99}:${QUEUE_PGID:-100} (this script is not that user and has no setpriv, or that user cannot write $d); the container creates it 0600 on first save"
  fi
}
# A compose install gets the settings-folder mount without a hand edit: when neither docker-compose.yml nor
# docker-compose.override.yml names it, this writes docker-compose.override.yml (never over an existing one; then it
# prints the exact lines to add). Plain `docker compose up -d` in that dir merges the override by itself; nothing here
# passes -f, so `config --images` and `up` both see it.
CSVC=""
[ -n "$CDIR" ] && CSVC=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.service"}}' "$NAME" 2>/dev/null || true)
compose_names_settings() { grep -qs 'home/queue/settings' "$CDIR/docker-compose.yml" "$CDIR/docker-compose.override.yml"; }
# override_plan: none (not a compose install, or no service name) | present (a compose file already mounts it) |
#                write (no override file: one will be written) | manual (an override file exists without the mount)
override_plan() {
  { [ -n "$CDIR" ] && [ -f "$CDIR/docker-compose.yml" ] && [ -n "$CSVC" ]; } || { echo none; return; }
  if compose_names_settings; then echo present
  elif [ -e "$CDIR/docker-compose.override.yml" ]; then echo manual
  else echo write; fi
}
override_lines() {
  printf 'services:\n  %s:\n    volumes:\n      - ./settings:%s:rw\n' "$CSVC" "$SETMNT"
}
write_override() {
  { echo "# Written by update.sh: mounts the queue's settings folder for the web Settings page."
    echo "# Safe to delete if you add the same mount to docker-compose.yml."
    override_lines; } > "$CDIR/docker-compose.override.yml.tmp" && mv "$CDIR/docker-compose.override.yml.tmp" "$CDIR/docker-compose.override.yml"
  echo "=== wrote $CDIR/docker-compose.override.yml (settings folder mount for service $CSVC) ==="
}
OPLAN=$(override_plan)
if [ "$OPLAN" = manual ]; then
  echo "NOTE: $CDIR/docker-compose.override.yml exists without the settings-folder mount; continuing without it."
  echo "      To enable the Settings page, add these lines to it (or to docker-compose.yml), then run this again:"
  override_lines | sed 's/^/      /'
fi
if [ -n "$CDIR" ] && grep -qs 'appdata\.env' "$CDIR/docker-compose.yml" "$CDIR/docker-compose.override.yml"; then
  echo "WARNING: a compose file here still mounts the compose .env into the container (appdata.env). Remove that mount and its"
  echo "         QUEUE_ENV_FILE line: the container must not be able to write the file compose configures itself from."
fi
# Where the settings folder lives on the host: the running container's own mount when it has one, else for a compose
# install the folder the compose file or the override names, else none (the Unraid template: add its "Settings folder" path).
SETHOST=$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "'"$SETMNT"'"}}{{.Source}}{{end}}{{end}}' "$NAME" 2>/dev/null || true)
if [ -z "$SETHOST" ] && [ "$OPLAN" != none ] && [ "$OPLAN" != manual ]; then
  if [ "$OPLAN" = present ] && grep -qs '{QUEUE_APPDATA' "$CDIR/docker-compose.yml"; then
    APPD=$(sed -n 's/^QUEUE_APPDATA=//p' "$CDIR/.env" 2>/dev/null | tail -1 | tr -d "\"'")
    SETHOST="${APPD:-$CDIR}/settings"
  else
    SETHOST="$CDIR/settings"
  fi
fi
[ -n "$SETHOST" ] && ensure_settings_dir "$SETHOST"
# Is the settings folder mounted in the running container? (A compose install that names it, or that will get the
# override above, but whose container was created before that, needs one recreate even when the image has not changed.)
settings_mount_missing() {
  case "$OPLAN" in present|write) ;; *) return 1;; esac
  ! docker inspect -f '{{range .Mounts}}{{.Destination}}{{"\n"}}{{end}}' "$NAME" | grep -qx "$SETMNT"
}
rev() { docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}} built {{.Created}}' "$1" 2>/dev/null | cut -c1-60; }
echo "=== running: $(rev "$OLD") ==="

# 2. Pull.
echo "=== pull $IMG ==="
docker pull -q "$IMG" >/dev/null
NEW=$(docker image inspect -f '{{.Id}}' "$IMG")
MOUNT_MISSING=0
settings_mount_missing && MOUNT_MISSING=1
if [ "$NEW" = "$OLD" ] && [ "$MOUNT_MISSING" = 0 ] && [ "$RECREATE" = 0 ]; then
  echo "=== already on the newest image ==="
  docker ps -a --filter "name=^${NAME}\$" --format '{{.Names}}  {{.Status}}'
  exit 0
fi
if [ "$NEW" = "$OLD" ] && [ "$MOUNT_MISSING" = 1 ]; then
  echo "=== same image, but the container has no settings-folder mount ($SETMNT): recreating to add it ==="
elif [ "$NEW" = "$OLD" ]; then
  echo "=== same image; recreating once because of --recreate ==="
else
  echo "=== newer image: $(rev "$NEW") ==="
fi
[ "$CHECK" = 1 ] && { echo "--check: not recreating"; exit 0; }

# 3. Recreate with the same settings.
DIR=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' "$NAME")
if [ -n "$DIR" ] && [ -f "$DIR/docker-compose.yml" ]; then
  echo "=== recreate (compose) ==="
  [ "$OPLAN" = write ] && write_override
  FR=""; [ "$RECREATE" = 1 ] && FR="--force-recreate"
  if docker compose version >/dev/null 2>&1; then (cd "$DIR" && docker compose up -d $FR)
  else (cd "$DIR" && docker-compose up -d $FR); fi
else
  U=/usr/local/emhttp/plugins/dynamix.docker.manager/scripts/update_container
  if [ -x "$U" ]; then
    echo "=== recreate (Unraid template) ==="
    # The template's "Settings folder" path is checked above (ensure_settings_dir) when the container has it mounted.
    "$U" "$NAME"
  else
    echo "The new image is pulled. Finish in the Unraid Docker tab: $NAME > Apply update."
    exit 0
  fi
fi

# 4. Wait for the health check (up to 3 min).
echo "=== waiting for healthy ==="
for _ in $(seq 1 36); do
  s=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$NAME" 2>/dev/null || echo gone)
  case "$s" in healthy|running) break;; unhealthy|exited|dead|gone) break;; esac
  sleep 5
done
echo "=== done: $(rev "$(docker inspect -f '{{.Image}}' "$NAME")") ==="
docker ps -a --filter "name=^${NAME}\$" --format '{{.Names}}  {{.Status}}'
case "$s" in healthy|running) ;; *) echo "NOT healthy ($s): docker logs --tail 40 $NAME"; exit 1;; esac
