"""Build disposable target trees using the repository renderer and tracked blobs."""

import io
import json
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout
from functools import lru_cache
from pathlib import Path

import yaml
from nudge import PIN, api_tag
from pipeline import TF

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import render  # noqa: E402

GLOBAL = "defaults.yaml"
STAGE = "stage/defaults.yaml"
PROD = "production/defaults.yaml"
FIRST = "production/s1/defaults.yaml"
LAST = "production/s2/defaults.yaml"
EAST = "production/s2/us-east-1.yaml"
POLICY = "promotion.yaml"
LAB_TF = "terraform/poc/prerequisites.tf"


def app(cfg, key):
    layer = cfg.setdefault(key, {})
    return (
        layer.setdefault("applications", {})
        .setdefault("regional-cluster", {})
        .setdefault("seaplane-api", {})
    )


def replicas(cfg, key, count):
    app(cfg, key).setdefault("deployment", {})["replicas"] = count


def args(cfg, key):
    return app(cfg, key).setdefault("app", {}).setdefault("args", {})


def image(cfg, tag):
    app(cfg, GLOBAL)["app"]["image"] = {"registry": "example.invalid", "tag": tag}


def region(mcs=1):
    return {"provision_mcs": {f"mc{n + 1:02d}": {} for n in range(mcs)}}


def restore(repo, dry, dest, *paths):
    subprocess.run(
        [
            "git",
            "--git-dir",
            repo,
            "--work-tree",
            dest,
            "restore",
            "--source",
            dry,
            "--worktree",
            "--",
            *paths,
        ],
        check=True,
        timeout=60,
    )


def load(repo, base):
    with tempfile.TemporaryDirectory() as work:
        restore(repo, base, work, "config")
        root = Path(work) / "config"
        return {
            str(p.relative_to(root)): render.load_yaml(p)
            for p in root.rglob("*.yaml")
            if "templates" not in p.parts
        }


def seed(cfg):
    """Provide simulated changes without touching the checked-out YAML files."""
    image(cfg, "v2")
    replicas(cfg, GLOBAL, 1)
    replicas(cfg, STAGE, 3)


def commit(git, source, title, edits):
    parent = git("rev-parse", source)
    git("read-tree", parent)
    for path, contents in edits.items():
        if contents is None:
            git("update-index", "--index-info", data=f"0 {'0' * 40}\t{path}\n")
        else:
            blob = git("hash-object", "-w", "--stdin", data=contents)
            git("update-index", "--add", "--cacheinfo", f"100644,{blob},{path}")
    head = git("commit-tree", git("write-tree"), "-p", parent, "-m", title)
    git("update-ref", "refs/heads/" + source, head, parent)
    return head


def change(git, repo, source, cfg, title, reset_pin=False):
    old = load(repo, git("rev-parse", source))
    edits = {}
    for key in sorted(old.keys() | cfg.keys()):
        if old.get(key) != cfg.get(key):
            edits["config/" + key] = (
                yaml.safe_dump(cfg[key], sort_keys=False) if key in cfg else None
            )
    if reset_pin:
        edits[PIN] = None
    return commit(git, source, title, edits)


def check_pins(cfg):
    for key, layer in cfg.items():
        if key in (GLOBAL, POLICY) or key.startswith(("ephemeral/", "mc-only/")):
            continue
        rc = layer.get("regional_cluster", {})
        apps = layer.get("applications", {})
        api = apps.get("regional-cluster", {}).get("seaplane-api", {})
        mc = apps.get("management-cluster", {}).get("kube-applier", {})
        if (
            "image" in api.get("app", {})
            or "image" in mc.get("kubeApplier", {})
            or "platform_image" in layer
            or "revision" in layer.get("git", {})
            or any(k.startswith("zoa_") and "image" in k for k in rc)
        ):
            raise ValueError(f"Pins must be global. Check {key}")


@lru_cache(maxsize=256)
def runtime(git, dry):
    """Copy the source revision's runtime paths, preserving modes and vendored blobs."""
    roots = (
        "argocd/config",
        "terraform",
        "scripts/buildspec",
        "scripts/pipeline-common",
        "scripts/bootstrap-argocd.sh",
        "scripts/bootstrap-central-account.sh",
        "scripts/bootstrap-state.sh",
        "scripts/provision-cluster-resources.sh",
        TF,
    )
    rows = []
    for line in git("ls-tree", "-r", dry, "--", *roots).splitlines():
        entry, path = line.split("\t", 1)
        if (
            path.endswith((".md", ".tftest.hcl"))
            or "/tests/" in path
            or Path(path).name.startswith("test_")
        ):
            continue
        rows.append(f"{entry}\t{LAB_TF if path == TF else path}\n")
    git("read-tree", "--empty")
    git("update-index", "--index-info", data="".join(rows))
    return git("write-tree")


def route_at(repo, dry):
    with tempfile.TemporaryDirectory() as work:
        restore(repo, dry, work, "config")
        policy = render.promotion_route(Path(work) / "config")
        return {"environment/" + name: gates for name, gates in policy.items()}


@lru_cache(maxsize=256)
def trees(git, repo, dry, target):
    """Build the payload first so metadata-only changes never trigger promotion."""
    name = target.removeprefix("environment/")
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        restore(repo, dry, root, "config")
        config = root / "config"
        route = render.promotion_route(config)
        check_pins(
            {
                str(p.relative_to(config)): render.load_yaml(p)
                for p in config.glob("*/*/*.yaml")
            }
            | {
                str(p.relative_to(config)): render.load_yaml(p)
                for p in config.glob("*/defaults.yaml")
            }
        )
        overrides = {}
        if git("ls-tree", "--name-only", dry, "--", PIN):
            tag = api_tag(json.loads(git("show", f"{dry}:{PIN}")))
            overrides = {
                "applications": {
                    "regional-cluster": {
                        "seaplane-api": {
                            "app": {
                                "image": {"registry": "example.invalid", "tag": tag}
                            }
                        }
                    }
                }
            }
        with redirect_stdout(io.StringIO()):
            render.render_deploy(
                config,
                root / "deploy",
                root / "types",
                route,
                name,
                overrides=overrides,
            )
        git("read-tree", runtime(git, dry))
        git("--work-tree", work, "add", "-f", "--", "deploy")
        payload = git("write-tree")
        metadata = json.dumps({"drySha": dry, "sector": target})
        blob = git("hash-object", "-w", "--stdin", data=metadata)
        git("update-index", "--add", "--cacheinfo", f"100644,{blob},hydrator.metadata")
        return payload, git("write-tree")


def inventory(git, sha):
    return json.loads(git("show", sha + ":deploy/region-definitions.json"))


def api_values(git, sha, region):
    path = f"deploy/{region}/argocd-values-regional-cluster.yaml"
    return yaml.safe_load(git("show", f"{sha}:{path}"))["seaplane-api"]


def verify(git, repo, sha, dry, target):
    assert git("rev-parse", sha + "^{tree}") == trees(git, repo, dry, target)[1]
    assert json.loads(git("show", sha + ":hydrator.metadata")) == {
        "drySha": dry,
        "sector": target,
    }
    entries = inventory(git, sha)
    assert entries and all(
        m["environment"] == target.split("/")[1] for m in entries.values()
    )
    assert set(git("ls-tree", "--name-only", sha + ":deploy").splitlines()) == {
        *entries,
        "region-definitions.json",
    }
    assert set(git("ls-tree", "--name-only", sha).splitlines()) == {
        "argocd",
        "terraform",
        "scripts",
        "deploy",
        "hydrator.metadata",
    }
