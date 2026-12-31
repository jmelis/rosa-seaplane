"""Small external merge worker for the disposable GitHub server only."""

import json
import ssl
from urllib.request import Request, urlopen

LABELS = {"lgtm", "approved"}


def github(method, path, **body):
    request = Request(
        "https://127.0.0.1:19001/api/v3/repos/demo/deploy/" + path,
        data=json.dumps(body).encode(),
        headers={
            "Authorization": "Bearer local-nudge",
            "Content-Type": "application/json",
        },
        method=method,
    )
    with urlopen(
        request, context=ssl.create_default_context(cafile="ca.pem"), timeout=15
    ) as result:
        return json.load(result)


class Tide:
    """Single writer. Never infer approval or check success from a PR label."""

    def __init__(self, git, api, policies):
        self.git, self.api, self.policies = git, api, policies
        self.holds = set()
        self.approvals = {}
        self.review = set()
        self.required = {}
        self.bases = {}

    def protect(self, target, contexts):
        self.required[target] = set(contexts)
        self.api(
            f"repos/{self.repo}/protection/{target}",
            {"requiredStatuses": list(contexts)},
            "PUT",
        )

    def publish(self, target, head):
        self.bases[target] = (head, self.git("rev-parse", target))
        self.api(f"repos/{self.repo}/branches/{target}-next", {"sha": head}, "PUT")

    def approve(self, target, head, dry):
        assert target in self.review
        assert self.git("rev-parse", target + "-next") == head
        decision = self.identity(target, head)
        assert decision[0] == dry
        if dry in self.approvals and self.approvals[dry] != decision:
            raise ValueError("One approval per source change")
        self.approvals[dry] = decision

    def identity(self, target, head):
        dry = json.loads(self.git("show", head + ":hydrator.metadata"))["drySha"]
        return dry, target, head, self.git("rev-parse", head + "^{tree}")

    def statuses(self, head):
        return {
            s["context"]: s.get("conclusion") or s["state"]
            for s in self.api(f"statuses?repo={self.repo}&sha={head}")
        }

    def candidate(self, target, head, force=False):
        if target in self.holds or target not in self.bases:
            return None
        branch = target + "-next"
        pr = next(
            (
                p
                for p in self.api("pulls")
                if p["state"] == "open"
                and p["target"] == target
                and p["source"] == branch
                and p["headSHA"] == head
            ),
            None,
        )
        if (
            not pr
            or pr["repo"] != "demo/deploy"
            or pr["author"] != "promoter-app[bot]"
            or pr["baseSHA"] != self.bases[target][1]
            or self.bases[target] != (head, self.git("rev-parse", target))
            or self.git("rev-parse", branch) != head
        ):
            return None
        dry, *_ = self.identity(target, head)
        current = json.loads(self.git("show", target + ":hydrator.metadata"))["drySha"]
        if self.git("merge-base", current, dry) != current or dry == current:
            raise ValueError("Forward-only sector")
        if force:
            return pr
        if target in self.review and self.approvals.get(dry) != self.identity(
            target, head
        ):
            return None
        if not LABELS.issubset(pr.get("labels") or []):
            return None
        proposed = self.policies().get(target, {}).get("proposed", {})
        checks = {s["key"]: s["phase"] for s in proposed.get("commitStatuses", [])}
        if (
            proposed.get("hydrated", {}).get("sha") != head
            or proposed.get("dry", {}).get("sha") != dry
        ):
            return None
        if checks != dict.fromkeys(self.required[target], "success"):
            return None
        live = self.statuses(head)
        if any(live.get(k) != "success" for k in checks):
            return None
        return pr

    def merge(self, target, head, force=False):
        pr = self.candidate(target, head, force)
        if not pr:
            return None
        if force:
            print("FORCE  emergency override for", target, head[:8])
            # Only in the isolated test SCM. Restore branch protection even on error.
            checks = self.required[target]
            try:
                self.protect(target, [])
                return self.submit(pr["number"], head)
            finally:
                self.protect(target, checks)
        return self.submit(pr["number"], head)

    @staticmethod
    def submit(number, head):
        result = github("PUT", f"pulls/{number}/merge", sha=head, merge_method="merge")
        assert result["merged"]
        return result["sha"]

    def nudge(self, source, branch, base, head, number):
        """Only merge an independently checked nudge on the current base."""
        current = next(p for p in self.api("pulls") if p["number"] == number)
        if (
            current["state"] != "open"
            or current["repo"] != "demo/deploy"
            or current["source"] != branch
            or current["target"] != source
            or current["baseSHA"] != base
            or current["headSHA"] != head
            or self.git("rev-parse", source) != base
            or self.git("rev-parse", branch) != head
            or not LABELS.issubset(current.get("labels") or [])
            or self.statuses(head).get("pin-verified") != "success"
        ):
            return None
        return self.submit(number, head)
