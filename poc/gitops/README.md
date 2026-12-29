# Sector promotion experiment

Run GitOps Promoter against a disposable Kubernetes cluster and the project's [test GitHub server](https://github.com/argoproj-labs/gitops-promoter/tree/v0.51.0/test/scmserver). The controller opens and merges real Git PRs in a temporary local repository. No GitHub token, AWS credentials or access to a deployed cluster is needed.

## Run locally

Use Bash, Git, Python 3.10+, Go 1.27 or automatic toolchain download, Terraform 1.5+, Helm 3 or 4, OpenSSL, curl, kubectl, kind and a running Docker or Podman engine. The run needs network access for the pinned upstream code, Go modules and kind node image. Keep loopback ports 3333, 19000 and 19001 free.

```bash
# From a full checkout of gitops-poc-main
./poc/gitops/run.sh --replay --step

# With Podman
KIND_EXPERIMENTAL_PROVIDER=podman ./poc/gitops/run.sh --replay --step
```

Use `--step` in a terminal to pause at each blocked promotion. The runner prints the active SHA and checks for every sector. It also prints commands for inspecting the temporary cluster in another terminal. Press Enter to advance the simulation. The runner verifies the block again before changing a signal. Omit `--step` to run unattended.

By default the script copies the current Git commit into a temporary repository and generates two changes from [fixture.json](fixture.json). To replay the source history on `gitops-poc-main`, use a full checkout containing the baseline and both fixture changes and run `./poc/gitops/run.sh --replay`. Replay uses the last three first-parent commits that changed the fixture. It checks that the two changes match this experiment. Both modes are local. Neither pushes branches nor contacts GitHub to create PRs.

The runner builds Promoter v0.51.0 with its webhook listener restricted to loopback. It creates a unique kind cluster, private kubeconfig and disposable GitHub App key. It removes the cluster and temporary directory on exit. The controller polls every two seconds and uses its own automatic merge feature. No Argo CD installation is needed.

## Start with an API merge

For a complete local run, use a trusted sibling checkout of `rosa-seaplane-api` with its local `gitops-poc-main` branch at the example merge. The checked-out branch and uncommitted changes are ignored. The API change adds an OCI image title to `seaplane-api/Containerfile`.

```bash
KIND_EXPERIMENTAL_PROVIDER=podman ./poc/gitops/run.sh --from-api ../rosa-seaplane-api --step
```

The developer's API PR is the only input. The following steps run automatically. Omit `--step` to skip the pauses at simulated failures.

1. [The build](nudge.py) checks out the API merge by SHA, compiles the real Go API for Linux amd64 and arm64 and creates a local OCI image index. Its two scratch images include the title from the Containerfile and the merged revision. Nothing is pushed to a registry.
2. A simulated Konflux nudge opens a PR against the temporary Seaplane repository. Automation checks that the only change is `poc/gitops/api-pin.json`, verifies the source SHA and digest and merges the exact PR head.
3. Promoter sees four sector proposals at the Seaplane nudge merge. RC Helm renders use the API merge SHA and index digest. The MC chart keeps the original kube-applier image. Each cluster still reports the active sector merge it observed.
4. Promoter waits for each sector to converge and the configured signals to pass. This mode stops after the four promotions.

Use `./poc/gitops/run.sh --api --step` to replay the latest recorded nudge on this branch without rebuilding or accessing the API checkout. The development build uses the local Go toolchain. Different toolchains can produce different digests. Rebuilding the same API input in the test server starts from the parent of the recorded nudge so a replay can show the PR again.

## Original fixture scenarios

A single source change updates an illustrative image version and chart together. Each [strategy](strategy.yaml) entry represents a sector. Each region has one RC and the number of MCs in the fixture.

| Merge order | Sector         | What the test checks before allowing the next merge                                                                                     |
| ----------- | -------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| 1           | integration/s1 | Missing e2e and then a green result on the prior merge SHA both keep stage blocked.                                                     |
| 2           | stage/s1       | Failing health keeps production blocked.                                                                                                |
| 3           | production/s1  | Simulated Terraform failure on one MC keeps its Argo CD revision behind. The other clusters finish. The next sector waits for recovery. |
| 4           | production/s2  | Both regions, including us-east-1, converge.                                                                                            |
| 5           | stage/s1       | A second source change increases only the stage replica count. The other three active branches stay put.                                |

Read the `MERGE` lines in order. PR numbers reflect when PRs opened. A successful run ends with `PASS`. The checks compare proposed and merged trees, source SHAs, reconciled statuses, open PR heads, the actual merge order and the final branch tips.

Each simulated target has an active branch and a `-next` proposal. Each tree contains only `sector.json` and `hydrator.metadata`. The renderer merges flat values from global, environment, sector and region in that order. On unchanged targets, a Git note records the new source SHA without moving the proposal. This lets a healthy, unchanged integration sector pass a stage-only change through the ordering gate.

## What runs after each promotion

1. A local Python worker reads the sector snapshot at its merged Git revision. For each RC and MC, Terraform runs a real plan against [a provider-free fixture](prerequisites.tf). It has no resources. A failed precondition simulates a failed infrastructure prerequisite.
2. On success the worker passes planned outputs as Helm values. It renders the vendored Seaplane API chart for an RC and kube-applier for an MC from the recorded source commit. The sample chart number is a release marker. The chart packages stay unchanged. The worker checks the rendered image, replicas and marker, then discards the manifests.
3. The worker writes simulated sync revisions and health into Promoter's test Application CRD in kind. Promoter's own `ArgoCDCommitStatus` controller compares each Application with its local active branch. A separate inventory check verifies exactly which clusters reached that revision. One lagging MC leaves the sector pending even when its siblings have converged.
4. Promoter evaluates those statuses and stub e2e results before merging the next local PR. A stage-only update demonstrates the Git note path for an unchanged upstream sector.

## Scope

The runner never applies a Terraform plan or installs a Helm release. The simulated Applications have no Argo CD reconciler. AWS and its pipelines are excluded. The plan and render stages run locally. Prow is represented by synthetic e2e statuses. Konflux is simulated by the two-platform build and nudge. The production base images, build pipeline, signing, scanning and registry are excluded. A single-source Application following a local test branch exercises Promoter's gate. Live Argo CD sync, immutable multi-source pinning, Tide, soak and approval policy remain untested. This sequential experiment does not measure source-to-integration latency or behavior under sustained traffic.

The example promotion PRs on the fork mirror local runs. A separate driver copied the proposals and waited for local Promoter decisions before merging them on GitHub. It compared each merged Git tree and source SHA. The two systems produce different merge commits. The runner itself never publishes anything.
