#!/bin/bash
# Run "$@" with the whole filesystem read-only except $WT, $OUT and a private /tmp; the files listed in $RO_LIST stay read-only.
# Used because bwrap (Claude Code's own sandbox) cannot pivot_root inside this container.
# Kernel-enforced: user+mount namespace, then a nested userns so the ro mounts cannot be remounted.
export REAL_HOME=${REAL_HOME:-$HOME}
: "${WT:?}" "${OUT:?}"
exec unshare -Urm bash -c '
set -e
# Mounts other sessions keep under home: the kernel refuses a bind that leaves them out, so take them along and cover each with an empty folder.
mount --rbind "$REAL_HOME" "$REAL_HOME" && mount -o remount,bind,ro "$REAL_HOME"
last=/
while IFS= read -r m; do case "$m/" in "$last"*) [ "$last" = / ] || continue;; esac; mount -t tmpfs -o ro tmpfs "$m"; last="$m/"; done < <(awk -v h="$REAL_HOME/" "index(\$2, h) == 1 { print \$2 }" /proc/self/mounts | sort -u)
for d in "$WT" "$OUT"; do mount --bind "$d" "$d" && mount -o remount,bind,rw "$d"; done
# the frozen files (tests, check configs; paths relative to $WT, one per line) are read-only: an edit fails when tried
if [ -n "$RO_LIST" ] && [ -f "$RO_LIST" ]; then
  while IFS= read -r f; do if [ -f "$WT/$f" ]; then mount --bind "$WT/$f" "$WT/$f"; mount -o remount,bind,ro "$WT/$f"; fi; done < "$RO_LIST"
fi
mount -t tmpfs tmpfs /tmp; mount -t tmpfs tmpfs /var/tmp
cd "$PWD"        # the cwd from before the mounts bypasses them (relative paths reached the rw home and the frozen files)
exec unshare -U --map-user=1000 --map-group=1000 "$@"' _ "$@"
