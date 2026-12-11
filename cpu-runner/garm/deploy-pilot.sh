#!/bin/bash
# Deploy the GARM pilot as a SIDECAR container next to dispatch-cpu-runner. Run as root on the Unraid host (submit as a root job).
#
#   deploy-pilot.sh [deploy|status|rollback]        (default: deploy)
#
# The host has no python3: anything Python goes through `docker exec`. The old runner is only READ (docker inspect of its image,
# mounts and env); it is never stopped, recreated, reconfigured, and ci_max_vms is never touched. Output is states and numbers only:
# no tokens, addresses, user names, key paths or command output from garm-cli init/credentials.
# Idempotent: every step checks before it acts; anything it overwrites is first copied to $APPDATA/backup/<timestamp>/.
set -euo pipefail

GARM_VERSION="${GARM_VERSION:-v0.2.2}"
OLD_CONTAINER="${OLD_CONTAINER:-dispatch-cpu-runner}"
SIDECAR="${SIDECAR:-garm-pilot}"
APPDATA="${APPDATA:-/mnt/user/appdata/garm-pilot}"
SRC="${GARM_SRC:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"   # the repo's garm/ folder, synced to the host
REPO_OWNER="${REPO_OWNER:-frindle}"; REPO_NAME="${REPO_NAME:-llm-offload}"
SCALESET="${SCALESET:-garm-unraid}"; PROVIDER="${PROVIDER:-qemu_unraid}"; CRED_NAME="${CRED_NAME:-dcr-app}"
# ONE number: the provider's max_vms (written into its toml) and, by default, the scale set's max-runners. GARM mints a JIT runner
# per slot it wants; if it wants more than the provider accepts, the refused ones are retried in a loop.
MAX_VMS="${MAX_VMS:-1}"; MIN_IDLE="${MIN_IDLE:-1}"; MAX_RUNNERS="${MAX_RUNNERS:-$MAX_VMS}"
SIDECAR_MEM="${SIDECAR_MEM:-48g}"; SIDECAR_CPUS="${SIDECAR_CPUS:-12}"; SIDECAR_TMPFS="${SIDECAR_TMPFS:-24g}"
API="http://127.0.0.1:9997"
# published release checksums of v0.2.2 linux-amd64 (also compared with the .sha256 asset next to each file)
SHA_GARM="43daaa4f76af2749beaf962778b031ee5b68f773fdea8c4108548eac1ecd3538"
SHA_CLI="6410fd6bcb436444bb59322c06b670cc70a9a4e8ea7535f17df230c818e85a43"
BASE="https://github.com/cloudbase/garm/releases/download/${GARM_VERSION}"
TS="$(date +%Y%m%dT%H%M%S)"
BACKUP="$APPDATA/backup/$TS"
CLI_HOME="$APPDATA/cli-home"
SECRETS="$APPDATA/secrets.env"          # outside the folder that is mounted into the sidecar
CLI_MARK="$APPDATA/.cli-initialised"

log()  { echo "[garm-pilot] $*"; }
die()  { echo "[garm-pilot] FAILED: $*" >&2; exit 1; }
need() { command -v "$1" >/dev/null 2>&1 || die "missing tool on the host: $1"; }
backup() { # copy an existing file/dir aside before it is replaced
  [ -e "$1" ] || return 0
  local rel="${1#"$APPDATA"/}"
  mkdir -p "$BACKUP/$(dirname "$rel")" && cp -a "$1" "$BACKUP/$rel" && log "backed up one existing item"
}
# The API listens on 127.0.0.1 INSIDE the sidecar only (nothing published), so every CLI call runs in the sidecar.
# The profile lives in $CLI_HOME, mounted at /cli-home.
cli() { docker exec -e HOME=/cli-home "$SIDECAR" garm-cli "$@"; }
cli_in() { docker exec -i -e HOME=/cli-home "$SIDECAR" garm-cli "$@"; }   # same, with the caller's stdin passed through
# JSON helper without host python: the sidecar's python3 (same image as the old runner). Extra args reach the code as sys.argv[1:].
pyc() { local code="$1"; shift; docker exec -i "$SIDECAR" python3 -I -c "$code" "$@"; }
# render: stdin -> stdout, replacing @@NAME@@ by the value of the shell variable NAME for each NAME given as an argument.
# Plain string surgery: the values are never interpreted (no sed/awk replacement syntax, so & | \ are literal) and never echoed.
render() {
  local line res rest name val
  while IFS= read -r line || [ -n "$line" ]; do
    for name in "$@"; do
      val="${!name}"; res=""; rest="$line"
      while [[ "$rest" == *"@@$name@@"* ]]; do res+="${rest%%"@@$name@@"*}$val"; rest="${rest#*"@@$name@@"}"; done
      line="$res$rest"
    done
    printf '%s\n' "$line"
  done
}
inspect_field() { docker inspect -f "$1" "$OLD_CONTAINER"; }
old_mount_src() { inspect_field "{{range .Mounts}}{{if eq .Destination \"$1\"}}{{.Source}}{{end}}{{end}}"; }
old_env() { inspect_field '{{range .Config.Env}}{{println .}}{{end}}' | sed -n "s/^$1=//p" | head -n1; }

# docker-style size (512m, 24g, 1t, plain bytes) -> MiB; empty/unparsable -> failure
size_mib() {
  local v="${1,,}" n u
  [[ "$v" =~ ^([0-9]+)([bkmgt]?)$ ]] || return 1
  n="${BASH_REMATCH[1]}"; u="${BASH_REMATCH[2]}"
  case "$u" in t) echo $((n * 1024 * 1024));; g) echo $((n * 1024));; m) echo "$n";; k) echo $((n / 1024));; *) echo $((n / 1048576));; esac
}
# The VMs live in the sidecar's tmpfs and their RAM is the sidecar's too: the memory limit must cover tmpfs + MAX_VMS x VM memory
# (both read from this script's own settings and the provider config it renders), or the kernel OOM-kills the sidecar mid-job.
memory_guard() {
  local vm_gb mem tmpfs need
  # Read from the same file the provider's toml is rendered from (no env override: the guard must judge the size the VMs get).
  vm_gb="$(sed -n 's/^vm_mem_gb[[:space:]]*=[[:space:]]*\([0-9][0-9]*\).*/\1/p' "$SRC/provider/garm-provider-qemu.toml.example" | head -n1)"
  [[ "$vm_gb" =~ ^[1-9][0-9]*$ ]] || die "cannot read vm_mem_gb from the provider config"
  mem="$(size_mib "$SIDECAR_MEM")" || die "SIDECAR_MEM is not a size (e.g. 48g)"
  tmpfs="$(size_mib "$SIDECAR_TMPFS")" || die "SIDECAR_TMPFS is not a size (e.g. 24g)"
  need=$((tmpfs + MAX_VMS * vm_gb * 1024))
  [ "$mem" -ge "$need" ] || die "SIDECAR_MEM (${mem} MiB) is below tmpfs ${tmpfs} MiB + MAX_VMS $MAX_VMS x VM memory ${vm_gb} GB = ${need} MiB: raise SIDECAR_MEM or lower MAX_VMS/SIDECAR_TMPFS"
}

preflight() {
  [ "$(id -u)" = 0 ] || die "run as root"
  for t in docker curl sha256sum tar awk sed tr head; do need "$t"; done
  docker inspect "$OLD_CONTAINER" >/dev/null 2>&1 || die "old runner container not found"
  [ -e /dev/kvm ] || die "/dev/kvm is missing on the host"
  IMAGE="$(inspect_field '{{.Config.Image}}')"
  docker exec "$OLD_CONTAINER" python3 -c 'import sys,tomllib;print("python",sys.version_info[0],sys.version_info[1])' >/dev/null \
    || die "the runner image has no python 3.11+ (tomllib)"
  STATE_SRC="$(old_mount_src /state)";   [ -n "$STATE_SRC" ]  || die "old runner has no /state mount"
  IMAGES_SRC="$(old_mount_src /ci-images)"; [ -n "$IMAGES_SRC" ] || die "old runner has no /ci-images mount (CI lane not enabled)"
  KEY_SRC="$(old_mount_src /run/ci-app/app.pem)"; [ -n "$KEY_SRC" ] && [ -f "$KEY_SRC" ] || die "GitHub App key mount not found"
  APP_ID="${GARM_APP_ID:-$(old_env CPU_RUNNER_CI_APP_ID)}"
  INST_ID="${GARM_APP_INSTALLATION_ID:-$(old_env CPU_RUNNER_CI_INSTALLATION_ID)}"
  [ -n "$APP_ID" ] && [ -n "$INST_ID" ] || die "app id / installation id not in the old runner env: export GARM_APP_ID and GARM_APP_INSTALLATION_ID"
  BLOCK_EXTRA="$(old_env CPU_RUNNER_CI_BLOCK_EXTRA)"
  [[ "$MAX_VMS" =~ ^[1-9][0-9]*$ && "$MAX_RUNNERS" =~ ^[1-9][0-9]*$ && "$MIN_IDLE" =~ ^[0-9]+$ ]] \
    || die "MAX_VMS, MAX_RUNNERS must be positive integers and MIN_IDLE a non-negative integer"
  [ "$MAX_RUNNERS" -le "$MAX_VMS" ] || die "MAX_RUNNERS ($MAX_RUNNERS) is above the provider's max_vms ($MAX_VMS): GARM would mint runners the provider refuses"
  [ "$MIN_IDLE" -le "$MAX_RUNNERS" ] || die "MIN_IDLE ($MIN_IDLE) is above MAX_RUNNERS ($MAX_RUNNERS)"
  [ -f "$SRC/provider/garm-provider-qemu" ] && [ -f "$SRC/config.toml.example" ] || die "garm/ sources not found next to the script (set GARM_SRC)"
  memory_guard
  log "preflight ok (old runner untouched; image, mounts and App ids read)"
}

install_binaries() {
  mkdir -p "$APPDATA/bin" "$APPDATA/providers.d" "$APPDATA/etc" "$APPDATA/data" "$APPDATA/log" "$CLI_HOME"
  chmod 700 "$APPDATA/etc" "$CLI_HOME"
  local tmp; tmp="$(mktemp -d "$APPDATA/.dl.XXXXXX")"
  for spec in "garm-linux-amd64.tgz:$SHA_GARM:garm" "garm-cli-linux-amd64.tgz:$SHA_CLI:garm-cli"; do
    IFS=: read -r asset pinned bin <<<"$spec"
    if [ -x "$APPDATA/bin/$bin" ] && [ "$(cat "$APPDATA/bin/.$bin.sha256" 2>/dev/null)" = "$pinned" ]; then
      log "$bin $GARM_VERSION already installed"; continue
    fi
    curl -fsSL --proto '=https' --tlsv1.2 -o "$tmp/$asset" "$BASE/$asset" || die "download failed: $asset"
    curl -fsSL --proto '=https' --tlsv1.2 -o "$tmp/$asset.sha256" "$BASE/$asset.sha256" || die "download failed: $asset.sha256"
    local pub got; pub="$(awk '{print $1}' "$tmp/$asset.sha256" | head -n1)"; got="$(sha256sum "$tmp/$asset" | awk '{print $1}')"
    [ "$got" = "$pub" ] || die "checksum mismatch against the published .sha256 for $asset"
    [ "$got" = "$pinned" ] || die "checksum differs from the pinned value for $asset"
    log "checksum verified: $asset"
    mkdir "$tmp/x-$bin"; tar -xzf "$tmp/$asset" -C "$tmp/x-$bin"
    [ -f "$tmp/x-$bin/$bin" ] || die "$asset does not contain $bin"
    backup "$APPDATA/bin/$bin"
    install -m 0755 "$tmp/x-$bin/$bin" "$APPDATA/bin/$bin.new" && mv -f "$APPDATA/bin/$bin.new" "$APPDATA/bin/$bin"
    echo "$pinned" > "$APPDATA/bin/.$bin.sha256"
    log "installed $bin $GARM_VERSION"
  done
  rm -rf "$tmp"
}

install_provider_and_config() {
  if ! cmp -s "$SRC/provider/garm-provider-qemu" "$APPDATA/providers.d/garm-provider-qemu" 2>/dev/null; then
    backup "$APPDATA/providers.d/garm-provider-qemu"
    install -m 0755 "$SRC/provider/garm-provider-qemu" "$APPDATA/providers.d/garm-provider-qemu"; log "provider installed"
  else log "provider unchanged"; fi
  # secrets: generated once, kept 0600, never printed
  if [ ! -s "$SECRETS" ]; then
    ( umask 077
      { echo "JWT_SECRET=$(head -c 48 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 48)"
        echo "DB_PASSPHRASE=$(head -c 64 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 32)"
        echo "ADMIN_PASSWORD=$(head -c 64 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 32)"; } > "$SECRETS" )
    log "secrets generated"
  fi
  local jwt dbp; jwt="$(sed -n 's/^JWT_SECRET=//p' "$SECRETS")"; dbp="$(sed -n 's/^DB_PASSPHRASE=//p' "$SECRETS")"
  [ "${#dbp}" = 32 ] || die "stored DB passphrase is not 32 characters"
  if [ ! -s "$APPDATA/etc/config.toml" ]; then   # an existing config is never rewritten (it is bound to the DB passphrase)
    ( umask 077; JWT_SECRET="$jwt" DB_PASSPHRASE="$dbp" render JWT_SECRET DB_PASSPHRASE < "$SRC/config.toml.example" > "$APPDATA/etc/config.toml" )
    log "config.toml written from the example"
  else log "config.toml already present, kept"; fi
  local want="$APPDATA/etc/.provider.toml.new"
  local list="" item
  if [ -n "$BLOCK_EXTRA" ]; then
    while IFS= read -r item; do
      item="${item#"${item%%[![:space:]]*}"}"; item="${item%"${item##*[![:space:]]}"}"
      [ -n "$item" ] || continue
      [[ "$item" =~ ^[A-Za-z0-9./:_-]+$ ]] || die "CPU_RUNNER_CI_BLOCK_EXTRA has an entry with characters outside A-Za-z0-9./:_- (not written into TOML)"
      list+="${list:+, }\"$item\""
    done < <(tr ',' '\n' <<<"$BLOCK_EXTRA")
  fi
  ( umask 077; BLOCK_EXTRA="[$list]"; render MAX_VMS BLOCK_EXTRA < "$SRC/provider/garm-provider-qemu.toml.example" > "$want" )
  if ! cmp -s "$want" "$APPDATA/etc/garm-provider-qemu.toml" 2>/dev/null; then
    backup "$APPDATA/etc/garm-provider-qemu.toml"; mv -f "$want" "$APPDATA/etc/garm-provider-qemu.toml"; log "provider config written"
  else rm -f "$want"; log "provider config unchanged"; fi
}

sidecar_mounts() {
  echo -v "$APPDATA/bin/garm:/opt/garm/garm:ro" -v "$APPDATA/bin/garm-cli:/usr/local/bin/garm-cli:ro" \
    -v "$APPDATA/providers.d:/opt/garm/providers.d:ro" -v "$APPDATA/etc:/etc/garm:ro" -v "$APPDATA/data:/var/lib/garm" \
    -v "$CLI_HOME:/cli-home" -v "$IMAGES_SRC:/ci-images:ro" -v "$STATE_SRC/ci:/state/ci:ro"
}
# changes when the config or the mounts change, so an existing sidecar with an older layout is replaced
config_label() { { sha256sum < "$APPDATA/etc/config.toml"; sidecar_mounts; } | sha256sum | cut -c1-12; }

sidecar_args() {
  # shellcheck disable=SC2046  # the mounts are meant to be word-split
  echo run -d --name "$SIDECAR" --restart unless-stopped --init --stop-timeout 45 \
    --cpus="$SIDECAR_CPUS" --memory="$SIDECAR_MEM" --memory-swap="$SIDECAR_MEM" --pids-limit=2048 \
    --cap-drop=ALL --cap-add=NET_ADMIN --cap-add=SETUID --cap-add=SETGID --cap-add=SETPCAP --cap-add=CHOWN \
    --cap-add=DAC_OVERRIDE --cap-add=FOWNER --cap-add=KILL --device /dev/kvm \
    --tmpfs "/run/ci:size=$SIDECAR_TMPFS,mode=0700" \
    --log-opt max-size=20m --log-opt max-file=3 --label garm-pilot.config="$(config_label)" \
    $(sidecar_mounts) \
    --entrypoint /opt/garm/garm "$IMAGE" -config /etc/garm/config.toml
}

start_sidecar() {
  local want_img have_img
  want_img="$(docker image inspect -f '{{.Id}}' "$IMAGE")"
  if docker inspect "$SIDECAR" >/dev/null 2>&1; then
    have_img="$(docker inspect -f '{{.Image}}' "$SIDECAR")"
    local have_cfg; have_cfg="$(docker inspect -f '{{index .Config.Labels "garm-pilot.config"}}' "$SIDECAR")"
    if [ "$have_img" = "$want_img" ] && [ "$have_cfg" = "$(config_label)" ] \
       && [ "$(docker inspect -f '{{.State.Running}}' "$SIDECAR")" = true ]; then
      log "sidecar already running with the current image and config"; return
    fi
    mkdir -p "$BACKUP"; docker inspect "$SIDECAR" > "$BACKUP/sidecar-inspect.json"
    docker stop -t 45 "$SIDECAR" >/dev/null; docker rm "$SIDECAR" >/dev/null; log "old sidecar replaced"
  fi
  # shellcheck disable=SC2046
  docker $(sidecar_args) >/dev/null || die "docker run failed"
  log "sidecar started"
}

wait_api() {   # the probe runs inside the sidecar: the API is not reachable from the host
  local i code
  for i in $(seq 1 60); do
    code="$(docker exec "$SIDECAR" python3 -I -c 'import sys,urllib.request as u,urllib.error as e
try: print(u.urlopen(sys.argv[1], timeout=3).status)
except e.HTTPError as x: print(x.code)
except Exception: print(0)' "$API/api/v1/first-run" 2>/dev/null || true)"
    case "$code" in 2*|4*) log "GARM API answers after $i s"; return;; esac
    [ "$(docker inspect -f '{{.State.Running}}' "$SIDECAR" 2>/dev/null)" = true ] || die "sidecar exited (docker logs $SIDECAR)"
    sleep 1
  done
  die "GARM API did not come up in 60 s"
}

# exact match on the "name" field of a JSON list ($1 name, $2 the list output); anything unparsable counts as absent
has() { pyc 'import json,sys
try: d = json.load(sys.stdin)
except ValueError: sys.exit(1)
sys.exit(0 if isinstance(d, list) and any(isinstance(x, dict) and x.get("name") == sys.argv[1] for x in d) else 1)' "$1" <<<"$2"; }

garm_setup() {
  local pw; pw="$(sed -n 's/^ADMIN_PASSWORD=//p' "$SECRETS")"
  if [ ! -f "$CLI_MARK" ]; then
    ( umask 077; printf '%s' "$pw" > "$CLI_HOME/.admin-pw" )
    cli init --name garm-pilot --url "$API" --username admin --email admin@localhost --full-name "GARM pilot" \
      --password-file /cli-home/.admin-pw --callback-url "$API/api/v1/callbacks" --metadata-url "$API/api/v1/metadata" >/dev/null 2>&1 \
      || { rm -f "$CLI_HOME/.admin-pw"; die "garm-cli init failed (already initialised with other credentials? see README)"; }
    rm -f "$CLI_HOME/.admin-pw"; touch "$CLI_MARK"; log "controller initialised"
  else log "controller already initialised"; fi
  local creds repos sets rid
  creds="$(cli github credentials list --format json 2>/dev/null || echo '[]')"
  if has "$CRED_NAME" "$creds"; then log "credentials present"; else
    # the key is piped into garm-cli's stdin (--private-key-path /dev/stdin): it never touches a file, in the sidecar or anywhere
    local rc=0
    cli_in github credentials add --name "$CRED_NAME" --description "dispatch-cpu-runner GitHub App" --endpoint github.com \
      --auth-type app --app-id "$APP_ID" --app-installation-id "$INST_ID" --private-key-path /dev/stdin < "$KEY_SRC" >/dev/null 2>&1 || rc=$?
    [ "$rc" = 0 ] || die "credentials add failed (the App needs Administration read/write and Metadata read on the repository)"
    log "credentials added"
  fi
  repos="$(cli repo list --format json 2>/dev/null || echo '[]')"
  if has "$REPO_NAME" "$repos"; then log "repository present"; else
    cli repo add --owner "$REPO_OWNER" --name "$REPO_NAME" --credentials "$CRED_NAME" --random-webhook-secret >/dev/null 2>&1 \
      || die "repo add failed"
    log "repository added"
    repos="$(cli repo list --format json)"
  fi
  rid="$(echo "$repos" | pyc 'import json,sys
for r in json.load(sys.stdin):
    if r.get("name")==sys.argv[1] and r.get("owner")==sys.argv[2]: print(r["id"])' "$REPO_NAME" "$REPO_OWNER")"
  [ -n "$rid" ] || die "could not find the repository id"
  sets="$(cli scaleset list --repo "$rid" --format json 2>/dev/null || echo '[]')"
  if has "$SCALESET" "$sets"; then log "scale set present"; else
    cli scaleset add --repo "$rid" --provider-name "$PROVIDER" --name "$SCALESET" --image dcr-ci-base --flavor default \
      --os-type linux --os-arch amd64 --min-idle-runners "$MIN_IDLE" --max-runners "$MAX_RUNNERS" --runner-prefix "$SCALESET" \
      --runner-bootstrap-timeout 10 --enabled >/dev/null 2>&1 || die "scaleset add failed"
    log "scale set added (min-idle $MIN_IDLE, max $MAX_RUNNERS, provider max_vms $MAX_VMS)"
  fi
}

status() {
  echo "[garm-pilot] status"
  echo "  old runner running: $(docker inspect -f '{{.State.Running}}' "$OLD_CONTAINER" 2>/dev/null || echo missing)"
  echo "  sidecar running: $(docker inspect -f '{{.State.Running}}' "$SIDECAR" 2>/dev/null || echo missing), restarts: $(docker inspect -f '{{.RestartCount}}' "$SIDECAR" 2>/dev/null || echo 0)"
  [ -f "$CLI_MARK" ] && [ "$(docker inspect -f '{{.State.Running}}' "$SIDECAR" 2>/dev/null)" = true ] || { echo "  garm-cli profile: not initialised or sidecar down"; return 0; }
  local rid
  rid="$(cli repo list --format json 2>/dev/null | pyc 'import json,sys
r=json.load(sys.stdin)
print(r[0]["id"] if r else "")' 2>/dev/null || true)"
  if [ -n "$rid" ]; then
    cli scaleset list --repo "$rid" --format json 2>/dev/null | pyc 'import json,sys
for s in json.load(sys.stdin):
    print("  scale set:", s.get("name"), "enabled", s.get("enabled"), "min-idle", s.get("min_idle_runners"), "max", s.get("max_runners"))' 2>/dev/null || echo "  scale sets: unavailable"
  fi
  echo "  runners by status:"
  cli runner list --all --format json 2>/dev/null | pyc 'import json,sys,collections
c=collections.Counter(str(i.get("status"))+"/"+str(i.get("runner_status")) for i in json.load(sys.stdin))
print("   ", dict(c) if c else "none")' 2>/dev/null || echo "    unavailable"
}

# A scale set left registered on GitHub with no listener queues `runs-on: $SCALESET` jobs forever and blocks a redeploy
# (name collision), so it is deleted while the sidecar (the only thing that can reach the API) is still up.
delete_scaleset() {
  if [ ! -f "$CLI_MARK" ] || ! docker inspect "$SIDECAR" >/dev/null 2>&1; then
    log "no initialised sidecar: no scale set of ours to delete"; return 0
  fi
  if [ "$(docker inspect -f '{{.State.Running}}' "$SIDECAR")" != true ]; then
    [ "${ROLLBACK_FORCE:-0}" = 1 ] || die "sidecar is not running, so the scale set cannot be deleted; start it or set ROLLBACK_FORCE=1 (scale set then stays on GitHub)"
    log "sidecar not running: scale set NOT deleted (ROLLBACK_FORCE)"; return 0
  fi
  local rid sid out
  rid="$(cli repo list --format json 2>/dev/null | pyc 'import json,sys
for r in json.load(sys.stdin):
    if r.get("name")==sys.argv[1] and r.get("owner")==sys.argv[2]: print(r["id"])' "$REPO_NAME" "$REPO_OWNER" 2>/dev/null || true)"
  [ -n "$rid" ] || { log "repository not registered: no scale set to delete"; return 0; }
  sid="$(cli scaleset list --repo "$rid" --format json 2>/dev/null | pyc 'import json,sys
for s in json.load(sys.stdin):
    if s.get("name")==sys.argv[1]: print(s["id"])' "$SCALESET" 2>/dev/null || true)"
  [ -n "$sid" ] || { log "scale set not found: nothing to delete"; return 0; }
  # GARM v0.2.2 refuses to delete a scale set that is enabled or still has runners (min-idle > 0 keeps both true), so: disable it,
  # stop it from minting idle runners, wait until the runners are gone, then delete.
  local deadline drained=0 n
  if out="$(cli scaleset update "$sid" --enabled=false --min-idle-runners 0 2>&1)"; then log "scale set disabled (min-idle 0)"
  elif grep -qi 'not found' <<<"$out"; then log "scale set already gone"; return 0
  else delete_failed "could not disable the scale set"; return $?; fi
  deadline=$((SECONDS + ${ROLLBACK_DRAIN_TIMEOUT:-300}))
  while :; do
    if ! out="$(cli scaleset show "$sid" --format json 2>&1)"; then
      if grep -qi 'not found' <<<"$out"; then log "scale set already gone"; return 0; fi
    elif n="$(pyc 'import json,sys
d = json.load(sys.stdin)
print(len(d.get("instances") or []))' <<<"$out" 2>/dev/null)" && [ "$n" = 0 ]; then drained=1; break
    fi
    [ "$SECONDS" -lt "$deadline" ] || break
    sleep "${ROLLBACK_POLL_S:-5}"
  done
  if [ "$drained" = 1 ]; then log "scale set has no runners left"; else log "scale set still has runners after ${ROLLBACK_DRAIN_TIMEOUT:-300} s"; fi
  if out="$(cli scaleset delete "$sid" 2>&1)"; then log "scale set deleted"; return 0; fi
  if grep -qi 'not found' <<<"$out"; then log "scale set already gone"; return 0; fi
  if [ "$drained" = 0 ] && out="$(cli scaleset delete "$sid" --bypass-github-errors 2>&1)"; then log "scale set deleted (bypassing GitHub errors)"; return 0; fi
  if grep -qi 'not found' <<<"$out"; then log "scale set already gone"; return 0; fi
  delete_failed "scale set delete failed"
}
delete_failed() {
  [ "${ROLLBACK_FORCE:-0}" = 1 ] && { log "$1, continuing (ROLLBACK_FORCE); the scale set may still be registered on GitHub"; return 0; }
  die "$1 (runners still attached? see: docker exec $SIDECAR garm-cli runner list --all); fix and rerun, or ROLLBACK_FORCE=1"
}

rollback() {
  log "rollback: removing the sidecar and restoring the previous files; the old runner is not touched"
  delete_scaleset
  if docker inspect "$SIDECAR" >/dev/null 2>&1; then docker stop -t 45 "$SIDECAR" >/dev/null || true; docker rm "$SIDECAR" >/dev/null || true; log "sidecar removed"; fi
  local last; last="$(ls -1 "$APPDATA/backup" 2>/dev/null | sort | tail -n1 || true)"
  if [ -n "$last" ]; then
    local f
    while IFS= read -r f; do
      case "$f" in */sidecar-inspect.json) continue;; esac
      mkdir -p "$(dirname "$APPDATA/${f#"$APPDATA/backup/$last/"}")"
      cp -a "$f" "$APPDATA/${f#"$APPDATA/backup/$last/"}"; log "restored one file from backup $last"
    done < <(find "$APPDATA/backup/$last" -type f)
  else log "no backups to restore (first deploy): files left in place"; fi
  [ -f "$APPDATA/data/garm.db" ] && mv "$APPDATA/data/garm.db" "$APPDATA/data/garm.db.rolledback-$TS" && log "DB set aside"
  rm -rf "$CLI_HOME" "$CLI_MARK" && log "cli profile removed"
  log "rollback done: workflows still on the old labels were never affected"
}

case "${1:-deploy}" in
  deploy)   preflight; install_binaries; install_provider_and_config; start_sidecar; wait_api; garm_setup; status ;;
  status)   status ;;
  rollback) rollback ;;
  *) die "usage: $0 [deploy|status|rollback]" ;;
esac
