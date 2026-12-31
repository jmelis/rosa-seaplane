#!/usr/bin/env python3
# /// script
# requires-python = ">=3.13"
# dependencies = ["PyYAML>=6"]
# ///
"""Prepare or independently verify the API nudge from an authenticated build report.

Run from a trusted checkout. A separate publisher owns the SCM credentials.
The CI runner supplies the public key, source checkout, base SHA and registry.
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

COMPONENT = "rosa-seaplane-api"
REPOSITORY = "https://github.com/openshift-online/rosa-seaplane-api.git"
IMAGE = "quay.io/redhat-user-workloads/rosa-tenant/rosa-seaplane-api"
WRAPPER = "argocd/config/regional-cluster/seaplane-api"
CHART = "seaplane-api/charts"
SHA = r"[a-f0-9]{40}"
DIGEST = r"sha256:[a-f0-9]{64}"
PIN = f"{SHA}@{DIGEST}"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def command(*args, env=None, data=None):
    return subprocess.run(
        args, check=True, stdout=subprocess.PIPE, input=data, env=env, timeout=120
    ).stdout


def git(repo, *args, **kwargs):
    return command("git", "-C", repo, *args, **kwargs).decode().strip()


def fields(items):
    result = {}
    for item in items:
        name = item["name"]
        require(name not in result, f"Duplicate field {name}")
        result[name] = item["value"]
    return result


def read_push(run, lab=False):
    """Validate identities against policy, never against URLs supplied by a PR."""
    require(
        (run["apiVersion"], run["kind"]) == ("tekton.dev/v1", "PipelineRun"),
        "Wrong build type",
    )
    meta = run["metadata"]
    labels, annotations = meta["labels"], meta["annotations"]
    branch = "gitops-poc-main" if lab else "main"
    repo = REPOSITORY.replace("openshift-online/", "jmelis/") if lab else REPOSITORY
    require(
        meta["namespace"] == ("default" if lab else "rosa-tenant")
        and labels["appstudio.openshift.io/component"] == COMPONENT
        and labels["pipelines.appstudio.openshift.io/type"] == "build"
        and labels["pipelinesascode.tekton.dev/event-type"] == "push"
        and annotations["build.appstudio.redhat.com/target_branch"] == branch,
        "Expected an API push build on the trusted branch",
    )
    status = run["status"]
    require(
        [c["status"] for c in status["conditions"] if c["type"] == "Succeeded"]
        == ["True"]
        and status.get("completionTime"),
        "Build did not succeed",
    )
    results = fields(status["results"])
    params = fields(run["spec"]["params"])
    rev, digest = results["CHAINS-GIT_COMMIT"], results["IMAGE_DIGEST"]
    require(re.fullmatch(SHA, rev) and re.fullmatch(DIGEST, digest), "Malformed pin")
    require(
        params["revision"]
        == annotations["build.appstudio.redhat.com/commit_sha"]
        == rev
        and results["CHAINS-GIT_URL"].removesuffix(".git") == repo.removesuffix(".git")
        and params["git-url"].removesuffix(".git") == repo.removesuffix(".git"),
        "Source mismatch",
    )
    image = "lab-registry:5000/rosa-tenant/" + COMPONENT if lab else IMAGE
    require(
        results["IMAGE_URL"] == params["output-image"] == f"{image}:{rev}",
        "Image mismatch",
    )
    return rev, digest


def verify_registry(repository, rev, digest, lab=False):
    """Check that the tag resolves to the reported index and both images exist."""

    def fetch(ref):
        data = command(
            "oras", "manifest", "fetch", *(["--plain-http"] if lab else []), ref
        )
        return json.loads(data), "sha256:" + hashlib.sha256(data).hexdigest()

    index, actual = fetch(f"{repository}:{rev}")
    require(actual == digest, "Registry tag does not match signed digest")
    platforms = set()
    for entry in index["manifests"]:
        platform = entry["platform"]
        arch = platform["architecture"]
        require(
            platform["os"] == "linux" and arch not in platforms, "Unexpected platform"
        )
        platforms.add(arch)
        child = entry["digest"]
        require(re.fullmatch(DIGEST, child), "Malformed child digest")
        manifest, actual = fetch(f"{repository}@{child}")
        require(
            actual == child and manifest["layers"],
            "Missing or incorrect child manifest",
        )
        for layer in manifest["layers"]:
            layer_digest = layer["digest"]
            require(re.fullmatch(DIGEST, layer_digest), "Malformed layer digest")
            descriptor = json.loads(
                command(
                    "oras",
                    "blob",
                    "fetch",
                    "--descriptor",
                    *(["--plain-http"] if lab else []),
                    f"{repository}@{layer_digest}",
                )
            )
            require(
                descriptor["digest"] == layer_digest
                and descriptor["size"] == layer["size"],
                "Incorrect layer",
            )
        config = manifest["config"]["digest"]
        require(re.fullmatch(DIGEST, config), "Malformed config digest")
        blob = command(
            "oras",
            "blob",
            "fetch",
            "--output",
            "-",
            *(["--plain-http"] if lab else []),
            f"{repository}@{config}",
        )
        info = json.loads(blob)
        require(
            "sha256:" + hashlib.sha256(blob).hexdigest() == config
            and info["architecture"] == arch
            and info["os"] == "linux",
            "Incorrect image config",
        )
        if lab:
            require(
                info["config"]["Labels"]["org.opencontainers.image.revision"] == rev,
                "Wrong image revision",
            )
    require(platforms == {"arm64", "amd64"}, "Expected both Linux architectures")


def load(path):
    return yaml.safe_load(path.read_text())


def replace_scalar(path, key, old, new):
    # Preserve comments, key order and unrelated values in the wrapper.
    pattern = rf'(?m)^([ ]+{key}:[ ]*)(["\']?){re.escape(old)}\2([ ]*)$'
    result, count = re.subn(
        pattern, lambda m: m[1] + m[2] + new + m[2] + m[3], path.read_text()
    )
    require(count == 1, f"Expected exactly one {key} with the old value in {path.name}")
    path.write_text(result)


def update(chart, source, rev, digest):
    values = chart / "values.yaml"
    pin = f"{rev}@{digest}"
    image = load(values)["seaplane-api"]["app"]["image"]
    old = image["tag"]
    require(
        image["repository"] == COMPONENT and re.fullmatch(PIN, old),
        "Unexpected API wrapper",
    )
    old_rev = old.split("@")[0]
    if old_rev == rev:
        require(old == pin, "Conflicting digest for the same source")
    git(source, "merge-base", "--is-ancestor", old_rev, rev)
    replace_scalar(values, "tag", old, pin)

    lock = chart / "Chart.lock"
    old_lock = lock.read_bytes()
    sources = chart / "Chart.sources.yaml"
    [src] = load(sources)["sources"]
    [dep] = load(chart / "Chart.yaml")["dependencies"]
    require(
        src["repository"] == REPOSITORY
        and src["chartPath"] == CHART
        and dep["name"] == src["name"] == "platform-api"
        and dep["version"] == src["version"]
        and re.fullmatch(SHA, src["revision"]),
        "Unexpected chart source",
    )
    git(source, "merge-base", "--is-ancestor", src["revision"], rev)
    target = yaml.safe_load(git(source, "show", f"{rev}:{CHART}/Chart.yaml"))
    version = target["version"]
    require(
        target["name"] == src["name"]
        and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version),
        "Unsupported chart metadata",
    )
    replace_scalar(sources, "revision", src["revision"], rev)
    if version != src["version"]:
        replace_scalar(sources, "version", src["version"], version)
        replace_scalar(chart / "Chart.yaml", "version", dep["version"], version)
    # Use the same packager as make helm-deps. Only the exact canonical URL
    # maps to the trusted checkout. Never execute scripts from the candidate.
    env = dict(
        os.environ,
        GIT_CONFIG_COUNT="1",
        GIT_CONFIG_KEY_0=f"url.{source.resolve().as_uri()}.insteadOf",
        GIT_CONFIG_VALUE_0=REPOSITORY,
        GIT_ALLOW_PROTOCOL="file",
    )
    command(
        sys.executable,
        Path(__file__).with_name("vendor-git-helm-chart.py"),
        chart,
        env=env,
    )
    if lock.read_bytes() != old_lock:
        # The independent check must reproduce the exact tree even when the
        # chart version changes. Use the component commit time, never wall time.
        stamp = git(source, "show", "-s", "--format=%cI", rev)
        lock.write_text(
            re.sub(r"(?m)^generated: .+$", f"generated: '{stamp}'", lock.read_text())
        )


def expected_tree(repo, base, source, rev, digest):
    """Make an isolated index so no user working tree or proposal code is used."""
    with tempfile.TemporaryDirectory() as work:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(work) / "index"))
        root = Path(work) / "checkout"
        root.mkdir()

        def index(*args):
            return git(repo, "--work-tree", root, *args, env=env)

        index("read-tree", base)
        index("restore", "--source", base, "--worktree", "--", WRAPPER)
        chart = root / WRAPPER
        require(
            not any(p.is_symlink() for p in chart.rglob("*")),
            "Symlink in chart wrapper",
        )
        update(chart, source, rev, digest)
        index("add", "-A", "--", WRAPPER)
        return index("write-tree")


def job(args):
    payload = args.run.read_bytes()
    verification = subprocess.run(
        [
            "openssl",
            "dgst",
            "-sha256",
            "-verify",
            args.key,
            "-signature",
            args.signature,
        ],
        input=payload,
        capture_output=True,
        check=False,
        timeout=30,
    )
    require(verification.returncode == 0, "Invalid build report signature")
    lab = args.lab_port is not None
    rev, digest = read_push(json.loads(payload), lab)
    require(re.fullmatch(SHA, args.base), "Invalid base commit")
    branch = "gitops-poc-main" if lab else "main"
    require(
        git(args.repo, "rev-parse", f"refs/heads/{branch}") == args.base, "Stale base"
    )
    git(args.source, "merge-base", "--is-ancestor", rev, f"refs/heads/{branch}")
    if lab:
        registry = f"127.0.0.1:{args.lab_port}/deploy/{COMPONENT}"
    else:
        registry = args.registry
        require(
            registry and registry.endswith("/" + COMPONENT),
            "Missing trusted deployment registry",
        )
    verify_registry(registry, rev, digest, lab)
    tree = expected_tree(args.repo, args.base, args.source, rev, digest)
    if args.verify:
        require(
            re.fullmatch(SHA, args.verify)
            and git(args.repo, "show", "-s", "--format=%P", args.verify) == args.base
            and git(args.repo, "rev-parse", args.verify + "^{tree}") == tree,
            "Unexpected changes in nudge PR",
        )
    if tree == git(args.repo, "rev-parse", args.base + "^{tree}"):
        return {"unchanged": True, "revision": rev}
    result = {"tree": tree, "revision": rev, "digest": digest}
    if not args.verify:
        # The publisher only needs to create this branch and PR. A separate
        # presubmit rebuilds the exact tree before it posts pin-verified.
        title = f"Nudge API to {rev}@{digest}"
        head = git(args.repo, "commit-tree", tree, "-p", args.base, "-m", title)
        result["proposal"] = {
            "commit": head,
            "head": f"ci/api-{rev[:12]}",
            "base": branch,
            "title": title,
        }
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("run", "key", "signature", "source", "repo"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument(
        "--verify", help="Require this nudge PR head to match the rebuilt tree"
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--lab-port", type=int, help="Test-only loopback registry in disposable kind"
    )
    group.add_argument(
        "--registry", help="Trusted deployment repository, including image name"
    )
    print(json.dumps(job(parser.parse_args())))
