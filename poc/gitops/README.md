# Watch GitOps Promoter advance a change

Run [GitOps Promoter v0.51.0](https://github.com/argoproj-labs/gitops-promoter/tree/v0.51.0) on a disposable kind cluster with the project's GitHub test server. The controller opens PRs, evaluates signals and changes labels. A separate [Tide simulation](tide.py) performs the merges on that local server. **This runner never writes to GitHub or AWS and never installs a ROSA workload.**

## Try the dashboard

Start in a full checkout of the `gitops-poc-main` branch. Use Bash, Python 3.10+, Git, Go 1.27 or toolchain auto-download, Terraform 1.5+, Helm, OpenSSL, curl, kubectl, kind and running Podman or Docker. The dashboard also needs Node.js, npm and an amd64 or arm64 kind node. The first run downloads pinned Promoter source, Go modules, the kind node image and, for the dashboard, UI dependencies and the extension API image. Allow time for compilation. The runner needs loopback ports 3333, 19000 and 19001. The dashboard adds 8080. Run one experiment at a time.

```bash
# Omit this export for Docker.
export KIND_EXPERIMENTAL_PROVIDER=podman
./poc/gitops/run.sh --overlap --dashboard --step
```

Open [the native dashboard](http://127.0.0.1:8080) when the terminal announces it. Choose `default / sectors`. Each Promoter environment is one sector. Watch integration and stage, particularly their active revisions, proposed heads, `ordered`, `policy` and `soak` checks. Follow the prompts in the terminal. The test SCM implements a GitHub API and has no GitHub web UI.

1. Approve A by typing `approve` followed by the displayed short proposal SHA. Enter by itself only advances inspection pauses.
2. While integration soaks, B replaces the head of the same stage PR. Promoter must wait for new evidence. A simulated telemetry gap then restarts B's 30-minute clock.
3. After the new soak passes, stage still waits. Approve B. The last production sector stays held through two updates, then receives the cumulative change.
4. Watch the emergency path ship a queued change with an urgent fix during an upstream soak. A later bad setting is reverted in a newer source commit.

With `--dashboard --step` the process waits after the final check. Press Enter to stop the server and delete its cluster. The runner prints inspection commands using the private kubeconfig. Without `--step` the harness supplies simulated approvals and advances the clock automatically. There is no permanent listener or public dashboard.

## Follow an API merge

For the complete API path with one explicit approval before stage, use the example merge on the API fork. Its Containerfile adds the OCI image title consumed by the scratch build. The local branch reference is enough, even if the sibling working tree stays on `main`.

```bash
./poc/gitops/run.sh --from-api ../rosa-seaplane-api --approval --dashboard --step
```

Omit `--approval` to exercise fully automatic promotion. Both `--api` and `--from-api` accept this option. With `--step`, type `approve` and the displayed proposal SHA when prompted. Without `--step` the same gate receives a simulated decision. The nudge has its own check named `pin-verified`. The local worker supplies nudge labels after the digest-only diff check. The sector PRs use Promoter's order and policy checks.

## Choose a run

| Command after `./poc/gitops/run.sh` | What runs                                                                                                                                                                                                                                 |
| ----------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--from-api ../rosa-seaplane-api`   | Read the trusted sibling repo's local `gitops-poc-main` merge commit, build the API and submit a simulated Konflux nudge.                                                                                                                 |
| `--api`                             | Replay the recorded digest nudge, skipping compilation of the API.                                                                                                                                                                        |
| `--replay`                          | Replay the original fixture history, including a stage-only update. With no arguments, create equivalent temporary changes.                                                                                                               |
| `--overlap`                         | Exercise approval, replacement, interrupted soak, hold, force and roll-forward recovery.                                                                                                                                                  |
| `--suite`                           | Test the image with a real chart edit, isolated chart and Terraform edits, an output through a Secret, a Terraform pin, tooling, values, failure isolation and region membership.                                                         |
| `--scale`                           | Process 24 inputs representing hourly changes. Integration takes every input. An explicit release window sends each third revision through all remaining sectors. Expect 64 local promotion PRs and 728 member observations.              |
| `--busy`                            | Inject hourly source changes for a simulated day while other sectors are being measured. The next available receiver takes the latest qualified predecessor. Assert ordering, batching, progress and eventual convergence at revision 24. |

Add `--dashboard` to any run. Add `--step` in an interactive terminal for inspection pauses where provided. The scale tests have no approval prompts. For quick offline checks, run `python3 -B -m unittest discover -s poc/gitops`. A scenario failure exits nonzero. Read the `MERGE` lines in order. PR numbers follow opening order, which can differ from merge order.

## What makes a PR eligible

The [strategy](strategy.yaml) sets `autoMerge: false` everywhere. Promoter's `DependentsSuccessfulCommitStatus` checks sector order. Each sector proposal requires `ordered` and `policy` on its head. Only a complete green set earns `lgtm` and `approved` labels. The merge worker checks the source and destination, author, recorded base, current head, Promoter status and test SCM checks before requesting a merge by SHA. The test server also requires both checks. A configured approval belongs to a source, sector, exact head and tree. The approval budget is one per source revision in this simulation. A hold blocks its target until release.

For an emergency, the worker still checks the head and forward ancestry. It temporarily removes required statuses for that one branch **inside the disposable test server** and restores them in a `finally` block. This demonstrates the effect of force. A production authorization mechanism, Prow jobs, real Tide queues and branch protection administration are outside this experiment.

| Sector         | What must pass before moving onward                                                                                                              |
| -------------- | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| integration/s1 | All expected members at the sector commit, Argo CD health, simulated Prometheus health, soak and e2e. Missing, stale and failed e2e block stage. |
| stage/s1       | Same checks. A Degraded Application and then a simulated alert each block production.                                                            |
| production/s1  | Deployment, Argo CD health, simulated Prometheus health and soak. The failure experiment keeps one MC behind while siblings advance.             |
| production/s2  | Final convergence of both regions including us-east-1. The suite also fails one region independently.                                            |

Both scale modes use four production sectors of ten regions each, one RC and one MC per production region. The final sector contains us-east-1. Each real PR and set of checks is recorded on the local SCM. `--busy` uses virtual minutes, 20 minutes for deployment and 30 minutes for integration checks or 120 minutes for downstream checks. It serializes controller operations at each simulated event. These experiments do not measure hosted GitHub throttling or production throughput.

## What the simulation actually builds

- [The API builder](nudge.py) compiles Linux amd64 and arm64 binaries and creates a scratch OCI index with the source revision and title. The nudge changes only `poc/gitops/api-pin.json`. Repeating the same merge restores the prior pin in the temporary repo while retaining later Seaplane changes. Go toolchain differences can change the digest. The production registry, base images, signing and scanning are excluded.
- [The renderer](simulate.py) merges flat global, environment, sector and region settings, most specific last. It includes fingerprints for the two chart trees, Terraform and config templates. This detects definition changes even with identical values. It conservatively treats a changed shared definition as relevant to all four sectors. An unchanged proposal gets a Git note instead of a new PR. Sector branches contain only `sector.json` and `hydrator.metadata`.
- [The pipeline](pipeline.py) runs Terraform validate and plan against explicitly allowed, resource-free fixture programs. In the definition suite, it writes planned annotations to synthetic Secrets in kind, reads them back and renders vendored Helm charts from the recorded Git revision. It compares planned outputs and workload manifests with the previous version. The definition suite injects apply failure after the plan. API and replay modes inject a plan failure. No plan is applied and Helm output is discarded.
- Synthetic Application records provide health and revision to the real `ArgoCDCommitStatus` controller. The harness independently verifies member inventory. Control, scale and value-only experiments skip per-member Terraform and Helm work. [The monitor](signals.py) evaluates synthetic per-member samples with an accelerated clock. Live Argo CD reconciliation and Prometheus queries are excluded.
- The example PRs on the public forks were made by a one-off driver during an earlier experiment. Current runs are entirely local. Only `--from-api` prints `TIMING`. It measures local API input to simulated readiness. The real source-merge-to-ready objective still requires measurements from a live pipeline.
