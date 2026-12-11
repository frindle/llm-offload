# GARM pilot for the Unraid CI

GARM v0.2.2 (cloudbase/garm) schedules the runners; our existing QEMU layer (agent/ci.py: verified base image, qcow2
overlay on tmpfs, seed ISO, LAN-block nft rules) boots them through an external provider, `provider/garm-provider-qemu`.
Nothing here is deployed by itself: `deploy-pilot.sh` is submitted as a root job.

## Shape: a sidecar container, not a second process in dispatch-cpu-runner

`deploy-pilot.sh` starts `garm-pilot`, from the SAME image as the old runner (so ci.py, qemu, nft, genisoimage and python 3.11
are already there), with the entrypoint replaced by the GARM binary. Why not a second process in the old container:

- The old container would have to be recreated to add a mount, a port and a process: that stops running CI jobs and means
  touching its config. The sidecar changes nothing about it (it is only `docker inspect`ed).
- Its own `/run/ci` tmpfs, memory and CPU limits: GARM's warm VM cannot starve the old runner's VMs or the reverse.
  `ci_max_vms` of the old runner stays exactly as set.
- The old agent SIGKILLs every VM-user qemu and sweeps `/run/ci` at its own start; in a separate PID/mount namespace its
  restarts can never kill GARM's VMs (and GARM's folders are named `garm-*`, which its sweep does not match anyway).
- Rollback is `docker rm` of one container.
- Least privilege: no `SYS_ADMIN` (the old runner needs it for job netns, VMs do not). Caps: NET_ADMIN (nft), SETUID, SETGID,
  SETPCAP, CHOWN, DAC_OVERRIDE, FOWNER, KILL; `/dev/kvm`; images share and the old runner's `<state>/ci` (manifest only) read-only.
  The App private key is NOT mounted into the sidecar: deploy streams it once into a 0600 temp file in the sidecar, `garm-cli`
  reads it, the file is removed, and GARM stores it encrypted in its SQLite DB (key = the 32-character passphrase in `config.toml`).
- Network: outbound HTTPS only. GARM's API binds `127.0.0.1:9997` INSIDE the sidecar and is not published at all (no `-p`, unreachable from other containers); every `garm-cli` call is `docker exec garm-pilot garm-cli ...`; GARM and the provider talk
  over loopback inside the container; the guest VM never talks to GARM (it is blocked from private ranges). No inbound webhook:
  scale sets long-poll GitHub's message queue.

Appdata (default `/mnt/user/appdata/garm-pilot`): `bin/` (garm, garm-cli), `providers.d/`, `etc/` (config.toml and the provider
toml, mounted read-only), `data/` (SQLite DB, provider log), `secrets.env` (0600, generated once), `backup/<timestamp>/`.

## How a job reaches a VM

1. GARM sees a queued job for scale set `garm-unraid` on GitHub's message queue, creates a JIT runner and calls the provider.
2. `CreateInstance` (stdin = bootstrap JSON) checks `allowed_repos`, `max_vms`, the base image, the nft rules and the room on
   `/run/ci` (free space minus the unwritten reserve of every live GARM VM minus `reserved_for_old_gb`); on any shortfall it exits 1 with
   `refused: ...` before anything is created. Otherwise it makes `/run/ci/garm-<name>/` with `meta.json`
   (`controller_id`, `pool_id`, repo), fetches the three JIT files from GARM's metadata endpoint on loopback, repacks them into the
   `--jitconfig` string, writes the seed ISO and starts a detached supervisor that owns qemu, then posts the `installing`/`idle` callbacks.
3. The unchanged guest script runs the one job and powers off; the supervisor deletes the folder. GARM then deletes the runner.
4. `List/Get/Delete/RemoveAll` look only at `garm-*` folders whose `meta.json` carries this controller id (List also the pool id).
   The old runner's `job-*`/`build-*` folders and VMs are invisible to the provider.

Contract points that matter: exit 30 = not found, 31 = duplicate; GARM waits for stdout to close, so the supervisor has its own
session and log file; GARM starts the provider with an almost empty environment (the provider sets PATH); bootstrap keys are
hyphenated (`metadata-url`, `callback-url`, `instance-token`) but `repo_url`, `pool_id` are underscored; the instance status
must be one of running/stopped/error/unknown.

## Commands (what deploy-pilot.sh runs; paths from `config.toml.example`)

```bash
G="docker exec -e HOME=/cli-home garm-pilot garm-cli"   # the API is only reachable inside the sidecar; the profile is in <appdata>/cli-home

# init (once; creates the admin user and sets the loopback callback/metadata URLs)
$G init --name garm-pilot --url http://127.0.0.1:9997 --username admin --email admin@localhost --full-name "GARM pilot" \
  --password-file /cli-home/admin-password-file \
  --callback-url http://127.0.0.1:9997/api/v1/callbacks --metadata-url http://127.0.0.1:9997/api/v1/metadata

# credentials: the existing GitHub App, by key PATH (app id and installation id are the old runner's)
$G github credentials add --name dcr-app --description "dispatch-cpu-runner GitHub App" --endpoint github.com \
  --auth-type app --app-id "$APP_ID" --app-installation-id "$INSTALLATION_ID" --private-key-path /dev/stdin < app.pem   # deploy-pilot.sh pipes the key in; it is never written to a file

# the one pilot repository
$G repo add --owner frindle --name llm-offload --credentials dcr-app --random-webhook-secret

# the scale set: warm pool of 1, at most MAX_VMS (default 1, the provider's max_vms)
$G scaleset add --repo "$REPO_ID" --provider-name qemu_unraid --name garm-unraid --image dcr-ci-base --flavor default \
  --os-type linux --os-arch amd64 --min-idle-runners 1 --max-runners 1 --runner-prefix garm-unraid \
  --runner-bootstrap-timeout 10 --enabled

# list
$G provider list; $G github credentials list; $G repo list; $G scaleset list --repo "$REPO_ID"; $G runner list --all
```

`deploy-pilot.sh [deploy|status|rollback]`: deploy downloads `garm-linux-amd64.tgz` and `garm-cli-linux-amd64.tgz` for v0.2.2, checks each
against the published `.sha256` asset AND the pinned value, installs, renders the config, (re)starts the sidecar only if image or
config changed, then does the CLI setup, skipping whatever exists. Rollback first deletes the scale set (so no jobs queue on a label with no listener; "not found" is fine), then removes the sidecar, restores backed-up files and sets
the DB aside; the old runner is never touched. The script needs the repo's `garm/` folder on the host (`GARM_SRC=`).

## Limits and open points

- `MAX_VMS` (default 1) is written into the provider's `max_vms` and is the scale set's `max-runners` (deploy refuses MAX_RUNNERS above it, otherwise GARM keeps minting runners the provider refuses): with the default 24 GB tmpfs the pilot runs ONE VM at
  a time (min-idle 1 keeps it warm, so one VM is always held, 16 GB RAM plus its overlay). To run 3 at once set `MAX_VMS=3` and raise `SIDECAR_TMPFS` (about 21 GB per VM)
  and `SIDECAR_MEM` (about 37 GB per VM), together. Until then a second job waits and the provider refuses with a clear error. Deploy refuses when `SIDECAR_MEM` is below `SIDECAR_TMPFS` + `MAX_VMS` x the provider's `vm_mem_gb`. `allowed_repos` must be non-empty: an empty list refuses every repository and the provider will not start. Rollback disables the scale set (min-idle 0), waits (`ROLLBACK_DRAIN_TIMEOUT`, default 300 s) for its runners to go, then deletes it.
- Each warm idle VM lives until used or `max_lifetime_min` (360, set in the provider toml) and is then replaced by GARM.
- The provider imports `/opt/runner/ci.py` from the image: the image must carry a ci.py compatible with `llm-offload-cpu-runner` at the time of pilot.
- The GitHub App needs Administration read/write (for JIT runners) and Metadata read on the repository; if it only has what the old runner needs this is unchanged, otherwise `credentials add` fails with a clear message.
- Tests: `python3 -m unittest discover -s garm/provider/tests` (fake VM backend; no qemu). The qemu supervisor itself is exercised only on the host.
