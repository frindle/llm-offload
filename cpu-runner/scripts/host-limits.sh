#!/bin/sh
# Prints `export` lines that fit the runner's container limits to the host it is deployed on (POSIX sh + awk only: the
# Unraid host has no python). Use:   eval "$(sh scripts/host-limits.sh .env)" && docker compose -f docker-compose.yml \
#                                      -f docker-compose.ci.yml up -d
#
#   CPU_RUNNER_CPUS        printed only when set (shell or .env; 0 = unlimited = not printed); clamped to the host's CPU
#                          count (Docker refuses a container whose cpus exceed the host's).
#   CPU_RUNNER_CI_MEM      container memory with CI: when not set, MemTotal minus max(8 GB, 15 %) (a safety ceiling: RAM,
#                          unlike CPU, cannot be taken back from a running VM, and running out kills some other service);
#                          when set, clamped to that same ceiling.
#   CPU_RUNNER_MEM         printed only when set, clamped to that ceiling.
#   CPU_RUNNER_CI_TMPFS    printed only when set, clamped to the CI memory value (a tmpfs lives in RAM).
# The shell environment wins over the .env file, as in docker compose. Memory values come out in MiB ("83558m").
# Messages about a clamp go to stderr, never into the eval'd text.
# Test inputs: HOST_LIMITS_MEMINFO (default /proc/meminfo), HOST_LIMITS_NCPU (default: the online CPU count).
ENVFILE=${1:-}
MEMINFO=${HOST_LIMITS_MEMINFO:-/proc/meminfo}

val() {         # val NAME -> the shell's value, else the last NAME=... line of the .env file (quotes and comments cut)
    eval "v=\${$1:-}"
    if [ -z "$v" ] && [ -n "$ENVFILE" ] && [ -r "$ENVFILE" ]; then
        v=$(sed -n "s/^[[:space:]]*\(export[[:space:]][[:space:]]*\)\{0,1\}$1=//p" "$ENVFILE" | tail -n 1 |
            sed -e 's/[[:space:]]*#.*$//' -e "s/^[\"']//" -e "s/[\"']\$//" -e 's/[[:space:]]*$//')
    fi
    printf '%s' "$v"
}

ncpu=${HOST_LIMITS_NCPU:-}
[ -n "$ncpu" ] || ncpu=$(getconf _NPROCESSORS_ONLN 2>/dev/null)
[ -n "$ncpu" ] || ncpu=$(nproc 2>/dev/null)
[ -n "$ncpu" ] || ncpu=$(grep -c '^processor' /proc/cpuinfo 2>/dev/null)
case $ncpu in ''|*[!0-9]*) ncpu=1 ;; esac

total_kb=$(awk '/^MemTotal:/ {print $2; exit}' "$MEMINFO" 2>/dev/null)
case $total_kb in ''|*[!0-9]*) echo "host-limits: no MemTotal in $MEMINFO: nothing printed" >&2; exit 0 ;; esac
total_mib=$((total_kb / 1024))
reserve=$(( (total_mib * 15 + 99) / 100 ))
[ "$reserve" -ge 8192 ] || reserve=8192
cap_mib=$((total_mib - reserve))
[ "$cap_mib" -ge 1024 ] || cap_mib=1024

# to_mib 1.5g -> 1536 ; empty output = not a size
to_mib() {
    printf '%s' "$1" | awk '{
        s = tolower($0)
        if (s ~ /^[0-9]+(\.[0-9]+)?[bkmg]?b?$/) {
            u = 1
            if (s ~ /g/) u = 1073741824; else if (s ~ /m/) u = 1048576; else if (s ~ /k/) u = 1024
            printf "%d", (s + 0) * u / 1048576
        }
    }'
}

clamp_mem() {       # clamp_mem NAME LIMIT_MIB: print the export line for NAME when it is set (clamped to LIMIT)
    raw=$(val "$1")
    [ -n "$raw" ] || return 0
    mib=$(to_mib "$raw")
    if [ -z "$mib" ]; then echo "host-limits: $1=$raw is not a size: ignored" >&2; return 0; fi
    if [ "$mib" -gt "$2" ]; then
        echo "host-limits: $1=$raw clamped to ${2}m (this host has ${total_mib}m)" >&2
        mib=$2
    fi
    printf 'export %s=%sm\n' "$1" "$mib"
}

cpus=$(val CPU_RUNNER_CPUS)
if [ -n "$cpus" ]; then
    case $cpus in
        *[!0-9.]*|.*|*.*.*) echo "host-limits: CPU_RUNNER_CPUS=$cpus is not a number: ignored" >&2 ;;
        *)
            printf '%s\n' "$cpus" | awk -v n="$ncpu" '{ if ($1 + 0 == 0) exit 1; exit ($1 + 0 > n) ? 2 : 0 }'
            case $? in
                1) ;;                                                   # 0 = no limit: nothing to print
                2) echo "host-limits: CPU_RUNNER_CPUS=$cpus clamped to $ncpu (this host has $ncpu CPUs)" >&2
                   printf 'export CPU_RUNNER_CPUS=%s\n' "$ncpu" ;;
                *) printf 'export CPU_RUNNER_CPUS=%s\n' "$cpus" ;;
            esac ;;
    esac
fi

ci_mem=$(val CPU_RUNNER_CI_MEM)
if [ -z "$ci_mem" ]; then
    printf 'export CPU_RUNNER_CI_MEM=%sm\n' "$cap_mib"
    ci_mib=$cap_mib
else
    clamp_mem CPU_RUNNER_CI_MEM "$cap_mib"
    ci_mib=$(to_mib "$ci_mem")
    { [ -n "$ci_mib" ] && [ "$ci_mib" -le "$cap_mib" ]; } || ci_mib=$cap_mib
fi
clamp_mem CPU_RUNNER_MEM "$cap_mib"
clamp_mem CPU_RUNNER_CI_TMPFS "$ci_mib"
exit 0
