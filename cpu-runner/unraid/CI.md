# CI jobs in a throwaway VM: Unraid template additions

The template (`dispatch-cpu-runner.xml`) stays CI-free, so a host without KVM or an App key file starts the runner
exactly as before. To turn CI on (README "CI jobs in a throwaway VM"), edit the installed container in the Docker tab
(Advanced view) once:

1. Extra Parameters: in the existing line, change `--memory=40g --memory-swap=40g` to `--memory=64g --memory-swap=64g`
   and add `--device=/dev/kvm --tmpfs=/run/ci:size=24g,mode=0700`. The RAM disk holds the VMs' overlay disks, seeds
   and the image build; it must be at least `ci_vm_disk_gb` (20) per VM plus a little, and it is root-only (qemu runs
   as its own user and is handed open files, never paths). Keep `mode=0700`: if `/run/ci` is not root-owned with no group
   or other bits, the agent turns CI off for that run and logs `ci_disabled_tmp_not_private` (the rest of the runner is
   not affected).
2. Add a Variable `CPU_RUNNER_CI_APP_ID`: the GitHub App's numeric id (not a secret).
3. Add a Variable `CPU_RUNNER_CI_INSTALLATION_ID`: the App's installation id on your account (not a secret).
4. Add a Path, container `/run/ci-app/app.pem`, host: the App's private key file, access Read Only. The host file must
   be `root:root 0600` in a folder only root can enter; only the root agent reads it, the job and VM users cannot.
   Docker creates a missing host path as a directory: make sure the file exists before you start the container
   (`agent.py ci-check` reports a directory or a readable key as FAIL).
5. Add a Path, container `/ci-images`, host: a folder on an ARRAY share with no cache (base images are 3+ GB each, the
   newest two are kept), access Read/Write. Nothing on it is trusted (README "Base images"). Best: make that folder
   root's and not group- or other-writable on the host: `chown root:root <folder> && chmod 0755 <folder>`. If it is
   writable by others the agent logs one warning at startup and still runs.
6. Optional, a Variable `CPU_RUNNER_CI_BLOCK_EXTRA`: comma-separated CIDRs or host names the VMs may not reach on top of
   the private ranges, e.g. your own dynamic-DNS name, so a VM cannot reach your port-forwarded services through the
   router's hairpin NAT (the agent cannot learn your WAN address without asking a third party).

Apply, then `docker exec dispatch-cpu-runner python3 /opt/runner/agent.py ci-check` (all PASS), then list the repos on
the queue: `cpu_lane.py config ci_repos=owner/name`. To turn CI off again, undo the six edits (or just clear
`ci_repos` on the queue: the device, RAM disk and mounts are then unused).
