# GARM pilot: measurement plan and cutover

Scope of the pilot: `frindle/llm-offload` only, scale set `garm-unraid`. The old runner keeps its labels and its jobs the whole time.

## 1. Measure (N = 30 runs on each side, or two weeks, whichever is later)

Run the same workflow on both runners: a throwaway `workflow_dispatch` workflow `pilot-ab.yml` with two jobs that run the
repo's normal CI steps, one with the old `runs-on` expression, one with `runs-on: garm-unraid`. Dispatch it N times (a cron
every 2 h plus manual runs for bursts of 2 and 3 at once). Numbers only; collect with `gh run view <id> --json jobs`.

| Metric | How | Pass bar |
|---|---|---|
| Pickup latency | job `started_at` minus `created_at` (queued time), p50 / p95 | GARM p50 not worse than old p50; p95 under 60 s with the warm runner, under 120 s when a cold VM is needed |
| Wall time | job `completed_at` minus `started_at`, p50 / p95, same steps | within 5 percent of old (same image, same VM size) |
| Failures | jobs concluded `failure`/`cancelled` for a runner reason (runner lost, setup failed), not a test failure | 0 in 30 runs; each one explained |
| Stuck jobs | jobs queued more than 5 min after `created_at` while the scale set had a free slot, or in progress past 2x p95 | 0 |
| Leaks | after each batch: `garm-pilot status` runners by status; `ls /run/ci` inside the sidecar; offline runners on the repo (`gh api repos/frindle/llm-offload/actions/runners --jq '.total_count'`) | no `garm-*` folder or runner older than 4 h with no job; offline runners 0 |
| Isolation | old runner `ci_max_vms`, its `/run/ci` use and its job pickup unchanged during the pilot | unchanged |
| Resources | sidecar memory and `/run/ci` use at 3 concurrent jobs (`docker stats --no-stream`, `df /run/ci` in the sidecar) | below the limits set in deploy-pilot.sh |

Note for pickup latency: with `min-idle-runners 1` the first job meets a warm VM (boot already paid); a second concurrent job
pays a cold boot. Report both. `max_vms` is 1 (`MAX_VMS`), so a second concurrent job is refused until it is
raised: raise it to 3 (and the sidecar tmpfs/memory, see README) before the burst-of-3 runs.

Stop the pilot (`deploy-pilot.sh rollback`) on any of: a job that ran on the wrong repo, a VM or runner leaked for more than
4 h, the old runner's behaviour changing, a GitHub API rate-limit warning in the GARM log.

## 2. Per-repo cutover (after the pilot passes)

1. Raise `MAX_VMS` (provider `max_vms` and the scale set's max-runners come from it) and the sidecar tmpfs/memory to the target concurrency; restart the sidecar (`deploy-pilot.sh deploy`).
2. `garm-cli repo add` the next repo with the same credentials; `garm-cli scaleset add` with its own scale-set name (one per repo, e.g. `garm-unraid-<repo>`), and add the repo to `allowed_repos` in the provider config.
3. In that repo's workflows change only the self-hosted branch of `runs-on`; keep the CI_HOSTED switch and the fork-PR fallback:

   ```yaml
   # before
   runs-on: ${{ (vars.CI_HOSTED == 'true' || github.event.pull_request.head.repo.fork) && fromJSON('["ubuntu-latest"]') || fromJSON('["self-hosted","unraid"]') }}
   # after: a scale set is addressed by its name, a single string, not an array of labels
   runs-on: ${{ (vars.CI_HOSTED == 'true' || github.event.pull_request.head.repo.fork) && 'ubuntu-latest' || 'garm-unraid' }}
   ```

   Fork PRs and `CI_HOSTED=true` still go to GitHub-hosted `ubuntu-latest`; no fork code ever reaches a scale set (and the guest still refuses a repo that is not its own).
4. Set `timeout-minutes` on every job moved to `garm-unraid`, below the provider's `max_lifetime_min` (default 360, `garm-provider-qemu.toml`). A VM still up at that age is SIGKILLed, running job included, with no warning; a job timeout below it ends the job cleanly first. Raise `max_lifetime_min` only together with the jobs' timeouts.
5. Merge it. Watch the first 10 runs with the table above. Rollback for the repo is the one-line revert of `runs-on`.
6. When every repo has run clean for a week: remove the repo from the old runner's `ci_repos` last, never before.
