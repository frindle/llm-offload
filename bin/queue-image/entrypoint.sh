#!/usr/bin/env bash
# Container start: check the volumes, write config and secret files from env, then exec supervisord.
# State no longer lives next to the code, so nothing is copied into ~/bin. No secret is ever echoed,
# and `set -x` must never be turned on here.
set -euo pipefail

HOME=${HOME:-/home/queue}
export HOME
export QUEUE_STATE_DIR=${QUEUE_STATE_DIR:-$HOME/state}

log()  { printf '[entrypoint] %s\n' "$*"; }
fail() { printf '[entrypoint] FATAL: %s\n' "$*" >&2; exit 1; }

# ---- volumes -----------------------------------------------------------------------------------
# Real filesystems only: flock (the queue state lock, the daemon lock) and sqlite WAL (the CPU lane)
# do not work on NFS, SMB or FUSE. On Unraid that rules out /mnt/user (shfs); use the cache pool.
DIRS=(
    "$QUEUE_STATE_DIR"
    "$QUEUE_STATE_DIR/ollama-queue-logs"
    "$HOME/.ollama-dispatch"
    "$HOME/dispatch-worktrees"
    "$HOME/Library/Logs"
)
BAD_FS=' nfs nfs4 cifs smb smb2 smbfs fuse fuseblk fuse.shfs fuse.sshfs 9p virtiofs afs ncpfs '

check_dir() {
    local d=$1 fs t
    mkdir -p "$d" 2>/dev/null || fail "cannot create $d (is the volume mounted, and owned by the container user?)"
    t=$(mktemp "$d/.write-test.XXXXXX" 2>/dev/null) || fail "$d is not writable by uid $(id -u)"
    rm -f "$t"
    fs=$(stat -f -c %T "$d" 2>/dev/null || echo unknown)
    case "$BAD_FS" in *" $fs "*) fail "$d is on '$fs', which does not support flock/sqlite WAL reliably. Mount appdata from the cache pool (for example /mnt/cache/appdata/...), not /mnt/user." ;; esac
}

# flock must really exclude: two separate opens of one file, second non-blocking lock must fail.
check_flock() {
    local d=$1
    python3 - "$d" <<'PY' || fail "flock does not work in $1"
import fcntl, os, sys
p = os.path.join(sys.argv[1], ".flock-test")
a = open(p, "w"); b = open(p, "w")
fcntl.flock(a, fcntl.LOCK_EX | fcntl.LOCK_NB)
try:
    fcntl.flock(b, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    os.unlink(p); sys.exit(0)
sys.exit(1)
PY
}

for d in "${DIRS[@]}"; do check_dir "$d"; done
check_flock "$QUEUE_STATE_DIR"
check_flock "$HOME/.ollama-dispatch"

# git worktrees need symlinks and real permissions on the worktree volume
ln -s probe "$HOME/dispatch-worktrees/.link-test" 2>/dev/null || fail "$HOME/dispatch-worktrees does not allow symlinks"
rm -f "$HOME/dispatch-worktrees/.link-test"

# /config holds config.toml; it may be read-only
if [ -d /config ]; then
    [ -r /config ] || fail "/config is not readable"
    [ -f "${QUEUE_CONFIG:-/config/config.toml}" ] || log "WARNING: no config file at ${QUEUE_CONFIG:-/config/config.toml}; running on public defaults"
else
    log "WARNING: /config is not mounted; running on public defaults"
fi

# The settings file the web Settings page owns: settings.env inside its own directory, mounted read-write at
# /home/queue/settings (QUEUE_ENV_FILE names the file; the image sets the default). It is not the compose .env. Never
# fatal: the page just cannot save, and says why. Only a missing mount needs ./update.sh (it recreates the container then).
SETTINGS_DIR=$(dirname "${QUEUE_ENV_FILE:-/home/queue/settings/x}")
if [ -n "${QUEUE_ENV_FILE:-}" ]; then
    if ! grep -qs " $SETTINGS_DIR " /proc/self/mountinfo; then
        log "WARNING: $SETTINGS_DIR is not a mounted folder; Settings cannot save. Run ./update.sh on the server: it adds the mount and recreates the container"
    elif [ -d "$QUEUE_ENV_FILE" ]; then
        log "WARNING: $QUEUE_ENV_FILE is a directory; Settings cannot save (remove it on the host, then run ./update.sh)"
    elif [ ! -w "$SETTINGS_DIR" ]; then
        log "WARNING: $SETTINGS_DIR is not writable by uid $(id -u) (needs owner 99:100, mode 0700); Settings cannot save (run ./update.sh)"
    elif [ -e "$QUEUE_ENV_FILE" ] && [ ! -w "$QUEUE_ENV_FILE" ]; then
        log "WARNING: $QUEUE_ENV_FILE is not writable by uid $(id -u) (needs owner 99:100, mode 0600); Settings cannot save (run ./update.sh)"
    else
        log "settings folder $SETTINGS_DIR is writable"
    fi
fi
# Does settings.env hold a line for a key? -> absent | empty | set | error (never the value). A present line wins over the
# environment. Only a missing file (ENOENT) is "absent"; a symlink, a non-regular file, a file that cannot be read, or a
# check that fails, is "error"
# (fail closed: the caller must not write the key from the environment, a Clear may be in the unreadable file).
settings_key_state() {  # settings_key_state NAME
    [ -n "${QUEUE_ENV_FILE:-}" ] || { echo absent; return; }
    PYTHONPATH="${QUEUE_BIN_DIR:-/opt/queue/bin}${PYTHONPATH:+:$PYTHONPATH}" python3 - "$1" <<'PY' 2>/dev/null || echo error
import sys, queue_config as q
n = sys.argv[1]
d, unreadable = q.env_file_read()   # one read: a symlink, a non-regular file or a read error is "unreadable"
if unreadable:
    print("error")
else:
    print("absent" if n not in d else ("set" if d[n].strip() else "empty"))
PY
}

# ---- git identity and GitHub auth ----------------------------------------------------------------
[ -n "${GIT_AUTHOR_NAME:-}" ]  || fail "GIT_AUTHOR_NAME is not set"
[ -n "${GIT_AUTHOR_EMAIL:-}" ] || fail "GIT_AUTHOR_EMAIL is not set"
git config --global user.name  "$GIT_AUTHOR_NAME"
git config --global user.email "$GIT_AUTHOR_EMAIL"
git config --global --add safe.directory '*'

write_secret() {  # write_secret PATH VALUE: 0600 file, dir 0700, value never printed. umask is restored: workers inherit it.
    local path=$1 val=$2 tmp old
    old=$(umask); umask 077
    mkdir -p "$(dirname "$path")"; chmod 700 "$(dirname "$path")"
    tmp=$(mktemp "$path.XXXXXX")
    printf '%s' "$val" > "$tmp"
    chmod 600 "$tmp"
    mv -f "$tmp" "$path"
    umask "$old"
}

if [ -n "${GITHUB_TOKEN:-}" ]; then
    git config --global credential.helper "store --file=$HOME/.config/queue/git-credentials"
    write_secret "$HOME/.config/queue/git-credentials" "https://x-access-token:${GITHUB_TOKEN}@github.com
"
    log "GitHub credential written"
else
    log "note: no GITHUB_TOKEN, so git push and private clones are off (no queue job used them in the 7 days to 2026-11-16)"
fi

# ---- secret files the code reads from ~/.config ------------------------------------------------
# HOME is not a volume, so these are rewritten on every start.
[ -z "${CPU_RUNNER_TOKEN:-}" ]   || { write_secret "$HOME/.config/dispatch-cpu-runner/token" "$CPU_RUNNER_TOKEN"; log "wrote dispatch-cpu-runner token file"; }
[ -z "${OBSIDIAN_TOKEN:-}" ]     || { write_secret "$HOME/.config/ollama-worker/obsidian-token" "$OBSIDIAN_TOKEN"; log "wrote obsidian token file"; }
[ -z "${QUEUE_AGENT_TOKEN:-}" ]  || { write_secret "$HOME/.config/ollama-queue/agent-token" "$QUEUE_AGENT_TOKEN"; log "wrote queue-agent token file"; }
# GitHub issue intake (mini-issue-poller + the poke route): files only, and the env copies are dropped so no worker
# process inherits them (supervisord and every program start from this shell's environment).
[ -z "${ISSUE_POLLER_GH_TOKEN:-}" ] || { write_secret "$HOME/.config/mini-issue-poller/gh-token" "$ISSUE_POLLER_GH_TOKEN"; log "wrote issue poller gh token file"; }
[ -z "${ISSUE_POKE_TOKEN:-}" ]      || { write_secret "$HOME/.config/mini-issue-poller/poke-token" "$ISSUE_POKE_TOKEN"; log "wrote issue poke token file"; }
unset ISSUE_POLLER_GH_TOKEN ISSUE_POKE_TOKEN
# Paid prompt-job fallback (prompt_paid.py): the Anthropic key goes to a 0600 file and the env copy is dropped.
# A line for the key in settings.env (the Settings page) wins over the container's variable: with a value, the variable is
# not written; with an empty value (Clear), the key file is removed too, so the old key cannot come back after a restart.
case "$(settings_key_state ANTHROPIC_API_KEY)" in
    absent) [ -z "${ANTHROPIC_API_KEY:-}" ] || { write_secret "$HOME/.config/ollama-queue/anthropic-key" "$ANTHROPIC_API_KEY"; log "wrote anthropic key file"; } ;;
    empty)  rm -f "$HOME/.config/ollama-queue/anthropic-key"; log "anthropic key cleared in the settings file: key file removed" ;;
    error)  log "WARNING: settings file unreadable: the anthropic key is neither written nor removed" ;;
    *)      log "anthropic key is set in the settings file: the container variable is not used" ;;
esac
unset ANTHROPIC_API_KEY
# Other secrets stay env-only: DARKBLOOM_API_KEY, QUEUE_API_TOKEN, worker search keys.

# ---- required settings, by name only -------------------------------------------------------------
for v in DARKBLOOM_BASE_URL DARKBLOOM_API_KEY QUEUE_AGENT_URL QUEUE_AGENT_TOKEN CPU_RUNNER_TOKEN QUEUE_API_TOKEN; do
    [ -n "${!v:-}" ] || log "WARNING: $v is not set"
done

# ---- standby: the container runs on a copy of the Mac's state and must not act on it ------------------
# QUEUE_STANDBY=1 (the default): only the API starts (read routes, import, back-test); the queue daemon,
# CPU-lane prefetch, watchers and reaper stay stopped, and nothing notifies or writes to the Mac.
# Set QUEUE_STANDBY=0 and restart the container to go live.
case "${QUEUE_STANDBY:-1}" in
    0|false|no|off) export QUEUE_STANDBY=0 QUEUE_BG_AUTOSTART=true ;;
    *) export QUEUE_STANDBY=1 QUEUE_BG_AUTOSTART=false OLLAMA_QUEUE_NO_NOTIFY=1
       log "STANDBY: background programs stay stopped; write routes answer 503" ;;
esac

log "starting: $*"
exec "$@"
