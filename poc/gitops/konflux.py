"""Replay the API push contract on disposable Tekton, entirely inside the lab."""

import base64
import json
import re
import select
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
JOB = HERE.parents[1] / "ci/konflux_nudge.py"
SOURCE = "gitops-poc-main"
URL = "https://github.com/jmelis/rosa-seaplane-api.git"
IMAGE = "rosa-tenant/rosa-seaplane-api"
API = Path("api").absolute()


def run(*args, data=None, timeout=120):
    return subprocess.run(
        args, input=data, stdout=subprocess.PIPE, check=True, timeout=timeout
    ).stdout


def checkout(repo, coupled):
    # No writes or pushes to the sibling repository.
    run(
        "git",
        "clone",
        "-q",
        "--single-branch",
        "--no-hardlinks",
        "-b",
        SOURCE,
        repo,
        API,
    )

    def git(*args):
        return run("git", "-C", API, *args).decode().strip()

    if len(git("rev-list", "--parents", "-n1", "HEAD").split()) != 3:
        raise ValueError(f"Expected an API merge commit at {SOURCE}")
    if coupled:
        git("switch", "-q", "-c", "change")
        chart = API / "seaplane-api/charts"
        version = chart / "Chart.yaml"
        template = chart / "templates/deployment.yaml"
        for path in (version, template):
            if path.resolve(strict=True) != path or not path.is_file():
                raise ValueError(f"Expected a regular chart file in the clone: {path}")
        major, minor, patch = yaml.safe_load(version.read_text())["version"].split(".")
        version.write_text(
            re.sub(
                r"(?m)^version: .+$",
                f"version: {major}.{minor}.{int(patch) + 1}",
                version.read_text(),
            )
        )
        template.write_text(
            template.read_text().replace(
                "      annotations:\n",
                '      annotations:\n        poc.example.invalid/coupled: "true"\n',
                1,
            )
        )
        git("commit", "-qam", "Exercise a coupled API chart update")
        git("switch", "-q", SOURCE)
        git("merge", "--no-ff", "-qm", "Merge the lab chart change", "change")
    return git("rev-parse", "HEAD")


def push_spec(rev):
    """Check the real template as data. Never apply tasks from the API checkout."""
    doc = yaml.safe_load((API / ".tekton/rosa-seaplane-api-push.yaml").read_text())
    meta, spec = doc["metadata"], doc["spec"]
    assert doc["apiVersion"] == "tekton.dev/v1" and doc["kind"] == "PipelineRun"
    assert (
        meta["annotations"]["pipelinesascode.tekton.dev/on-cel-expression"]
        == 'event == "push" && target_branch == "main"'
    )
    component = meta["labels"]["appstudio.openshift.io/component"]
    assert component == "rosa-seaplane-api" and meta["namespace"] == "rosa-tenant"
    params = {p["name"]: p["value"] for p in spec["params"]}
    assert params["build-platforms"] == ["linux/x86_64", "linux/arm64"]
    assert params["dockerfile"] == "seaplane-api/Containerfile"
    assert (
        params["revision"] == "{{revision}}" and params["git-url"] == "{{source_url}}"
    )
    assert (
        params["output-image"]
        == "quay.io/redhat-user-workloads/" + IMAGE + ":{{revision}}"
    )
    pipeline = yaml.safe_load((HERE / "konflux.yaml").read_text())
    results = {r["name"]: r["value"] for r in spec["pipelineSpec"]["results"]}
    expected = {
        "IMAGE_URL": "$(tasks.build-image-index.results.IMAGE_URL)",
        "IMAGE_DIGEST": "$(tasks.build-image-index.results.IMAGE_DIGEST)",
        "CHAINS-GIT_URL": "$(tasks.clone-repository.results.url)",
        "CHAINS-GIT_COMMIT": "$(tasks.clone-repository.results.commit)",
    }
    assert expected.items() <= results.items()
    pipeline["results"] = [{"name": k, "value": results[k]} for k in expected]
    return {
        "apiVersion": "tekton.dev/v1",
        "kind": "PipelineRun",
        "metadata": {
            "generateName": "rosa-seaplane-api-on-push-",
            "labels": {
                "appstudio.openshift.io/component": component,
                "pipelines.appstudio.openshift.io/type": "build",
                "pipelinesascode.tekton.dev/event-type": "push",
            },
            "annotations": {
                "build.appstudio.redhat.com/commit_sha": rev,
                "build.appstudio.redhat.com/target_branch": SOURCE,
            },
        },
        "spec": {
            "pipelineSpec": pipeline,
            "taskRunTemplate": {"podTemplate": {"automountServiceAccountToken": False}},
        },
    }


@contextmanager
def registry():
    with subprocess.Popen(
        [
            "kubectl",
            "port-forward",
            "--address",
            "127.0.0.1",
            "pod/lab-registry",
            ":5000",
        ],
        stdout=subprocess.PIPE,
    ) as process:
        try:
            if not select.select([process.stdout], [], [], 30)[0]:
                raise TimeoutError("Registry port-forward")
            line = process.stdout.readline().decode()
            yield int(re.match(r"Forwarding from 127\.0\.0\.1:(\d+) -> 5000", line)[1])
        finally:
            process.terminate()


def pipeline(doc):
    name = (
        run("kubectl", "create", "-o", "name", "-f", "-", data=json.dumps(doc).encode())
        .decode()
        .strip()
    )
    print("BUILD ", name)
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        report = run("kubectl", "get", name, "-o", "json")
        status = json.loads(report).get("status", {})
        for condition in status.get("conditions", []):
            if condition["type"] != "Succeeded":
                continue
            if condition["status"] == "True":
                return report
            if condition["status"] == "False":
                logs = run(
                    "kubectl",
                    "logs",
                    "-l",
                    "tekton.dev/pipelineRun=" + name.split("/")[-1],
                    "--all-containers=true",
                    "--tail=12",
                )
                raise RuntimeError(f"{condition}\n{logs.decode()}")
        time.sleep(1)
    raise TimeoutError(name)


def publish(rev, port, layout):
    doc = push_spec(rev)
    obj = run("git", "-C", API, "cat-file", "commit", rev)
    params = {
        "revision": rev,
        "git-url": URL,
        "commit-object": base64.b64encode(obj).decode(),
        "output-image": f"lab-registry:5000/{IMAGE}:{rev}",
    }
    index = json.loads((layout / "index.json").read_bytes())["manifests"][0]["digest"]
    manifest = json.loads((layout / "blobs/sha256" / index.split(":")[1]).read_bytes())
    repo = f"127.0.0.1:{port}/{IMAGE}"
    for child in manifest["manifests"]:
        arch = child["platform"]["architecture"]
        params[arch] = child["digest"]
        run(
            "oras",
            "cp",
            "--from-oci-layout",
            "--to-plain-http",
            "--platform",
            f"linux/{arch}",
            f"{layout}:{rev}",
            f"{repo}:{rev}-{arch}",
        )
    doc["spec"]["params"] = [{"name": k, "value": v} for k, v in params.items()]
    report = pipeline(doc)
    Path("push.json").write_bytes(report)
    # Local stand-in for a trusted build-event signer, separate from the SCM app.
    run("openssl", "genrsa", "-out", "signer.pem", "2048")
    run("openssl", "rsa", "-in", "signer.pem", "-pubout", "-out", "signer.pub")
    run(
        "openssl",
        "dgst",
        "-sha256",
        "-sign",
        "signer.pem",
        "-out",
        "push.sig",
        "push.json",
    )
    Path("signer.pem").unlink()
    digest = next(
        r["value"]
        for r in json.loads(report)["status"]["results"]
        if r["name"] == "IMAGE_DIGEST"
    )
    print("BUILD  signed local PipelineRun", digest)
    return digest


def job(repo, base, port, head=None):
    args = [
        sys.executable,
        JOB,
        "--repo",
        repo,
        "--base",
        base,
        "--source",
        API,
        "--run",
        "push.json",
        "--key",
        "signer.pub",
        "--signature",
        "push.sig",
        "--lab-port",
        str(port),
    ]
    if head:
        args += ["--verify", head]
    result = subprocess.run(args, check=False, capture_output=True, timeout=240)
    if result.returncode:
        raise RuntimeError(result.stderr.decode())
    return json.loads(result.stdout)


def mirror(revision, digest, port):
    registry = f"127.0.0.1:{port}"
    run(
        "oras",
        "cp",
        "--from-plain-http",
        "--to-plain-http",
        f"{registry}/{IMAGE}@{digest}",
        f"{registry}/deploy/rosa-seaplane-api:{revision}",
    )
    print("MIRROR built index copied to lab deployment repository")


def reject_job(repo, base, port, reason, head=None):
    try:
        job(repo, base, port, head)
    except RuntimeError as err:
        expected = {
            "missing mirror": ("/deploy/rosa-seaplane-api:", ": not found"),
            "tampered report": ("Invalid build report signature",),
            "unrelated PR edit": ("Unexpected changes in nudge PR",),
        }
        if not all(token in str(err) for token in expected[reason]):
            raise
        print("BLOCK ", reason)
        return
    raise AssertionError(f"Accepted {reason}")
