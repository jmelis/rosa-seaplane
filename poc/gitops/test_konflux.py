"""Offline checks for trusted push inputs. Real registry and Git tests use --from-api."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ci"))
import konflux_nudge as ci

REV = "a" * 40
DIGEST = "sha256:" + "b" * 64


def push():
    image = f"{ci.IMAGE}:{REV}"
    return {
        "apiVersion": "tekton.dev/v1",
        "kind": "PipelineRun",
        "metadata": {
            "namespace": "rosa-tenant",
            "labels": {
                "appstudio.openshift.io/component": ci.COMPONENT,
                "pipelines.appstudio.openshift.io/type": "build",
                "pipelinesascode.tekton.dev/event-type": "push",
            },
            "annotations": {
                "build.appstudio.redhat.com/target_branch": "main",
                "build.appstudio.redhat.com/commit_sha": REV,
            },
        },
        "spec": {
            "params": [
                {"name": "git-url", "value": ci.REPOSITORY},
                {"name": "revision", "value": REV},
                {"name": "output-image", "value": image},
            ]
        },
        "status": {
            "conditions": [{"type": "Succeeded", "status": "True"}],
            "completionTime": "2026-01-01T00:00:00Z",
            "results": [
                {"name": "CHAINS-GIT_URL", "value": ci.REPOSITORY},
                {"name": "CHAINS-GIT_COMMIT", "value": REV},
                {"name": "IMAGE_URL", "value": image},
                {"name": "IMAGE_DIGEST", "value": DIGEST},
            ],
        },
    }


class PushTest(unittest.TestCase):
    def test_require_successful_push(self):
        self.assertEqual(ci.read_push(push()), (REV, DIGEST))
        with self.assertRaises(ValueError):
            ci.read_push(push(), lab=True)
        for path, replacement in [
            (("status", "conditions", 0, "status"), "False"),
            (("status", "completionTime"), ""),
            (
                ("metadata", "labels", "pipelinesascode.tekton.dev/event-type"),
                "pull_request",
            ),
            (
                ("metadata", "annotations", "build.appstudio.redhat.com/target_branch"),
                "feature",
            ),
            (
                ("metadata", "labels", "appstudio.openshift.io/component"),
                "rosa-seaplane-operator",
            ),
            (("spec", "params", 1, "value"), "c" * 40),
            (("status", "results", 0, "value"), "https://example.invalid/component"),
            (("status", "results", 1, "value"), "d" * 40),
            (("status", "results", 2, "value"), "example.invalid/image:latest"),
            (("status", "results", 3, "value"), "sha256:abc"),
        ]:
            with self.subTest(path=path):
                data = push()
                target = data
                for field in path[:-1]:
                    target = target[field]
                target[path[-1]] = replacement
                with self.assertRaises(ValueError):
                    ci.read_push(data)

    def test_missing_or_duplicate_results(self):
        data = push()
        results = data["status"]["results"]
        results.append(results[0])
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            ci.read_push(data)
        del results[-2:]
        with self.assertRaises(KeyError):
            ci.read_push(data)

    def test_refuse_registry_digest_mismatch_and_incomplete_index(self):
        with patch.object(ci, "command", return_value=b'{"manifests":[]}') as fetch:
            with self.assertRaisesRegex(ValueError, "signed digest"):
                ci.verify_registry(ci.IMAGE, REV, DIGEST)
            import hashlib

            digest = "sha256:" + hashlib.sha256(fetch.return_value).hexdigest()
            with self.assertRaisesRegex(ValueError, "both Linux"):
                ci.verify_registry(ci.IMAGE, REV, digest)
