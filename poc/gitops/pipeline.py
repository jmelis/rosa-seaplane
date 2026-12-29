"""Local plan and render stages. Only the test Application records go to kind."""

import hashlib
import json
import os
import subprocess
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
RC = "argocd/config/regional-cluster/seaplane-api"
MC = "argocd/config/management-cluster/kube-applier"


TF = "poc/gitops/prerequisites.tf"
BASE_TF = (HERE / "prerequisites.tf").read_text()
INFRA_TF = BASE_TF.replace("revision = 1,", "revision = 2,")
FEED_TF = INFRA_TF.replace(
    "cluster_name = var.cluster.name",
    'cluster_name = var.cluster.name\n    zone         = "zone-blue"',
)


def plan(cluster, region, sha, ready, program, zoa):
    # Isolate the fixture from the real Terraform roots, CLI settings and credentials.
    directory = Path("plan")
    directory.mkdir(exist_ok=True)
    if program not in (BASE_TF, INFRA_TF, FEED_TF):
        raise ValueError(
            "Only the three known resource-free Terraform fixtures are allowed"
        )
    (directory / "main.tf").write_text(program)
    inputs = {
        "zoa": zoa,
        "name": cluster,
        "region": region,
        "revision": sha,
        "ready": ready,
    }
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

    terraform("validate", "-no-color").check_returncode()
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
    infra = planned["planned_values"]["outputs"]["infrastructure"]["value"]
    assert infra["zoa"] == zoa
    return annotations, infra


def through_secret(cluster, annotations):
    """The kind Secret only holds synthetic fixture annotations."""
    secret = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": cluster, "annotations": annotations},
    }
    subprocess.run(
        ["kubectl", "apply", "-f", "-"],
        input=json.dumps(secret),
        text=True,
        check=True,
        stdout=subprocess.DEVNULL,
        timeout=15,
    )
    result = json.loads(
        subprocess.check_output(
            ["kubectl", "get", "secret", cluster, "-o", "json"], text=True, timeout=15
        )
    )
    fields = {
        k: v
        for k, v in result["metadata"]["annotations"].items()
        if not k.startswith("kubectl.")
    }
    assert fields == annotations
    return fields


def helm(root, chart, values, annotations, overlay):
    region = annotations["aws_region"]
    tag = values["image"]
    settings = {
        "image": {"registry": "example.invalid", "tag": tag},
        "deployment": {"replicas": values["replicas"]},
    }
    release = f"demo-v{values['chart']}"
    options = {"global": annotations}
    if chart == RC:
        options["seaplane-api"] = {
            "app": {
                "image": settings["image"],
                "args": {
                    "logLevel": values.get("logLevel", "info"),
                    "logFormat": values.get("logFormat", "json"),
                },
            },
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
        [
            "helm",
            "template",
            release,
            str(root / chart),
            "-f",
            str(overlay),
            "-f",
            "-",
        ],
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


def pipeline(
    git,
    repo,
    sha,
    old,
    failing=None,
    health="Healthy",
    *,
    evidence=None,
    fail_apply=None,
):
    from layout import LAB_TF, inventory, restore

    target = json.loads(git("show", sha + ":hydrator.metadata"))["sector"]
    members = inventory(git, sha)
    # Use only the admitted tree, including the actual RC/MC overlays and inputs.
    root = Path("charts") / sha
    root.mkdir(parents=True, exist_ok=True)
    restore(repo, sha, root, RC, MC, LAB_TF, "deploy")
    program = (root / LAB_TF).read_text()
    apps = []
    failed = []
    for region, entry in members.items():
        folder = root / "deploy" / region
        for role in ["rc", *entry["management_clusters"]]:
            cluster = f"{entry['environment']}-{region}-{role}"
            member = f"{region}/{role}"
            chart = RC if role == "rc" else MC
            kind = "regional-cluster" if role == "rc" else "management-cluster"
            unit = kind if role == "rc" else f"{kind}-{role}"
            inputs = json.loads(
                (folder / f"pipeline-{unit}-inputs/terraform.json").read_text()
            )
            assert (
                inputs["region"] == region
                and inputs["environment"] == entry["environment"]
            )
            if role != "rc":
                assert inputs["management_id"] == role
            overlay = folder / f"argocd-values-{kind}.yaml"
            bootstrap = (
                folder / f"argocd-bootstrap-{kind}/applicationset.yaml"
            ).read_text()
            assert (
                "$values/deploy/{{ .metadata.labels.region_deployment }}/argocd-values-"
                in bootstrap
            )
            planned = plan(
                cluster,
                inputs["region"],
                sha,
                member != failing,
                program,
                inputs["zoa_lambda_image_tag"],
            )
            apply_failed = fail_apply in (region, member)
            if planned is None or apply_failed:
                failed.append(f"{region}/{role}")
                apps.append(application(target, cluster, old, "Healthy"))
                phase = "simulated apply" if apply_failed else "plan"
                print(
                    f"  WAIT  {cluster} failed its {phase}, Argo CD stays at {old[:8]}"
                )
                continue
            annotations, infra = planned
            if evidence is not None:
                annotations = through_secret(cluster, annotations)
            values = yaml.safe_load(overlay.read_text())
            base = yaml.safe_load((root / chart / "values.yaml").read_text())
            if chart == RC:
                api = values["seaplane-api"]
                app = api["app"]
                tag = app.get("image", base["seaplane-api"]["app"]["image"])["tag"]
                replicas = api.get("deployment", {}).get(
                    "replicas", base["seaplane-api"]["deployment"]["replicas"]
                )
                args = app.get("args", {})
            else:
                tag = base["kube-applier"]["kubeApplier"]["image"]["tag"]
                replicas, args = (
                    base["kube-applier"]["kubeApplier"]["deployment"]["replicas"],
                    {},
                )
            rendered = helm(
                root,
                chart,
                {"image": tag, "replicas": replicas, "chart": 2, **args},
                annotations,
                overlay,
            )
            if evidence is not None:
                if chart == RC and "zone" in annotations:
                    assert "zone-blue" in rendered
                normalized = rendered.replace(sha, "REVISION")
                evidence[cluster] = (
                    infra,
                    hashlib.sha256(normalized.encode()).hexdigest(),
                )
            apps.append(application(target, cluster, sha, health))
            print(
                f"  PLAN  {cluster} → Helm {Path(chart).name} → simulated {health} at {sha[:8]}"
            )
    expected_failures = [failing] if failing else []
    if fail_apply:
        if "/" in fail_apply:
            expected_failures = [fail_apply]
        else:
            expected_failures = [
                f"{fail_apply}/{role}"
                for role in ["rc", *members[fail_apply]["management_clusters"]]
            ]
    assert failed == expected_failures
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
    for member in failed:
        stalled = target.split("/")[1] + "-" + member.replace("/", "-")
        expected[stalled] = old
    assert observed == expected, (observed, expected)
    return "pending" if failed else "success"
