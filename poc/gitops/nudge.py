"""Build a local OCI image index and emit the simulated Konflux nudge as JSON."""

import argparse
import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
from pathlib import Path

PIN = "poc/gitops/api-pin.json"
OCI = "application/vnd.oci.image."


def api_tag(pin):
    revision = pin["revision"]
    digest = pin["digest"]
    if not re.fullmatch("[0-9a-f]{40}", revision) or not re.fullmatch(
        "sha256:[0-9a-f]{64}", digest
    ):
        raise ValueError("Expected the API merge SHA and the digest of its OCI index")
    return f"{revision}@{digest}"


def encode(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode()


def blob(layout, media, content):
    digest = hashlib.sha256(content).hexdigest()
    (layout / "blobs" / "sha256" / digest).write_bytes(content)
    return {
        "mediaType": OCI + media,
        "size": len(content),
        "digest": "sha256:" + digest,
    }


def image(layout, checkout, arch, revision, title):
    binary = checkout / "rosa-seaplane-api"
    subprocess.run(
        [
            "go",
            "build",
            "-mod=readonly",
            "-buildvcs=false",
            "-trimpath",
            "-ldflags=-w -s",
            "-o",
            binary,
            "./cmd",
        ],
        cwd=checkout / "seaplane-api",
        env={
            **{
                k: os.environ[k]
                for k in (
                    "PATH",
                    "HOME",
                    "TMPDIR",
                    "GOCACHE",
                    "GOMODCACHE",
                    "GOMAXPROCS",
                    "GOTOOLCHAIN",
                    "GOPROXY",
                    "GOPATH",
                )
                if k in os.environ
            },
            "GOOS": "linux",
            "GOARCH": arch,
            "CGO_ENABLED": "0",
            "GOWORK": "off",
        },
        check=True,
    )
    # A deterministic scratch layer is enough to test digest propagation.
    # No production base image, signing credentials or registry are involved.
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w") as archive, binary.open("rb") as stream:
        info = tarfile.TarInfo("app/rosa-seaplane-api")
        info.size = binary.stat().st_size
        info.mode = 0o755
        archive.addfile(info, stream)
    layer = blob(layout, "layer.v1.tar", data.getvalue())
    platform = {"os": "linux", "architecture": arch}
    config = {
        **platform,
        "config": {
            "User": "65534:65534",
            "Entrypoint": ["/app/rosa-seaplane-api"],
            "Cmd": ["serve"],
            "Labels": {
                "org.opencontainers.image.revision": revision,
                "org.opencontainers.image.title": title,
            },
        },
        "rootfs": {"type": "layers", "diff_ids": [layer["digest"]]},
    }
    manifest = {
        "schemaVersion": 2,
        "mediaType": OCI + "manifest.v1+json",
        "config": blob(layout, "config.v1+json", encode(config)),
        "layers": [layer],
    }
    return {**blob(layout, "manifest.v1+json", encode(manifest)), "platform": platform}


def build(repo, revision, layout):
    if not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("Pass a full API merge SHA")
    layout.mkdir(exist_ok=False)
    (layout / "blobs" / "sha256").mkdir(parents=True)
    (layout / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}')
    with tempfile.TemporaryDirectory() as work:
        checkout = Path(work) / "source"
        subprocess.run(
            ["git", "clone", "-q", "--no-checkout", "--no-hardlinks", repo, checkout],
            check=True,
        )
        subprocess.run(
            ["git", "-C", checkout, "checkout", "-q", "--detach", revision], check=True
        )
        containerfile = (checkout / "seaplane-api/Containerfile").read_text()
        match = re.search(r'org\.opencontainers\.image\.title="([^"]+)"', containerfile)
        if not match:
            raise ValueError("This example requires the API Containerfile title change")
        manifests = [
            image(layout, checkout, arch, revision, match[1])
            for arch in ("amd64", "arm64")
        ]
    index = {
        "schemaVersion": 2,
        "mediaType": OCI + "index.v1+json",
        "manifests": manifests,
    }
    descriptor = blob(layout, "index.v1+json", encode(index))
    descriptor["annotations"] = {"org.opencontainers.image.ref.name": revision}
    (layout / "index.json").write_bytes(
        encode({"schemaVersion": 2, "manifests": [descriptor]})
    )
    return {"revision": revision, "digest": descriptor["digest"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("api_checkout", type=Path)
    parser.add_argument("merge_sha")
    parser.add_argument(
        "layout", type=Path, help="New directory for the local OCI image"
    )
    args = parser.parse_args()
    pin = build(args.api_checkout.resolve(), args.merge_sha, args.layout.resolve())
    print(json.dumps(pin, indent=2))
