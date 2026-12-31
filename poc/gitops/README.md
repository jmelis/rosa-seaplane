# Watch GitOps Promoter advance a change

Run [GitOps Promoter v0.51.0](https://github.com/argoproj-labs/gitops-promoter/tree/v0.51.0) on a disposable kind cluster with the project's GitHub test server. The controller opens PRs, evaluates signals and changes labels. A separate [Tide simulation](tide.py) performs the merges on that local server. **This runner never writes to GitHub or AWS and never installs a ROSA workload.**

## Inspect a sector

Use the [source configuration](../../config/README.md) on `gitops-poc-main`. This branch has no tracked `deploy/`. The directories determine membership. [promotion.yaml](../../config/promotion.yaml) supplies the order, e2e selection, simulated soak minutes and optional approval. The normal route has no manual gate. The production data in this fork is synthetic.

```bash
uv run scripts/render.py --list-targets
out=$(mktemp -d)
uv run scripts/render.py --target production/s2 --out "$out/deploy"
cat "$out/deploy/region-definitions.json"
```

The lab builds a fresh tree for each sector. For example, `environment/production/s2` and its proposal branch `environment/production/s2-next` contain `deploy/us-east-1/` and `deploy/us-west-2/`. Region inputs retain their environment and cluster IDs. Each target has its own `deploy/region-definitions.json` and a `hydrator.metadata` file with the sector and source SHA. Terraform, Argo CD charts and runtime scripts come from that same source commit. The builder excludes the source configuration, local diagnostics and other sectors.

The simulator runs against a disposable local copy. Any branches published on the fork are examples for inspection. Leave them disconnected from real infrastructure. Real multi-region central account IAM and Terraform ownership, external inventory consumers, and a production handoff controller remain outside the experiment.

## Try the dashboard

Start in a full checkout of the `gitops-poc-main` branch. Use Bash, uv with Python 3.13+, Git, Go 1.27 or toolchain auto-download, Terraform 1.5+, Helm, OpenSSL, curl, kubectl, kind and running Podman or Docker. The full API path also needs the ORAS CLI (tested with 1.4.0) and access to the pinned Tekton release and lab images. The dashboard also needs Node.js, npm and an amd64 or arm64 kind node. The first run downloads pinned Promoter source, Go modules, the kind node image and, for the dashboard, UI dependencies and the extension API image. Allow time for compilation. The runner needs loopback ports 3333, 19000 and 19001. The dashboard adds 8080. Run one experiment at a time.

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

Omit `--approval` to exercise fully automatic promotion. Both `--api` and `--from-api` accept this option. With `--step`, type `approve` and the displayed proposal SHA when prompted. Without `--step` the same gate receives a simulated decision. With `--from-api`, the nudge has its own check named `pin-verified`. The local merger refuses a labeled PR until this check succeeds on its current head. The sector PRs use Promoter's order and policy checks.

Run the coupled case with the same trusted sibling checkout.

```bash
./poc/gitops/run.sh --from-api ../rosa-seaplane-api --coupled --approval
```

This creates a temporary two-parent API merge that bumps the chart patch version and adds a pod annotation. It never writes to the sibling checkout. The presubmit verifies the annotation on the resulting Deployment. Both API cases use the same job.

1. [Replay the push](konflux.py) from a trusted local API branch. The driver validates the [API push template](https://github.com/jmelis/rosa-seaplane-api/blob/44d7a40689777e33e10d1b0e69f6572ed9649137/.tekton/rosa-seaplane-api-push.yaml), maps `main` to `gitops-poc-main` and reuses four checked result expressions. It never installs tasks from that repository.
2. [Cross-compile](nudge.py) two Go binaries on the host. A [two-task Tekton PipelineRun](konflux.yaml) checks the source commit object and publishes the OCI index from the Linux amd64 and arm64 manifests. ORAS copies the index by digest between build and deployment repositories in a disposable registry. A throwaway key signs the completed PipelineRun JSON to model a trusted event. The deployment tag must resolve to the published digest.
3. The [CI job](../../ci/konflux_nudge.py) authenticates the report, checks the push, source ancestry, registry manifests, configs and layers, updates the actual API wrapper and runs the same packager as `make helm-deps`. Standard output describes the proposed commit and PR. The lab publisher creates the branch and PR on the local SCM. A second invocation with `--verify HEAD_SHA` reproduces the tree from the trusted base. The lab renders all RC overlays before posting `pin-verified`.
4. The test rejects an absent mirror tag, tampered report, extra PR file and labels without a check. A duplicate after merge must return `unchanged`. Inspect the `BUILD`, `NUDGE`, `EDIT`, `BLOCK` and `MERGE` lines. The temporary Git, registry and signing data disappear at shutdown.

Only use trusted input repositories. The lab compiles source and renders Helm templates. This exercise omits hosted Pipelines as Code, the tenant Buildah tasks and base images, vulnerability scans, Tekton Chains, release policy, real credentials and Prow registration. The local signature authenticates a test report. Production needs a trusted adapter for actual build provenance and release events. No production trust root or publishing credentials are configured here.

## Choose a run

| Command after `./poc/gitops/run.sh` | What runs                                                                                                                                                                                                                                 |
| ----------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--from-api ../rosa-seaplane-api`   | Read the trusted sibling repo's local `gitops-poc-main` merge commit, build the API and open a CI nudge. Add `--coupled` to exercise a chart update.                                                                                      |
| `--api`                             | Recreate the recorded pin commit locally. Only `--from-api` builds the image and runs the nudge PR and `pin-verified` check.                                                                                                              |
| `--replay`                          | Replay the old image, chart marker annotation and stage replica changes on the new YAML tree. With no arguments, create equivalent temporary changes.                                                                                     |
| `--overlap`                         | Exercise approval, replacement, interrupted soak, hold, force and roll-forward recovery.                                                                                                                                                  |
| `--suite`                           | Test the image with a real chart edit, isolated chart and Terraform edits, an output through a Secret, a Terraform pin, tooling, values, failure isolation and region membership.                                                         |
| `--scale`                           | Process 24 inputs representing hourly changes. Integration takes every input. An explicit release window sends each third revision through all remaining sectors. Expect 64 local promotion PRs and 728 member observations.              |
| `--busy`                            | Inject hourly source changes for a simulated day while other sectors are being measured. The next available receiver takes the latest qualified predecessor. Assert ordering, batching, progress and eventual convergence at revision 24. |

Add `--dashboard` to any run. Add `--step` in an interactive terminal for inspection pauses where provided. The scale tests have no approval prompts. For quick offline checks, run `uv run --no-project --python ">=3.13" --with PyYAML --with Jinja2 --with ruamel.yaml python -B -m unittest discover -s poc/gitops`. A scenario failure exits nonzero. Read the `MERGE` lines in order. PR numbers follow opening order, which can differ from merge order.

## What makes a PR eligible

The runner fills the [strategy](strategy.yaml) from the ordered route and sets `autoMerge: false` for every sector. Promoter's `DependentsSuccessfulCommitStatus` checks sector order. Each sector proposal requires `ordered` and `policy` on its head. Only a complete green set earns `lgtm` and `approved` labels. The merge worker checks the source and destination, author, recorded base, current head, Promoter status and test SCM checks before requesting a merge by SHA. The test server also requires both checks. A configured approval belongs to a source, sector, exact head and tree. The approval budget is one per source revision in this simulation. A hold blocks its target until release.

For an emergency, the worker still checks the head and forward ancestry. It temporarily removes required statuses for that one branch **inside the disposable test server** and restores them in a `finally` block. This demonstrates the effect of force. A production authorization mechanism, Prow jobs, real Tide queues and branch protection administration are outside this experiment.

| Sector           | What must pass before moving onward                                                                                                              |
| ---------------- | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| integration/main | All expected members at the sector commit, Argo CD health, simulated Prometheus health, soak and e2e. Missing, stale and failed e2e block stage. |
| stage/main       | Same checks. A Degraded Application and then a simulated alert each block production.                                                            |
| production/s1    | Deployment, Argo CD health, simulated Prometheus health and soak. The failure experiment keeps one MC behind while siblings advance.             |
| production/s2    | Final convergence of both regions including us-east-1. The suite also fails one region independently.                                            |

Both scale modes use four production sectors of ten regions each, one RC and one MC per production region. The final sector contains us-east-1. Each real PR and set of checks is recorded on the local SCM. `--busy` uses virtual minutes, 20 minutes for deployment and 30 minutes for integration checks or 120 minutes for downstream checks. It serializes controller operations at each simulated event. These experiments do not measure hosted GitHub throttling or production throughput.

## What the simulation actually builds

- The full API path changes `values.yaml` and `Chart.sources.yaml`. A chart version change also updates the dependency, lock, vendored archive and checksum. Go toolchain differences can change the digest.
- [The builder](layout.py) reads the selected source commit and runs [the repository renderer](../../scripts/render.py) for each sector. Only the older fixture runs use the recorded `api-pin.json` overlay. Both `--from-api` cases exclude it and take the pin directly from the promoted wrapper. A proposal compares all runtime blobs and generated files, excluding the source metadata. An unchanged payload gets a Git note and no PR.
- [The pipeline](pipeline.py) runs Terraform validate and plan against explicitly allowed, resource-free fixture programs. In the definition suite, it writes planned annotations to synthetic Secrets in kind, reads them back and reads the merged target’s regional inputs and renders its vendored Helm charts using the generated RC and MC overlays. The fixture consumes selected Terraform fields and synthetic bootstrap values. It compares planned outputs and workload manifests with the previous version. The definition suite injects apply failure after the plan. API and replay modes inject a plan failure. No plan is applied and Helm output is discarded.
- Synthetic Application records provide health and revision to the real `ArgoCDCommitStatus` controller. The harness independently verifies member inventory. Control, scale and value-only experiments skip per-member Terraform and Helm work. [The monitor](signals.py) evaluates synthetic per-member samples with an accelerated clock. Live Argo CD reconciliation and Prometheus queries are excluded.
- The example PRs on the public forks were made by a one-off driver during an earlier experiment. Current runs are entirely local. Only `--from-api` prints `TIMING`. It measures local API input to simulated readiness. The real source-merge-to-ready objective still requires measurements from a live pipeline.
