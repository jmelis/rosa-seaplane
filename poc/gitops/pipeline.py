"""Local plan and render stages. Only the test Application records go to kind."""

import json
import os
import shutil
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
RC = "argocd/config/regional-cluster/seaplane-api"
MC = "argocd/config/management-cluster/kube-applier"


def plan(cluster, region, sha, ready):
    # Isolate the fixture from the real Terraform roots, CLI settings and credentials.
    directory = Path("plan")
    directory.mkdir(exist_ok=True)
    shutil.copyfile(HERE / "prerequisites.tf", directory / "main.tf")
    inputs = {"name": cluster, "region": region, "revision": sha, "ready": ready}
    (directory / "terraform.tfvars.json").write_text(json.dumps({"cluster": inputs}))

    (directory / "empty.tfrc").write_text("")

    def terraform(*args):
        return subprocess.run(
            ["terraform", *args],
            cwd=directory,
            check=False,
            text=True,
            capture_output=True,
            env={
                "PATH": os.environ["PATH"],
                "HOME": str(Path.home()),
                "TF_CLI_CONFIG_FILE": str((directory / "empty.tfrc").resolve()),
                "TFENV_AUTO_INSTALL": "false",
                "CHECKPOINT_DISABLE": "1",
            },
            timeout=30,
        )

    result = terraform(
        "plan",
        "-input=false",
        "-refresh=false",
        "-lock=false",
        "-no-color",
        "-out=preview",
    )
    if result.returncode:
        if (
            not ready
            and f"Simulated prerequisite failure for {cluster}." in result.stderr
        ):
            return None
        raise RuntimeError(result.stderr)
    assert ready
    preview = terraform("show", "-json", "preview")
    preview.check_returncode()
    planned = json.loads(preview.stdout)
    assert not planned.get("resource_changes")
    annotations = planned["planned_values"]["outputs"]["annotations"]["value"]
    assert annotations["git_revision"] == sha
    return annotations


def helm(chart, values, annotations):
    region = annotations["aws_region"]
    tag = values.get("apiImage", values["image"]) if chart == RC else values["image"]
    settings = {
        "image": {"registry": "example.invalid", "tag": tag},
        "deployment": {"replicas": values["replicas"]},
    }
    release = f"demo-v{values['chart']}"
    options = {"global": annotations}
    if chart == RC:
        options["seaplane-api"] = {
            "app": {"image": settings["image"]},
            "serviceAccount": {"annotations": {"poc.example.invalid/chart": release}},
            "deployment": settings["deployment"],
            "authz": {
                "tables": dict.fromkeys(("policies", "global", "regional"), "demo")
            },
            "installerRole": {
                "environmentId": "demo",
                "jumpRoleArn": "arn:aws:iam::111111111111:role/demo",
                "accountAccess": {
                    "tableArn": f"arn:aws:dynamodb:{region}:111111111111:table/demo",
                    "tableRegion": region,
                },
            },
            "clusterToken": {
                "issuerURL": "https://example.invalid",
                "signingKeyARN": f"arn:aws:kms:{region}:111111111111:key/demo",
            },
        }
    else:
        options["kube-applier"] = {"kubeApplier": settings}

    manifests = subprocess.run(
        ["helm", "template", release, str(Path("charts") / chart), "-f", "-"],
        input=json.dumps(options),
        text=True,
        stdout=subprocess.PIPE,
        check=True,
        timeout=30,
    ).stdout
    assert "kind: Deployment" in manifests
    assert release in manifests
    assert f"replicas: {values['replicas']}\n" in manifests
    image = "rosa-seaplane-api" if chart == RC else "rosa-seaplane-kube-applier"
    assert f'example.invalid/{image}:{tag}"' in manifests
    if chart == MC and "apiImage" in values:
        assert values["apiImage"] not in manifests
    return manifests


def application(target, cluster, sha, health):
    return {
        "apiVersion": "argoproj.io/v1alpha1",
        "kind": "Application",
        "metadata": {"name": cluster, "labels": {"experiment": "sectors"}},
        "spec": {
            "source": {
                "repoURL": "https://127.0.0.1:19001/demo/deploy.git",
                "targetRevision": target,
            }
        },
        "status": {
            "health": {"status": health},
            "sync": {"status": "Synced", "revision": sha},
        },
    }


def pipeline(git, repo, sha, old, failing=None, health="Healthy"):
    snapshot = json.loads(git("show", sha + ":sector.json"))
    target = snapshot["sector"]
    dry = json.loads(git("show", sha + ":hydrator.metadata"))["drySha"]
    Path("charts").mkdir(exist_ok=True)
    # Only the vendored charts from the dry revision are used. No dependency update.
    subprocess.run(
        [
            "git",
            "--git-dir",
            repo,
            "--work-tree",
            "charts",
            "restore",
            "--source",
            dry,
            "--worktree",
            "--",
            RC,
            MC,
        ],
        check=True,
    )

    apps = []
    failed = []
    for region, entry in snapshot["regions"].items():
        for role in ["rc", *(f"mc-{n + 1}" for n in range(entry["mcs"]))]:
            cluster = f"{target.replace('/', '-')}-{region}-{role}"
            annotations = plan(cluster, region, sha, f"{region}/{role}" != failing)
            if annotations is None:
                failed.append(f"{region}/{role}")
                apps.append(application(target, cluster, old, "Healthy"))
                print(f"  WAIT  {cluster} failed its plan, Argo CD stays at {old[:8]}")
                continue
            chart = RC if role == "rc" else MC
            rendered = helm(chart, entry["values"], annotations)
            if chart == MC and "apiImage" in entry["values"]:
                original = entry["values"].copy()
                original.pop("apiImage")
                assert helm(chart, original, annotations) == rendered
            apps.append(application(target, cluster, sha, health))
            print(
                f"  PLAN  {cluster} → Helm {Path(chart).name} → simulated {health} at {sha[:8]}"
            )
    assert failed == ([failing] if failing else [])
    # Promoter's test CRD has no status subresource. No Argo CD controller runs here.
    subprocess.run(
        ["kubectl", "apply", "-f", "-"],
        input=json.dumps({"apiVersion": "v1", "kind": "List", "items": apps}),
        stdout=subprocess.DEVNULL,
        text=True,
        check=True,
        timeout=30,
    )
    actual = json.loads(
        subprocess.check_output(
            [
                "kubectl",
                "get",
                "applications.argoproj.io",
                "-l",
                "experiment=sectors",
                "-o",
                "json",
            ],
            text=True,
            timeout=30,
        )
    )
    observed = {
        a["metadata"]["name"]: a["status"]["sync"]["revision"]
        for a in actual["items"]
        if a["spec"]["source"]["targetRevision"] == target
    }
    expected = {a["metadata"]["name"]: sha for a in apps}
    if failing:
        stalled = target.replace("/", "-") + "-" + failing.replace("/", "-")
        expected[stalled] = old
    assert observed == expected, (observed, expected)
    return "pending" if failed else "success"
