"""Offline gate regressions. Use python3 -m unittest from poc/gitops."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import layout
import simulate
from scenarios import decision
from signals import Monitor
from tide import Tide


class RenderTest(unittest.TestCase):
    def test_replay_skips_retired_fixture(self):
        fixture = "poc/gitops/fixture.json"
        identity = {
            "GIT_AUTHOR_NAME": "Lab",
            "GIT_AUTHOR_EMAIL": "lab@example.invalid",
            "GIT_COMMITTER_NAME": "Lab",
            "GIT_COMMITTER_EMAIL": "lab@example.invalid",
        }
        with (
            tempfile.TemporaryDirectory() as work,
            patch.dict(os.environ, identity),
            patch.object(simulate, "REPO", Path(work) / "lab.git"),
        ):
            simulate.run("git", "init", "--quiet", "--bare", simulate.REPO)
            git = simulate.git
            ref = "refs/heads/" + simulate.SOURCE
            git(
                "update-ref",
                ref,
                git("commit-tree", git("mktree", data=""), "-m", "Seed"),
            )
            expected = [(1, 2), (2, 2), (2, 3)]
            for version, count in expected:
                config = {
                    "defaults": {"chart": version},
                    "environments": {"stage": {"values": {"replicas": count}}},
                }
                layout.commit(
                    git,
                    simulate.SOURCE,
                    "Historical change",
                    {fixture: json.dumps(config)},
                )
            layout.commit(
                git, simulate.SOURCE, "Switch to sector directories", {fixture: None}
            )
            self.assertEqual(simulate.replay_versions(), expected)

    def test_scoped_pins_rejected(self):
        for name in (
            "production/defaults.yaml",
            "production/s2/defaults.yaml",
            "production/s2/us-east-1.yaml",
        ):
            for value in (
                {"platform_image": "v1"},
                {"regional_cluster": {"zoa_lambda_image_tag": "v2"}},
                {
                    "applications": {
                        "regional-cluster": {
                            "seaplane-api": {"app": {"image": {"tag": "alternate"}}}
                        }
                    }
                },
            ):
                with self.subTest(key=name), self.assertRaises(ValueError):
                    layout.render.check_sector_pins({name: value})


class SoakTest(unittest.TestCase):
    def setUp(self):
        self.monitor = Monitor(frozenset({"rc", "mc"}), minutes=3)

    def sample(self, minute, revision="A", samples=None, health="Healthy", ready=True):
        if samples is None:
            samples = {"rc": True, "mc": True}
        return self.monitor.observe(revision, minute, ready, health, samples)

    def test_partial_or_stale_coverage(self):
        self.sample(0)
        self.sample(1)
        incomplete = self.sample(2, samples={"rc": True})
        self.assertEqual(incomplete, {"prometheus": "pending", "soak": "pending"})
        self.assertEqual(self.sample(3)["soak"], "pending")
        self.assertEqual(self.sample(7)["soak"], "pending")
        self.assertEqual(self.monitor.start, 7)
        self.assertEqual(
            self.sample(8, samples={"rc": True, "other": True})["soak"], "pending"
        )
        self.assertIsNone(self.monitor.start)

    def test_replacement_and_failure(self):
        for minute in range(3):
            self.assertEqual(self.sample(minute)["soak"], "pending")
        self.assertEqual(self.sample(3, "B")["soak"], "pending")
        self.assertEqual(self.monitor.start, 3)
        self.assertEqual(
            self.sample(4, "B", samples={"rc": False, "mc": True})["prometheus"],
            "failure",
        )
        self.assertIsNone(self.monitor.start)
        self.sample(5, "B", ready=False)
        self.sample(6, "B", health="Degraded")
        self.assertIsNone(self.monitor.start)
        for minute in range(7, 10):
            self.assertEqual(self.sample(minute, "B")["soak"], "pending")
        self.assertEqual(self.sample(10, "B")["soak"], "success")
        with self.assertRaises(ValueError):
            self.sample(9, "B")


class MergeTest(unittest.TestCase):
    def setUp(self):
        self.target = "environment/stage/main"
        self.ref = {self.target: "base", self.target + "-next": "P", "P^{tree}": "tree"}
        self.pr = {
            "target": self.target,
            "source": self.target + "-next",
            "state": "open",
            "number": 1,
            "repo": "demo/deploy",
            "author": "promoter-app[bot]",
            "baseSHA": "base",
            "headSHA": "P",
            "labels": ["lgtm", "approved"],
        }
        self.proposed = {
            "dry": {"sha": "D"},
            "hydrated": {"sha": "P"},
            "commitStatuses": [
                {"key": k, "phase": "success"} for k in ("ordered", "policy")
            ],
        }
        self.checks = [
            {"context": k, "state": "completed", "conclusion": "success"}
            for k in ("ordered", "policy")
        ]
        self.old = "older"
        self.t = Tide(
            self.git, self.api, lambda: {self.target: {"proposed": self.proposed}}
        )
        self.t.repo = 123
        self.t.bases[self.target] = ("P", "base")
        self.t.protect(self.target, ["ordered", "policy"])

    def git(self, cmd, *args):
        if cmd == "show":
            return json.dumps({"drySha": "D" if args[0].startswith("P:") else "prior"})
        if cmd == "merge-base":
            return "prior" if self.old == "older" else "D"
        return self.ref[args[0]]

    def api(self, path, body=None, method=None):
        if path == "pulls":
            return [self.pr]
        if path == "statuses?repo=123&sha=P":
            return self.checks
        self.assertEqual(method, "PUT")
        self.protected = set(body["requiredStatuses"])

    def eligible(self):
        return self.t.candidate(self.target, "P")

    def test_stale_labels_head_checks_and_base(self):
        self.assertTrue(self.eligible())
        self.pr["labels"].remove("approved")
        self.assertFalse(self.eligible())
        self.pr["labels"].append("approved")
        self.checks.append({"context": "ordered", "state": "in_progress"})
        self.assertFalse(self.eligible())
        self.checks.pop()
        self.ref[self.target + "-next"] = "replacement"
        self.assertFalse(self.eligible())
        self.ref[self.target + "-next"] = "P"
        self.ref[self.target] = "moved"
        self.assertFalse(self.eligible())
        self.ref[self.target] = "base"
        self.proposed["hydrated"]["sha"] = "previous"
        self.assertFalse(self.eligible())
        self.proposed["hydrated"]["sha"] = "P"
        self.pr["author"] = "someone-else"
        self.assertFalse(self.eligible())

    def test_approval_is_specific_and_limited(self):
        self.t.review.add(self.target)
        self.assertFalse(self.eligible())
        with (
            patch("sys.argv", ["demo", "--step"]),
            patch(
                "builtins.input", side_effect=["", "approve wrong", "approve P"]
            ) as prompt,
        ):
            decision(
                SimpleNamespace(tide=self.t, receipt=lambda *_: None),
                self.target,
                "P",
                "D",
            )
            self.assertEqual(prompt.call_count, 3)
        self.assertTrue(self.eligible())
        self.ref["P^{tree}"] = "other"
        self.assertFalse(self.eligible())
        with self.assertRaises(ValueError):
            self.t.approve(self.target, "P", "D")

    def test_emergency_still_checks_ancestry_and_restores_protection(self):
        self.t.holds.add(self.target)
        self.assertFalse(self.t.merge(self.target, "P", True))
        self.t.holds.clear()
        with (
            patch.object(
                self.t, "submit", side_effect=RuntimeError("test merge refused")
            ),
            self.assertRaises(RuntimeError),
        ):
            self.t.merge(self.target, "P", True)
        self.assertEqual(self.protected, {"ordered", "policy"})
        self.old = "newer"
        with self.assertRaises(ValueError):
            self.t.merge(self.target, "P", True)
