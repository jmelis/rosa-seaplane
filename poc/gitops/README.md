# Sector promotion experiment

Run GitOps Promoter against a disposable Kubernetes cluster and the project's [test GitHub server](https://github.com/argoproj-labs/gitops-promoter/tree/v0.51.0/test/scmserver). The controller opens and merges real Git PRs in a temporary local repository. No GitHub token, AWS credentials or access to a deployed cluster is needed.

## Run locally

Use Bash, Git, Python 3.10+, Go 1.27 or automatic toolchain download, OpenSSL, curl, kubectl, kind and a running Docker or Podman engine. The run needs network access for the pinned upstream code, Go modules and kind node image. Keep loopback ports 3333, 19000 and 19001 free.

```bash
# From the repository root
./poc/gitops/run.sh

# With Podman
KIND_EXPERIMENTAL_PROVIDER=podman ./poc/gitops/run.sh
```

By default the script copies the current Git commit into a temporary repository and generates two changes from [fixture.json](fixture.json). To replay the source history on `gitops-poc-main`, use a full checkout containing the baseline and both fixture changes and run `./poc/gitops/run.sh --replay`. Replay uses the last three first-parent commits that changed the fixture. It checks that the two changes match this experiment. Both modes are local. Neither pushes branches nor contacts GitHub to create PRs.

The runner builds Promoter v0.51.0 with its webhook listener restricted to loopback. It creates a unique kind cluster, private kubeconfig and disposable GitHub App key. It removes the cluster and temporary directory on exit. The controller polls every two seconds and uses its own automatic merge feature. No Argo CD installation is needed.

## What to look for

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

## Scope

The controller, Git repository, PR merges and Kubernetes resources are real. The workload inputs, per-cluster Terraform and Argo CD observations, health and e2e signals are fixtures. The simulation runs one change at a time. It does not configure GitHub Apps, Tide, Konflux, Prow, soak or approval policy. It does not measure source-to-integration latency or test sustained traffic. The real deployment configuration and generated files remain untouched.
