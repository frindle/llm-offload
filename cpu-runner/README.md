# dispatch-cpu-runner

A small, security-conscious **CPU job runner** you run as a container. It polls a job-queue API on your LAN, checks the
job's git bundle out into a scratch dir, installs dependencies (cached), runs the job's command **inside an empty network
namespace as an unprivileged user** (no network, no capabilities), and posts the exit code and output tails back. Python
standard library only; Node 26 for JavaScript jobs and a pinned python 3.14 (+ `requirements-runner.txt` packages, sqlite3 CLI)
for python jobs. The agent itself runs on Debian's python.

### Capabilities (what the queue may ship here)
On its first claim and every 60 s the agent sends `caps` in the claim body: `{v, agent, arch, node, node_full, python,
python_full, py_modules[], sqlite3, subpkg_install, setup_phase, llm_relay, artifacts, log_stream, pythons[], uv}` (probed
with the same `node`/`python3` a job gets; `pythons` lists the extra interpreters for project venvs, `llm_relay` is false
when the relay selftest failed at startup, see "Remote lane jobs"). The queue keeps the latest report
per runner and serves it on `GET /api/cpu/runners`; it treats caps older than about 3 minutes as absent, so an older image
that stops reporting cannot inherit them. The queue compares a stage's needs (node >= 23 for `mock.module`, the python
minor, third-party imports vs `py_modules`, sqlite3) with these instead of hard-coding the image. Jobs have no network and
`PIP_NO_INDEX=1`: add a python package by editing `requirements-runner.txt` and updating the container, or build a
per-job venv in `spec.setup` (below).

It is a pull-based worker for a queue **you provide**: it needs a queue API that implements the contract below (a reference
implementation is in `reference/queue_server.py`) and a shared token that the queue issues to the runner through a one-time
enrollment code. It is not useful on its own.

Image: `ghcr.io/frindle/llm-offload-cpu-runner:latest` (linux/amd64, linux/arm64; also `:<short-sha>` and `:vX.Y.Z` tags). The
agent code is baked into the image, so updating the container updates the agent.

## Install from the Unraid Docker UI
Prerequisite: the queue API is reachable from Unraid at `http://<queue-host-lan-ip>:7684`.

1. **On the queue host** mint an enrollment code and note the API URL it prints (`cpu_lane.py` is the queue-side module of the
   maintainer's own queue; the enroll and config endpoints are specified in "Queue API contract" if you write your own):

       python3 ~/bin/cpu_lane.py enroll-code        # or: scripts/enroll.sh
       CPU_RUNNER_API=http://<queue-host-lan-ip>:7684
       CPU_RUNNER_ENROLL_CODE=...                     # single use, valid 1 hour

2. **In Unraid**: Docker tab > Add Container. Easiest: Settings > Docker (advanced view) > *Template repositories*, add
   `https://github.com/frindle/llm-offload`, then Add Container and pick **dispatch-cpu-runner**. (Or paste
   `unraid/dispatch-cpu-runner.xml` into `/boot/config/plugins/dockerMan/templates-user/`, or fill the form by hand with
   the repository `ghcr.io/frindle/llm-offload-cpu-runner:latest`.)
3. Paste **Queue API URL** and **Enrollment code**. Set Network Type `br0` and a free Fixed IP; for a fixed MAC add
   `--mac-address=<locally administered MAC>` to Extra Parameters. Apply.
4. On first start the container exchanges the code for the shared token over the LAN and stores it at
   `/mnt/user/appdata/dispatch-cpu-runner/state/token` (0600). You can now clear the code field. Check
   `docker logs dispatch-cpu-runner` for `enrolled`, `selftest ... PASS`, `api_ok`, and `python3 ~/bin/cpu_lane.py summary`
   on the queue host for the runner.

Paths on Unraid: `/mnt/user/appdata/dispatch-cpu-runner/{state,cache}`. Nothing else is needed on Unraid; there is no file
push from the queue host. Equivalent compose file: `docker-compose.yml` + `.env` (see `env.example`) in the same directory.

### Network identity (fixed IP and MAC)
Containers here normally use the default bridge; this one is a deliberate exception so the firewall/router sees a stable
device: a fixed IP on Unraid's `br0` macvlan and a fixed, locally administered MAC (set both in `.env` for compose, or in
the template's Network field and Extra Parameters). If your router quarantines unknown MACs or hands out reservations,
allow/reserve that MAC. Macvlan caveat: a macvlan container cannot talk to the Unraid host itself, only to other LAN hosts
(the queue API is on another host, so this is fine).

### Update
The Unraid Docker tab's *Check for updates* / *Apply update* does not pick up new builds of this image, so update from
the Unraid shell. Which command depends on how the container was installed:

- **From the template** (Docker tab > Add Container): pull the new public image, then recreate the container from its
  saved template (token, cache, IP and MAC persist):
  ```
  docker pull ghcr.io/frindle/llm-offload-cpu-runner:latest
  /usr/local/emhttp/plugins/dynamix.docker.manager/scripts/update_container dispatch-cpu-runner
  ```
- **With `docker-compose.yml`** (the Docker tab lists the container as *3rd Party*; it has no template, so
  `update_container` cannot recreate it and the old agent keeps running): from the deploy dir,
  ```
  cd /mnt/user/appdata/dispatch-cpu-runner && docker compose pull && docker compose up -d
  ```
  `up -d` recreates the container only when the image changed; state, cache, IP and MAC persist.

Check: `docker logs --tail 30 dispatch-cpu-runner | grep start` shows the new `version=` (or, on the queue host,
`cpu_lane.py` status: `runners[].caps.agent`). From the queue host, `./update.sh --restart` does the template update
through the Unraid GraphQL API (`--dry-run` shows what it would do). Development override: `docker-compose.dev.yml` builds locally and bind-mounts
`./agent` for hot reload (the agent re-execs itself when its file changes).

### Re-enroll / rotate the token
On the queue host: `scripts/enroll.sh --rotate` (rotates the shared token: every runner now gets 401, then mints a code).
Put the new code in the container's *Enrollment code* field and apply. On start the stored (now rejected) token is replaced
automatically. With no fresh code the container logs `token_rejected` with the exact command to run and reports unhealthy.
A pasted `CPU_RUNNER_TOKEN` is a fallback only; it is never rotated for you.

### Settings pulled from the queue
`concurrency`, `lease_s`, `max_job_timeout_s`, `cache_max_entries`, `poll_s`, `node_options` and the disk limits
`lane_max`, `min_free_gb`, `uv_cache_max_gb`, `npm_cache_max_gb` and `nm_cache_max_gb` (see "Disk use") are pulled from
`GET /api/cpu/config` at start (queue host: `python3 ~/bin/cpu_lane.py config concurrency=3`, applied on next container
start). Any env var set on the container wins. `isolation`, `CPU_RUNNER_ACCEPT` and `CPU_RUNNER_DISK_CHECK_S` are never
remote. Container limits (`--cpus=16 --memory=40g`, in Extra Parameters)
bound the total; defaults are 5 concurrent jobs sharing 16 CPUs / 40 GiB (about 3 CPU / 8 GiB each; `NODE_OPTIONS` heap 6 GiB worst case x 5 = 30 GiB fits). The runner reports `slots` on every claim; the queue derives busy/saturated per runner. The node_modules cache is flock-guarded per lockfile key, entries touched within 10 min are never evicted, and every job has its own checkout, so two stages of the same worktree never collide.

## Security
- **The token** is the one secret. It is never in the image, the template, git or logs. It reaches the container over the
  LAN once via a single-use, one-hour code (stored hashed on the queue side, constant-time compared, failures rate limited
  and slowed, requests that look proxied or CDN-fronted are refused) and is stored 0600 in the container's state volume.
  Protect `/mnt/user/appdata/dispatch-cpu-runner/state` like a password file. Jobs never see it (clean job environment).
- The enrollment endpoint sends the token in plaintext HTTP on your LAN; do not enroll over an untrusted network. Use
  `--rotate` if a code or token might have leaked.
- Job code runs with no network (empty netns, loopback only) as uid 10001 with an empty capability set and
  `no-new-privs`. `CPU_RUNNER_ISOLATION=required` (default) makes the agent refuse to start if it cannot prove the
  isolation (startup selftest). No docker socket is mounted.
- The container keeps only `SYS_ADMIN NET_ADMIN SETUID SETGID SETPCAP CHOWN DAC_OVERRIDE FOWNER KILL` (everything else
  dropped), to create the namespace and drop privileges. `SYS_ADMIN` is broad: the safety rests on the wrapper dropping
  everything before job code runs. If namespace creation fails, add `--security-opt seccomp=unconfined`.
- The queue API must be LAN-only and enforce the token itself.
- Model keys never reach the runner: `spec.llm` calls are relayed to the queue host, which adds the key (see "Remote lane
  jobs"). `spec.setup` runs third-party build code WITH network (as the job user, like the dependency install).

## CI jobs in a throwaway VM
The runner can also run GitHub Actions jobs, each in its own KVM virtual machine that is deleted afterwards (for tests and
image builds that outgrow GitHub's hosted runners). It is off until the queue lists repos: `cpu_lane.py config ci_repos=owner/name,owner/other`.

How it works. The agent (root) polls each repo every 20 s (ETag / If-None-Match) for queued runs and jobs. A job is taken
only if its labels include `ci_label` (default `unraid`) and are all within `self-hosted, linux, x64, <ci_label>`. A run
from `pull_request_target`, or from a pull request / review / `workflow_run` whose head repository is not the repo itself
(a fork), is refused before anything is minted, so fork code never reaches the runner. For each job the agent mints a
downscoped installation token (one repo, only the permission the call needs, memory only), asks GitHub for a just-in-time
runner config (`unraid-ci-<job id>`), puts it on a seed ISO in RAM, and boots the VM: qemu with KVM as an unprivileged
user (`civm`) with only `/dev/kvm`'s group, virtio disk and net, no host shares, USB or display. The guest reads the seed,
runs the one job as a non-root user in the docker group, and powers off. If no job starts within 10 minutes, or the job
passes `ci_job_timeout_min`, the VM is killed and the runner registration deleted. The overlay, seed and serial log are
removed in every case (and swept at startup).

### Windows jobs (one-off Windows Server VM)
A job that asks for `runs-on: [self-hosted, windows, x64, unraid]` (the label set `self-hosted, windows, x64, <ci_label>`,
plus at most one per-job label) gets a fresh Windows Server 2025 Evaluation VM instead of a Linux one; a job that asks for
both `linux` and `windows` is ignored. Linux jobs are unchanged. The guest autologs on as a local `runner` user; a logon
task in that desktop session (so GUI steps work) reads `jit` from the seed CD, runs the Actions runner once and shuts the VM
down. Installed in the image: PowerShell 7, .NET 8 SDK, Git, ffmpeg and the Actions runner, all pinned with checked hashes
(`agent/winimage.py`). Progress and job start/end lines go to COM1, i.e. the serial log; the jit never does.

Build the image once (about 45 to 90 minutes; downloads the 6 GB eval ISO into the images folder, needs about 48 GB free on
the images share, where the install disk is written, and 6 GB of RAM for the build VM): `docker exec <runner> python3 /opt/runner/agent.py ci-image-windows`. When a CI agent is running it does the
build itself once no VM runs. The eval ISO has no published hash: the size is pinned and the first download's sha256 is
recorded in the state dir (set `WIN_ISO_SHA256` in `winimage.py` to pin it). The image is rebuilt on its own once it is 150
days old (the eval ends at 180); a Windows image that was never built is not built unasked.

Size and admission: 6 GB RAM and 4 vCPU per Windows VM (`ci_win_vm_mem_gb`, `ci_win_vm_cpus` via the environment
`CPU_RUNNER_CI_WIN_VM_MEM_GB` / `CPU_RUNNER_CI_WIN_VM_CPUS`), plus up to 6 GB of overlay on the RAM disk, so admission counts
12 GB per Windows VM before starting one, on top of the usual host memory, `ci_max_vms` and RAM-disk guards. Windows VMs do
not feed the measured Linux averages. A Windows job waits (without holding up Linux jobs) while there is no image or no room.

The App private key (a host file, root 0600) is mounted read-only; only the root agent reads it (through `openssl`, so
python never holds it). The job user and the VM user cannot open it (`agent.py ci-check` tests that). Tokens, the key and
JIT configs are never logged or reported; anything token-shaped is cut from the rows the queue stores.

Network: qemu user-mode networking from the container's namespace, plus an nftables table (`inet ci_vm`) matching the VM
user's uid that drops RFC 1918, 100.64/10, 169.254/16, 127/8, fc00::/7, fe80::/10 and multicast, except DNS to the
container's resolvers. If the rules cannot be installed and read back (needs `NET_ADMIN`, already granted), no VM boots
and the job keeps its attempts. The home WAN address is NOT blocked by default: the agent cannot learn it without asking a
third party, and with hairpin NAT on the router a VM could reach your port-forwarded services through it. Name it in
`CPU_RUNNER_CI_BLOCK_EXTRA` (comma-separated CIDRs or host names, e.g. your dynamic-DNS name; names are resolved at
every rule install, and one that does not resolve stops VMs from booting rather than leaving the hole open).

Auto-scaling (`ci_scale=auto`, the default): the number of VMs follows what the host has free, with no hardware numbers
in the config. A VM starts only when all hold: running VMs < ceiling (`min(ci_max_vms, container CPUs / 1.5, memory /
(expected RAM + RAM-disk need))`); the VMs' RAM plus the new one's stays within `ci_mem_share` (0.5) of what the runner and the host's
available memory add up to; the container has the expected need plus 1 GB free; `/run/ci` has the expected disk free; at
least `ci_min_idle_cores` (2) cores were idle over 60 s after counting 2 per VM started in the last 90 s; CPU pressure
(PSI some avg60) is under `ci_cpu_psi_max` (20) and memory pressure under `ci_mem_psi_max` (5); and 20 s passed since the
last start (one poll keeps launching down its list, waiting out those 20 s, for up to 5 min). The expected need is the p90 of the peak RAM and disk of the last 50 finished VMs plus 15 % (never under 1 GB;
the config values until 10 VMs have finished). Without `/proc/pressure` the load average stands in. Auto VMs get the
online CPUs minus 1 (min 2; `ci_vm_cpus` > 0 caps it) and max(4, p90 RSS x 1.5) GB. No cores are pinned. The claim body
and status carry `ci_limit` (`now`, `ceiling`, `reason`, `expect`). `ci_scale=fixed` restores the old behaviour (`ci_max_vms`
VMs sharing the job slots). CPU overload never stops a VM; it only holds launches until pressure has been low for 2 minutes.
A memory emergency (MemAvailable under max(2 GB, 3 %), or memory PSI full avg10 > 10 % for 20 s) stops the newest VM (at
most one per minute) and lists its job; once its run has completed and admission passes, it is re-run with
`rerun-failed-jobs` (at most twice per run; needs the app's Actions write permission, else `ci_limit` says so and it
retries hourly). If qemu supports free-page-reporting the VMs boot with it.

Queue tunables (`cpu_lane.py config ...`): `ci_repos` (default none), `ci_scale` (auto), `ci_max_vms` (1, 0..1024, an optional ceiling), `ci_vm_cpus` (0 = auto), `ci_vm_mem_gb`
(0 = auto), `ci_mem_share`, `ci_min_idle_cores`, `ci_cpu_psi_max`, `ci_mem_psi_max` (see above), `ci_vm_disk_gb` (20: the guest's disk size and its per-VM allowance on the `/run/ci` RAM disk, reserved with the
memory; a VM does not boot while `/run/ci`'s free space, minus what the running VMs may still grow into, is below it;
`/run/ci` must be at least this big), `ci_vm_disk_reserve_gb` (0 = off: reserve the whole guest disk; otherwise
the per-VM reserve in GB, capped at `ci_vm_disk_gb`. Real writes are usually far below the guest disk, so a smaller
reserve fits more VMs; a VM that writes past the full guest disk is still stopped. Size `/run/ci` plus `ci_max_vms` x
`ci_vm_mem_gb` within the container's memory, since tmpfs pages count against it; a warning is logged and shown by
the doctor otherwise, and a full `/run/ci` stops VMs as failed), `ci_job_timeout_min` (180), `ci_label` (unraid). A VM whose disk fills `/run/ci`,
or that writes more than 64 MB of serial output, is stopped as failed at once. The image build waits until no job VM
runs, and no VM launches while it builds. A VM takes its share of the agent's job slots (by CPUs or memory, whichever is
larger) so queue jobs and VMs never oversubscribe the container. Progress is reported to `POST /api/cpu/ci` and the
latest rows show in `GET /api/cpu-lane` under `ci`.

Base images. The images live on `/ci-images`, an owner-set array share with no cache (it may be exported over SMB/NFS or
hold other containers' data), and nothing on it is trusted. The image is built in a root-only folder on `/run/ci`, its
sha256 is taken from the bytes written there and recorded in the agent's root-only state dir, and then it is copied into
a folder on the share that the agent created itself (`dispatch-cpu-runner-ci/`; if something else sits at that name, or
the folder is not root's or is group/other-writable, it is left alone and a fresh `dispatch-cpu-runner-ci-<hex>/` is made
and recorded instead). Before every boot the image is opened without following symlinks, checked (regular file, root's,
size) and hashed through that open file, and qemu is handed that same open file (`-add-fd`, the overlay's backing file is
`/dev/fdset/1`): qemu never opens a path on the share, so swapping the file after the check changes nothing. The share
root should be root's and not group- or other-writable (on the host: `chown root:root <folder> && chmod 0755 <folder>`);
if it is, the agent logs one warning at startup and keeps going (another user could then only rename the folder away and
stop CI until a new one is made). It never falls back to `/cache`.

Out of scope: anyone with uid 0 on the host (or in the container) is trusted. A root writer can change the image file
in place after it was checked, or the tmpfs, the state dir or the key; none of that is defended against. The checks
above are for the other users of the share and of `/cache`, not for root. The verified images are not copied to
tmpfs for the same reason (it would cost 3+ GB of RAM a VM and protect nothing against root).

The CI side keeps its files where the job user cannot reach them. `/run/ci` must be root-owned with no group or other
bits (`mode=0700` on the tmpfs): the agent checks that at startup and, if it is not, turns CI off for that run with one
log line (`ci_disabled_tmp_not_private`) while the rest of the runner carries on. Per-job folders there are made with a
plain mkdir (a name that is taken is never adopted: a fresh `-<hex>` name is used) and are only ever removed through the
descriptor of the folder the agent made. The cache locks of the dependency cache live in the agent's state dir
(`cache-locks/`), never under `/cache` (the job user owns it), and are waited for at most 60 s: a job that cannot get
the lock in time installs its dependencies into its own work dir without the cache and leaves the cache alone (one
`cache_lock_busy` line), so a long install of one job never fails another.

Setup (owner, once):
1. Compose installs: put the two ids, `CPU_RUNNER_CI_KEY_FILE` (the key's host path, root 0600) and
   `CPU_RUNNER_CI_IMAGES_HOST` (the array share path) in `.env`, then start with the override file:
   `eval "$(sh scripts/host-limits.sh .env)" && docker compose -f docker-compose.yml -f docker-compose.ci.yml up -d`
   (`host-limits.sh` clamps explicit CPU/memory/tmpfs values to the host and defaults `CPU_RUNNER_CI_MEM` to RAM minus max(8 GB, 15 %)). `docker-compose.ci.yml` adds `/dev/kvm`, the
   key as a read-only long-syntax bind (`create_host_path: false`), the `/ci-images` share, a root-only RAM disk
   (`/run/ci`, mode 0700, no fixed size unless `CPU_RUNNER_CI_TMPFS` is set) and a memory limit (`CPU_RUNNER_CI_MEM`). Without the override the runner starts
   exactly as before, on a host with no KVM or key file. If Docker caps all containers together, add
   `-f docker-compose.parent-mem.yml` so CI also leaves room under that shared limit. Template installs: see `unraid/CI.md` (the template itself
   stays CI-free). `docker compose pull && up -d` alone does not apply compose or template changes.
2. `docker exec dispatch-cpu-runner python3 /opt/runner/agent.py ci-check` (PASS lines for the key, KVM, nft, tmpfs,
   the share and the image).
3. The base image builds itself on first use (a few GB; Ubuntu 24.04 cloud image verified against Canonical's
   SHA256SUMS, Docker CE from Docker's apt repo, the Actions runner at a pinned version and sha256). Whenever no image
   passes the check (none yet, or one changed on the share) a new one is built at once, retried at most every 30 min
   after a failure; it is also rebuilt weekly, or when its runner is more than 21 days behind the latest release. The
   newest two are kept. `agent.py ci-image` builds one by hand; while the agent runs, it asks the running agent (which
   holds the CI lock) to build and waits for the answer. The guest has a job-started hook that refuses
   `pull_request_target`, `workflow_run`, fork pull requests and any run of another repo than the one the VM was booted
   for (the seed carries it), and the build fails if the hook is not installed and executable. A JIT runner is not
   bound to one job: GitHub may hand it any queued job of that repo whose labels it covers, which the hook allows. After
   each VM the agent re-checks the booted job and, if still queued, launches again (at most 3 failed VMs, 10 in all; a
   VM that ran a job of another run or another repo is refunded and does not count, but at most 200 of those an hour per
   repo are allowed (in a burst nearly every VM runs some other queued job of the repo, which is still its work): past that CI waits for that repo until the hour is up, one `ci_repo_bounce_paused` line; a VM that
   ran a matrix sibling of the same run is refunded too (attempt and launch) and is no bounce, so a big matrix cannot
   strand a job; those refunds are capped per job at the run's job count, past which a sibling counts as an ordinary
   launch). The bounce counts and the
   pause are kept in the state dir, so a restart does not clear them; a paused repo never holds up another repo.
   Queued jobs are launched water-fill across repos: each pick takes the repo with the fewest VMs (those it holds now plus those
   already picked in this tick), then the one launched for longest ago (never served first; ties by the oldest job id), and
   hands out that repo's oldest job. So when several slots free in one tick they still end level, and one repo with a long backlog
   cannot hold every VM slot while the others wait. A job found already taken does not count as a VM for its repo.
   A launch refused before boot (no verified image, no room on `/run/ci`, nft rules not in place, the agent draining,
   or an image that could not be read just now: EMFILE, EIO, EACCES, the Unraid mover moving it) does not count and is
   retried on the next tick. Only a failed integrity check (owner, mode, size, sha256, a link) drops an image at once.
   An image that cannot be read is looked at again on every tick, launch due or not: if it stays unreadable for 3 ticks
   in a row, VMs boot from the newest older image that still verifies (or, with none, a new one is built under the
   30 min limit) until it reads again; a file that is missing for 3 ticks in a row is forgotten and rebuilt. One
   `ci_image_unreadable` line when that starts and one `ci_image_unreadable_ended` when it ends; the tick counts are kept
   in the state dir, so a restart neither clears nor adds to them. Leftover offline `unraid-ci-*` runners are deleted
   at startup and hourly (never one a running VM is still waiting for).
4. Private repos need the App's Actions: Read permission; without it the repo is skipped with one log line (`ci_repo_skipped`).

## Sizing
Defaults: 5 concurrent jobs (raised from 2 on 2026-10-10; the host is 44 cores / 88 threads / 256 GiB), container limit 16 CPUs / 40 GiB (64 GiB with `docker-compose.ci.yml`: the CI virtual machines' RAM disks and memory count against it), `NODE_OPTIONS=--max-old-space-size` per job, jobs `nice`d (5).
Scale by raising concurrency, `--cpus` and `--memory` together.
At most `CPU_RUNNER_LANE_MAX` (2) of the concurrent jobs are lane jobs (`spec.setup` / `spec.llm`, the longer ones that
need a prepared environment); the other slots take plain jobs. Disk: up to about 20 GB of caches in `/cache` plus the
checkouts of the running jobs in `/work`, and the runner wants `CPU_RUNNER_MIN_FREE_GB` (6) free on both before it
takes a lane job. See "Disk use".

## Disk use
The runner shares the server's disk with everything else on it, so it caps what it keeps and holds work back when space
runs low. This is a heuristic, not a quota (see "Not a hard limit" below).

Where the space goes:
- **`/work`**: the checkouts of the jobs running now. It is Docker storage (the Unraid template does not map it;
  `docker-compose.yml` uses the named volume `cpu-runner-work`). Each job's dir is removed when the job ends and `/work`
  is wiped at every start.
- **`/cache`** (`/mnt/user/appdata/dispatch-cpu-runner/cache`): the npm cache (`npm/`), the node_modules copies (`nm/`)
  and the uv cache (`uv/`). Appdata already sits on the cache pool, so no extra share is needed. Caps: npm 4 GB,
  node_modules copies 6 GB and `CPU_RUNNER_CACHE_MAX` (8) entries, uv 10 GB: about 20 GB worst case. Everything in it is
  rebuilt on demand, so exclude this directory from appdata backups.

Settings (container env; all but the last two also come from the queue, see "Settings pulled from the queue", and an
env var wins):
- `CPU_RUNNER_LANE_MAX` (2): most lane jobs running at once. Plain jobs do not count and fill the other slots. `0`
  turns lane jobs off on this runner.
- `CPU_RUNNER_MIN_FREE_GB` (6): free space `/work` and `/cache` must each have for the runner to claim a lane job.
- `CPU_RUNNER_UV_CACHE_MAX_GB` (10), `CPU_RUNNER_NPM_CACHE_MAX_GB` (4), `CPU_RUNNER_NM_CACHE_MAX_GB` (6): the cache caps.
  `CPU_RUNNER_CACHE_MAX` (8) is the entry limit for the node_modules copies.
- `CPU_RUNNER_DISK_CHECK_S` (120, at least 5): seconds between the disk thread's passes. Env only.
- `CPU_RUNNER_ACCEPT` (`all`): `all` or `lane`. Env only: the queue cannot change it. `lane` makes this a lane-only
  runner, see below. Any other value is fatal at start (the log says `CPU_RUNNER_ACCEPT must be all or lane`, exit
  code 3).

What the runner does:
- Below `CPU_RUNNER_MIN_FREE_GB` free on `/work` or `/cache` (whichever has less) it claims no lane job; below 2 GB (or
  `CPU_RUNNER_MIN_FREE_GB`, if that is lower) it claims no job at all. At the lane limit it claims plain jobs only.
- Every claim tells the queue what it will take (`accept`) and why it takes less (`hold`), so a job nobody can take
  shows the reason in its `waiting` text and on the queue dashboard, for example `lane-job limit: 2 of 2 running` or
  `low disk: 3.1 GB free on /work, lane jobs need 6.0 GB`.
- The disk thread measures `/work` and the caches (first pass 5 s after the start, then every
  `CPU_RUNNER_DISK_CHECK_S`; a cache is re-measured after a job that touched it, and all of them every 6 h) and sends
  the report with the claims.
- A uv or npm cache over its cap is cleared whole once no job is running. Claims pause meanwhile (the queue shows
  `clearing the npm cache (over its cap)`), so one long job can hold up new work until it ends; then the cache is
  deleted and claims resume. A cache still over its cap after that is left alone for an hour.
- node_modules copies are evicted oldest first after each install: beyond the entry limit, then until the rest fits the
  cap. A copy used in the last 10 minutes is never evicted.

A lane-only runner (`CPU_RUNNER_ACCEPT=lane`) is for a second runner next to the main one: it takes only lane jobs
(`spec.setup` / `spec.llm`) and leaves the plain jobs, the gate jobs, to the main runner. Its claims always carry the
hold `lane-only runner (CPU_RUNNER_ACCEPT=lane)`, so a plain job whose every online runner is lane-only waits with that
text (with several runners `waiting` lists one reason per runner, `r1: ...; r2: ...`). A plain job queued ahead of a
lane job does not block it: the queue skips the plain job (its attempt is not touched) and hands the lane job over. The
other limits still apply: `CPU_RUNNER_LANE_MAX` caps how many lane jobs it runs at once (at that limit it claims
nothing), and the free-space floors and cache caps work as above. A runner with `all` never sends the `plain` hold.

Not a hard limit: one job can still fill the disk between two checks, and a full `docker.img` (Unraid's Docker storage,
where `/work` lives) hurts every container on the server, not only this one. If jobs are big, lower
`CPU_RUNNER_LANE_MAX` or `CPU_RUNNER_CONCURRENCY`.

Update the queue API before the runner. A queue from before `accept` ignores it and may hand a lane job to a runner that
will not run it: the runner gives it straight back (log event `claim_refused`, with a hint to update the queue) and
waits 30 s before its next claim. A lane-only runner needs a queue that knows `accept` `lane`: a queue from before it
treats `lane` as `all` and hands the runner plain jobs, and the runner gives each one back, which costs that job an
attempt.

## Layout
- `agent/agent.py` the runner (claim loop x N threads, heartbeat, deps cache, isolation, enrollment, results)
- `client/cpu_job.py` `submit_cpu_job(...)` for the queue side (+ local fallback)
- `reference/queue_server.py` in-memory reference implementation of the API
- `tests/` unit and end-to-end tests (`python3 -W ignore -m unittest discover -s tests`)
- `scripts/enroll.sh` (queue host: mint code / rotate token), `update.sh` + `scripts/unraid_restart.py` (optional Unraid GraphQL update)
- `Dockerfile`, `docker-compose.yml`, `docker-compose.dev.yml`, `env.example`, `unraid/dispatch-cpu-runner.xml` (+ `icon.png`)

## Design
Per job: claim (lease) -> download bundle/patch/tools -> `git clone` bundle into a fresh tmp dir
(+ `git apply --binary` of the uncommitted diff) -> find `package-lock.json` (cwd upward) ->
deps -> run command in an empty network namespace as an unprivileged user -> kill the process
group on timeout -> POST exit code, stdout/stderr tails (64 KB), timings.

- **Shipping**: `git bundle create HEAD` (full history, default) or `mode="archive"` (tree only, much
  smaller; a throwaway git repo with one commit is created on the runner). Dirty + untracked
  (non-ignored) files travel as `git diff --binary` built from a temporary index: the worktree's real
  index is never touched. Extra helper scripts (e.g. `verify-relevance.py` from a tools dir) go in
  `tools={name: path}` and appear in `$JOB_TOOLS`.
- **Dep cache** (`/cache`, bind-mounted from appdata): key = sha256(package-lock.json +
  package.json + prisma/schema.prisma + node major + arch). Miss: `npm ci --prefer-offline` (+ `prisma generate`
  if prisma is a dependency, network allowed in this phase only), then `cp -a node_modules` into the cache.
  Hit: `cp -a` from the cache. Shared npm cache at `/cache/npm`. Per-key flock so concurrent runners don't
  double-install. LRU prune to `CPU_RUNNER_CACHE_MAX` (8) entries and `CPU_RUNNER_NM_CACHE_MAX_GB` (6), see "Disk use". Reported as `timings.deps.cache = hit|miss|none`.
- **Env**: jobs get a clean environment (never the agent's, so the token cannot leak) plus spec env keys
  that match `CPU_RUNNER_ENV_ALLOW` (`VERIFY_*,DISPATCH_*,TEST_*,NODE_ENV,CI,TZ,LANG,LC_*,PRISMA_*,DATABASE_URL`).
- **Timeout**: job in its own session; SIGTERM -> 5 s -> SIGKILL on the group; inside the netns wrapper
  `--pid --fork --kill-child` also tears down every descendant.
- **Lease**: claim returns a `lease_token`; heartbeat every 15 s extends it. 409 on heartbeat = lease lost:
  the job is killed and no result is posted. If a runner dies, the lease lapses and the queue re-queues
  (max 3 attempts, then `failed_infra`). SIGTERM: stop claiming, wait `SHUTDOWN_GRACE_S`, kill, `release`.
- **Logs**: JSON lines on stdout (`docker logs`). Healthcheck = loop heartbeat file.

### Isolation (no network for job code)
Method: the supervising agent (root, but `cap_drop: ALL` + only `SYS_ADMIN NET_ADMIN SETUID SETGID SETPCAP
CHOWN DAC_OVERRIDE FOWNER KILL`) runs each job as

    unshare --net --pid --fork --kill-child -- sh -c 'ip link set lo up; exec "$@"' sh \
      setpriv --reuid=10001 --regid=10001 --clear-groups --bounding-set=-all --inh-caps=-all --no-new-privs <cmd>

i.e. an empty network namespace (loopback only, brought up so localhost test servers work, no DNS/route),
then privileges dropped to uid 10001 with an empty capability bounding set. No docker socket, no sibling
containers. Chosen over `docker run --network none` per job (needs the docker socket = root on the host).
`CPU_RUNNER_ISOLATION=required` (default) makes the agent probe at startup and **refuse to start (exit 3)**
if the wrapper does not produce a namespace containing only `lo`. `selftest` asserts: only `lo`, 1.1.1.1 and a LAN IP
unreachable, DNS fails, loopback bind works, uid != 0, CapEff = 0.
**Verification status**: A CI/dev sandbox container whose seccomp blocks `unshare` could only test the
fail-closed behaviour and command shape; the real namespace is proven by the `selftest` the container runs at every start.
Troubleshooting: if it cannot create a namespace, add `--security-opt seccomp=unconfined` to Extra Parameters (compose: `security_opt`).
The dependency-install phase has network (it must) and runs as the unprivileged user; so does `spec.setup`.

## Remote lane jobs
Optional spec fields for longer jobs that need a prepared environment, model calls, files back and live output. Each
has a cap the queue checks before it sends one (`setup_phase`, `llm_relay`, `artifacts`, `log_stream`). The client
sets them with `submit_cpu_job(..., setup=, llm=, artifacts=, on_log=, on_progress=, cancel_if=)`.

- **`setup`** `{cmd, timeout_s}` (or just the cmd string): runs after deps and before the run, in the job's cwd, as the
  job user WITH network. Under the full wrapper it gets its own pid namespace, so nothing it starts survives into the
  isolated run. Env: the job env without `PIP_NO_INDEX`, plus `UV_CACHE_DIR=/cache/uv` and `UV_PYTHON_DOWNLOADS=never`
  (use the baked interpreters, e.g. `uv venv --python 3.12 .venv && uv pip install -r requirements.txt`). Output goes to
  `out/setup.log`. The timeout is clamped to `CPU_RUNNER_SETUP_TIMEOUT_S` (1800). A failure is an `infra_error`
  `setup failed (rc=N | timed out after Ns): <last 2000 bytes of setup.log>` and the run never starts. Timing: `setup_s`.
- **`llm`** (`true`, or a dict of limits the queue applies): the job gets `CPU_RUNNER_LLM_URL`, an OpenAI-style base URL
  (`http://127.0.0.1:41651/v1` inside the netns). Only `POST /v1/chat/completions` and `GET /v1/models` are forwarded;
  anything else gets a 404 from the relay. Path: job -> `agent.py relay` (in the netns, as the job user) -> unix socket
  `out/llm.sock` (0600) -> agent -> `GET|POST /api/cpu/jobs/<id>/llm/v1/<models|chat/completions>` with the runner token
  and `X-Lease-Token` -> the queue host checks the job, its lease and its limits, adds the model key and forwards. The key
  never reaches the runner and the runner token never reaches the job. Request bodies are capped at 16 MiB; each call
  may take up to `CPU_RUNNER_LLM_TIMEOUT_S` (1200). Timing: `llm: {calls, errors}`. At startup `relay_selftest` proves
  the relay inside a real netns; if it fails, the caps say `llm_relay: false` and only llm jobs are affected.
  While the queue host's models are held (a Darkbloom Sandbox hold unloads them), the queue keeps llm jobs pending
  (others are still claimed) and says why in the job's `waiting`; a call from a job already running waits for the hold
  to lift and, if it does not in time, gets 503 `sandbox_hold` with `Retry-After`. The client leaves that wait out of
  `claim_timeout_s` and reports it in `result.llm` (`{calls, errors, held, hold_wait_s}`, from the queue's counts).
- **`artifacts`** (`true`): the job gets `CPU_RUNNER_ARTIFACTS`, an empty dir. After the run, the agent packs it with
  `tar -czf` run as the job user (links are stored, never followed), capped at `CPU_RUNNER_ARTIFACTS_MAX` (256 MiB
  compressed), and `PUT`s it with `X-Lease-Token`. The result carries `artifacts: {bytes, sha256, http[, warning]}` or
  `{error}`; an artifacts problem never changes the exit code. The client downloads the tarball and checks size and
  sha256 (`result.artifacts_path`). Extract it with a safe extractor: it is job output.
- **`log_stream`** (`true`): every `CPU_RUNNER_LOG_INTERVAL_S` (3 s) the agent posts new output, `setup.log` first and
  then stdout (stderr is only in the result tail), to `POST jobs/<id>/log`. The queue appends at `off`, so a resent
  chunk is harmless; it answers 416 `{size}` when it holds fewer bytes than `off` (it lost some, e.g. a restart), and the
  agent carries on from `size`. Capped at `CPU_RUNNER_LOG_MAX` (32 MiB) with a `[cpu-runner] log truncated` note. The
  agent stops streaming after 20 failures in a row or on 400/403/404/409/410/413; the job itself carries on.
- **Progress** (every job): `CPU_RUNNER_PROGRESS` names a file; its first line (printable, at most 200 chars) goes out
  with every heartbeat and log post as `progress`, with `phase` (`materialize|deps|setup|running|artifacts|done`).
- **Cancel**: `DELETE jobs/<id>` works in every phase, setup included (the next heartbeat returns `cancel:true`; the job
  is killed and nothing is posted). The client cancels on `cancel_if()` and when its caller is interrupted.

Job dir (`/work/job-<id>-*`, root 0711): `checkout/ home/ tmp/ tools/ art/` belong to the job user; `out/` (root 0711)
holds `stdout`, `stderr` and `setup.log` (created by the agent, written through inherited fds), `progress` (job user) and
`llm.sock`; `dl/` (root 0700) holds the downloaded payload, patch and tools.

Known limits:
- All jobs share uid 10001, so a concurrent job could reach another job's files and relay socket (for example through
  `/proc`) and spend its model calls. Per-slot uids would close this.
- `/tmp`, `/cache/npm` and `/cache/uv` are shared and writable by every job.
- Setup runs third-party build code with network.
- A model call in flight when its job ends still finishes upstream; the queue's per-job limits bound this.
- Without the full wrapper (`unshare --net` only), setup gets no pid namespace: a process that leaves the setup's
  process group (`setsid`) can outlive it.

## Queue API contract (reference: `reference/queue_server.py`)
All under `/api/cpu/`, header `Authorization: Bearer <token>` (compare constant-time; `GET health` and `POST enroll` are
unauthenticated). These routes must be LAN-only and check the token themselves (refuse proxied/CDN-fronted requests).

Producer (client):
- `POST jobs` `{spec,label,stage,bundle_id}` -> 201 `{id}`; status `uploading`.
  spec: `{cmd, cwd, timeout_s, env{}, payload_kind: bundle|archive, lockfile_hash, stage, network: "none"}`, plus
  optional `setup`, `llm`, `artifacts`, `log_stream`, `extra_pkg_dirs`, `owner` (see "Remote lane jobs")
- `PUT jobs/<id>/payload` (bundle or tar), optional `PUT jobs/<id>/patch` (git diff), `PUT jobs/<id>/tools` (tgz)
- `POST jobs/<id>/ready` -> status `pending` (400 if no payload)
- `GET jobs/<id>` -> `{status: uploading|pending|running|done|failed_infra|cancelled, attempt, result, phase, progress,
  log_size, has_artifacts, llm_calls, llm_errors, llm_held, model_hold, waiting}`. `phase` through the llm counts
  belong to the current attempt. `model_hold`: a spec.llm job that is pending or running while the models are held.
  `waiting` (pending only, else null): why no runner has it, e.g. `no runner online`, `no runner reports <caps>`, the
  model hold, or the reason every online runner that could take it holds it back (the claim's `hold`, for example
  `lane-job limit: 2 of 2 running`; with several runners `<runner_id>: <reason>` joined by `; `); null when a runner
  that fits is online and the job is just queued.
- `GET jobs/<id>/log?off=N` -> the streamed log from byte N (raw), header `X-Log-Size`
- `GET jobs/<id>/artifacts` -> the job's artifacts tarball, or 404
- `DELETE jobs/<id>` -> cancel (pending -> cancelled; running -> heartbeat returns `cancel:true`)

Enrollment and config (agent, see "Enrollment"):
- `POST enroll` `{code, runner_id}` -> 200 `{token, runner_id, config}`; 403 for an unknown/expired/used code; 429 after repeated failures. Codes are single use.
- `GET config` -> `{config: {concurrency, lease_s, max_job_timeout_s, cache_max_entries, node_options}}`, plus optionally `poll_s`, `lane_max`, `min_free_gb`, `uv_cache_max_gb`, `npm_cache_max_gb` and `nm_cache_max_gb`; explicit env vars on the runner win; `isolation` is never remote.

Runner (agent):
- `POST claim` `{runner_id, lease_s, slots?, caps?, accept?, hold?, lane_max?, disk?}` (`caps`: capability report, see "Capabilities"; optional, unknown fields are ignored) -> 200 `{job:{id, spec(+has_patch,has_tools), attempt, lease_token}}` or 204.
  Atomic; picks the oldest `pending` job this runner can take (not a spec.llm job while the models are held; not a lane
  job when `accept` is `plain`; not a plain job when it is `lane`; the real queue also matches the spec's remote lane
  features to the runner's caps); sets lease_expires = now + lease_s and starts the attempt clean (no log, phase,
  progress, artifacts or llm counts from an earlier one).
  The limits (see "Disk use"): `accept` is `all` (also when absent or unknown), `plain` (hand out no lane job, i.e. none
  whose spec has `setup` or `llm`), `lane` (hand out lane jobs only, for a lane-only runner: a plain job stays queued
  with its attempt untouched and a lane job behind it is handed out) or `none` (hand out nothing: answer 204 but still
  store the rest). `hold` `{all?: why, lane?: why, plain?: why}` says why the runner takes less right now; each claim
  replaces the stored one, so a claim without `hold` clears it, and a pending job's `waiting` shows it once every online
  runner that could take the job holds it back (`all` holds every job, `lane` holds lane jobs, `plain` holds plain
  jobs; a lane-only runner always sends `plain`). `lane_max` (int) and `disk` (numbers: `work_gb, work_free_gb,
  cache_free_gb, min_free_gb, uv_gb, uv_max_gb, npm_gb, npm_max_gb, nm_gb, nm_max_gb`; sent when it changed and at
  least every 60 s) are kept for the dashboard. A queue that ignores `accept` may hand out a job the runner will not run:
  the runner answers with `release`.
- `GET jobs/<id>/payload|patch|tools` -> bytes
- `POST jobs/<id>/heartbeat` `{runner_id, lease_token, lease_s, phase?, progress?}` -> 200 `{cancel: bool}`; 409 if lease_token no longer holds
- `POST jobs/<id>/log` `{runner_id, lease_token, off, data_b64, phase, progress}` -> 200 `{size}`; 409 (lease); 400 (bad
  chunk); 416 `{error: "gap", size}` when `off` is past what the queue holds. Append `data[size-off:]`.
- `PUT jobs/<id>/artifacts` (body: the tarball, header `X-Lease-Token`) -> 200; 409 if the lease no longer holds
- `GET jobs/<id>/llm/v1/models`, `POST jobs/<id>/llm/v1/chat/completions` (header `X-Lease-Token`): 404 unknown job, 409
  lease, 403 the spec has no `llm`, 405 other method, 503 no upstream configured, 503 `sandbox_hold` + `Retry-After`
  while the models are held (counted in `llm_held`), else the upstream's status and body
  (502 if it is unreachable). The queue adds the model key and enforces its limits here.
- `POST jobs/<id>/result` `{runner_id, lease_token, exit_code, timed_out, stdout_tail, stderr_tail, timings, infra_error?}` -> 200 / 409
- `POST jobs/<id>/release` `{runner_id, lease_token}` -> job back to `pending`
- Server-side reaper (on every request or timer): `running` with lease_expires < now -> `pending` (attempt kept; at 3 -> `failed_infra`).

## Client / integration points
    from cpu_job import submit_cpu_job
    r = submit_cpu_job(worktree, "bash verify.sh", timeout_s=300, stage="final-verify",
                       cwd_rel=None, env={"VERIFY_X": "1"}, tools={"verify-relevance.py": path})
    r.ran_on  # "runner" | "local"; r.exit_code, r.timed_out, r.stdout_tail, r.stderr_tail, r.timings, r.fell_back
Falls back to a local subprocess (same timeout/process-group semantics) if `CPU_RUNNER_API` is unset, the API is
unreachable/unauthorised, no runner claims within `claim_timeout_s` (180), the job exceeds `max_wait_s`, or the
runner reports `infra_error`. `fallback=False` raises instead. Config: `CPU_RUNNER_API`, `CPU_RUNNER_TOKEN_FILE`
(default `~/.config/dispatch-cpu-runner/token`, a file you create).
(ship helper scripts via `tools`). Caveat: the command must be self-contained inside the checkout (+ `$JOB_TOOLS`); the runner has no network for the command itself.
`claim_timeout_s` counts only time spent pending, not a spec.llm job's wait behind a model hold, and a job put back in
the queue (its runner died or released it) gets a fresh window, as each new attempt gets a fresh `max_wait_s`
(default `timeout_s` + the setup timeout + 600). The fallback message carries the queue's reason (`no runner claimed
within 180s (no runner online)`, or a runner's hold such as `lane-job limit: 2 of 2 running`).

Remote lane jobs add `setup=`, `llm=`, `artifacts=` (+ `artifacts_dest=`), `log_stream=` / `on_log=`, `on_progress=`,
`cancel_if=` and `unreachable_grace_s=` (60). `setup`, `llm` and `artifacts` need `fallback=False`: a local run could
not honour them. While the job is queued, `on_progress` gets `("waiting", why)`; when a runner re-runs it, `on_log` gets
a `[cpu_job] the job restarted (attempt N)` line and then the new attempt's output. `llm=` jobs return `result.llm`.
CLI: `python3 cpu_job.py WORKTREE CMD [--setup CMD] [--llm] [--artifacts DEST] [--follow]
[--no-fallback]`; SIGTERM cancels the job.

## Tests
`tests/test_ci.py` covers the CI VM side with fake GitHub responses and a fake qemu (labels, fork refusal, ETags, token
body, JIT payload, secrets, capacity, cleanup, nft rules and their readback, 403), the image trust (an image or folder
swapped on the share before boot, during a build and after the copy; qemu handed the checked fd), refusals that keep
attempts, the immediate rebuild, the disk reservation and a full RAM disk. `tests/live_kvm.py` (root, a machine with
`/dev/kvm`) boots one real VM, swaps the image for junk before qemu starts and checks the guest still boots the verified one.
`python3 -W ignore -m unittest discover -s tests -v` (needs git and python3 on Linux; no Docker). Covers bundle, dirty and
untracked file shipping with the real index unchanged, archive mode and cwd, env allowlist and token non-leak, dep cache
miss/hit, timeouts, lease expiry requeue, lease-lost handling, local fallback, isolation fail-closed, enrollment (single
use, 0600 storage, rotation, remote config), self-reload, caps, and the remote lane features (`tests/test_remote.py`):
setup env, failure, timeout clamp and cancel; the LLM relay on both paths (in-agent bridge, and the `relay` subcommand
with its ready handshake, with `env` standing in for `unshare`), key and token non-leak, only the two routes forwarded;
artifacts round trip, cap and corrupt download; log streaming, cap and 416 resync; heartbeat progress; job dir modes; the
client's queue wait (claim clock and the queue's reason, the model hold, a job handed back and re-run with a fresh log,
an older queue's job view); and the queue-side contract of the new routes, the model hold and per-attempt state. The
namespace itself is proven by the container's startup selftests. `tests/test_limits.py` covers the limits: the lane
gate and its reservations, the hold texts, the claim's `accept` / `hold` / `lane_max` / `disk`, a job handed back to a
queue that ignores `accept`, the lane-only runner (`CPU_RUNNER_ACCEPT=lane`: the setting and its refusal of a bad
value, the standing `plain` hold, the lane reservation, a plain job handed back, and beside a main runner end to end),
the free-space guard, the cache caps and cleanup, node_modules eviction, and end to end
against the reference queue (and, where `~/bin` has it, the maintainer's real queue).
CI runs these and publishes the image on every push to `main` and on `v*` tags.

## License
MIT, see `LICENSE`.
