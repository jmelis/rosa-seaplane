"""Drive a disposable Promoter installation. Run via run.sh."""

import json
import subprocess
import sys
import time
from pathlib import Path
from urllib.request import Request, urlopen

import layout
import yaml
from nudge import PIN, api_tag, build
from pipeline import RC, pipeline
from signals import Monitor
from tide import Tide

HERE = Path(__file__).resolve().parent
REPO = Path("data/github/demo/deploy.git")
SOURCE = "gitops-poc-main"
NOTES = "refs/notes/hydrator.metadata"
ROUTE = {}


def run(*args, data=None):
    return subprocess.run(
        args, input=data, text=True, stdout=subprocess.PIPE, check=True, timeout=60
    ).stdout.strip()


def git(*args, data=None):
    return run("git", "--git-dir", REPO, *args, data=data)


def api(path, body=None, method=None):
    data = None if body is None else json.dumps(body).encode()
    with urlopen(
        Request("http://127.0.0.1:19000/api/" + path, data, method=method), timeout=10
    ) as response:
        return json.loads(response.read() or b"null")


def wait(description, condition):
    deadline = time.monotonic() + 150
    while time.monotonic() < deadline:
        result = condition()
        if result:
            return result
        time.sleep(0.25)
    raise TimeoutError(description)


def configure(dry):
    global TARGETS, INT, STAGE, FIRST, LAST, ROUTE
    ROUTE = layout.route_at(REPO, dry)
    TARGETS = tuple(ROUTE)
    INT, STAGE, FIRST, *_, LAST = TARGETS
    assert (INT, STAGE) == ("environment/integration/main", "environment/stage/main")
    tide.review.update(t for t, gates in ROUTE.items() if gates.get("approval"))


def blob(contents):
    return git("hash-object", "-w", "--stdin", data=contents)


def change(config, message, reset_pin=False):
    return layout.change(git, REPO, SOURCE, config, message, reset_pin)


def hydrate(dry, initial=False, only=None):
    """Compare complete runtime trees, excluding source identity from the diff."""
    if list(layout.route_at(REPO, dry).items()) != list(ROUTE.items()):
        raise ValueError("This lab run requires a fixed promotion policy")
    changed = {}
    metadata = json.dumps({"drySha": dry})
    for target in TARGETS:
        if only is not None and target not in only:
            continue
        proposal = target + "-next"
        payload, tree = layout.trees(git, REPO, dry, target)
        if not initial and not git(
            "diff",
            "--name-only",
            payload,
            proposal,
            "--",
            ".",
            ":(exclude)hydrator.metadata",
        ):
            sha = git("rev-parse", proposal)
        else:
            parents = []
            if not initial:
                active = git("rev-parse", target)
                pending = git("rev-parse", proposal)
                # Replacements descend from an outstanding PR head. Normal changes
                # descend from the last merge, which already includes that head.
                parent = (
                    active if git("merge-base", active, pending) == pending else pending
                )
                parents = ["-p", parent]
            sha = git("commit-tree", tree, *parents, "-m", f"{target} at {dry}")
            if initial:
                git("update-ref", f"refs/heads/{target}", sha)
                git("update-ref", f"refs/heads/{proposal}", sha)
            else:
                tide.publish(target, sha)
            changed[target] = sha
        git("notes", "--ref", NOTES, "add", "-f", "-m", metadata, sha)
    if not initial:
        receipts(
            [
                (
                    t,
                    h,
                    "policy",
                    "pending" if t in tide.review or t in tide.holds else "success",
                )
                for t, h in changed.items()
            ]
        )
    return changed


def status_object(target, sha, key, phase):
    label = target.replace("/", "-") + "-" + key
    return {
        "apiVersion": "promoter.argoproj.io/v1alpha1",
        "kind": "CommitStatus",
        "metadata": {
            "name": label,
            "labels": {"promoter.argoproj.io/commit-status": key},
        },
        "spec": {
            "gitRepositoryRef": {"name": "deploy"},
            "sha": sha,
            "name": key,
            "phase": phase,
            "description": label,
        },
    }


def receipts(rows):
    if rows:
        objects = [status_object(*row) for row in rows]
        run(
            "kubectl",
            "apply",
            "-f",
            "-",
            data=json.dumps({"apiVersion": "v1", "kind": "List", "items": objects}),
        )


def receipt(target, sha, key, phase):
    receipts([(target, sha, key, phase)])


def signals(target, sha, values):
    receipts([(target, sha, k, v) for k, v in values.items()])


def policies():
    data = json.loads(run("kubectl", "get", "changetransferpolicies", "-o", "json"))
    return {
        item["spec"]["activeBranch"]: item.get("status", {}) for item in data["items"]
    }


tide = Tide(git, api, policies)


def start(seed):
    active = hydrate(seed, initial=True)
    resources = list(yaml.safe_load_all((HERE / "strategy.yaml").read_text()))
    spec = next(
        item["spec"] for item in resources if item["kind"] == "PromotionStrategy"
    )
    spec["environments"] = []
    for target, policy in ROUTE.items():
        entry = {"branch": target, "autoMerge": False}
        if policy.get("e2e"):
            entry["activeCommitStatuses"] = [{"key": "e2e"}]
        spec["environments"].append(entry)
    strategy = yaml.safe_dump_all(resources)
    for t in TARGETS:
        tide.protect(t, ["policy", "ordered"])
    run("kubectl", "apply", "-f", "-", data=strategy)
    wait("baseline policies", lambda: len(policies()) == len(TARGETS))
    return active


def gates(target, phase):
    keys = ["argocd-health", "deployed", "soak", "prometheus"]
    if ROUTE[target].get("e2e"):
        keys.append("e2e")
    return dict.fromkeys(keys, phase)


def matches(state, sha, expected):
    return (
        state.get("hydrated", {}).get("sha") == sha
        and {e["key"]: e["phase"] for e in state.get("commitStatuses", [])} == expected
    )


def blocked(target, sha, key, expected, downstream, previous, reason):
    proposal = git("rev-parse", downstream + "-next")
    required = gates(target, "success")
    required[key] = expected
    if key in ("deployed", "argocd-health", "prometheus"):
        required["soak"] = "pending"
    if key == "deployed":
        required["argocd-health"] = "pending"

    def observed():
        states = policies()
        active = states.get(target, {}).get("active", {})
        proposed = states.get(downstream, {}).get("proposed", {})
        return (
            matches(active, sha, required)
            and matches(
                proposed,
                proposal,
                {
                    "ordered": "pending",
                    "policy": "pending" if downstream in tide.review else "success",
                },
            )
            and any(
                target in s.get("description", "")
                and "commit statuses" in s["description"]
                for s in proposed["commitStatuses"]
            )
            and any(
                p["target"] == downstream
                and p["state"] == "open"
                and p["headSHA"] == proposal
                for p in api("pulls")
            )
        )

    wait(f"{target} {key} {expected} blocking {downstream}", observed)
    # Allow another controller poll after the exact receipt has reconciled.
    time.sleep(3)
    assert observed() and git("rev-parse", downstream) == previous
    assert not tide.candidate(downstream, proposal)
    print(f"BLOCK  {reason} → {downstream} stayed put")

    for branch, status in sorted(policies().items()):
        checks = ", ".join(
            f"{e['key']}={e['phase']}"
            for e in status["active"].get("commitStatuses", [])
        )
        print(f"  {branch}  {status['active']['hydrated']['sha'][:8]}  {checks}")
    if "--step" in sys.argv:
        input("Press Enter to continue… ")
        assert observed() and git("rev-parse", downstream) == previous


def settled(active, dry):
    states = policies()
    for target, sha in active.items():
        state = states.get(target, {})
        if not matches(state.get("active", {}), sha, gates(target, "success")):
            return False
        if state.get("proposed", {}).get("note", {}).get("drySha") != dry:
            return False
    return True


def merged(target, proposal, dry, force=False):
    layout.verify(git, REPO, proposal, dry, target)
    if target in tide.review and dry not in tide.approvals and not force:
        from scenarios import decision

        wait(
            "approval is the last missing check",
            lambda: matches(
                policies()[target]["proposed"],
                proposal,
                {"ordered": "success", "policy": "pending"},
            ),
        )
        assert not tide.candidate(target, proposal)
        print(f"BLOCK  {target} needs approval on {proposal[:8]}")
        decision(sys.modules[__name__], target, proposal, dry)
    result = wait(
        f"Tide eligibility for {target} {proposal[:8]}",
        lambda: tide.merge(target, proposal, force),
    )

    def find():
        return next(
            (
                pr
                for pr in api("pulls")
                if pr["target"] == target
                and pr["headSHA"] == proposal
                and pr.get("mergedAt")
            ),
            None,
        )

    pr = wait(f"merge of {target} at {dry}", find)
    sha = git("rev-parse", target)
    assert sha == pr["mergeCommitSHA"] == result
    assert git("rev-parse", sha + "^{tree}") == git("rev-parse", proposal + "^{tree}")
    layout.verify(git, REPO, sha, dry, target)
    print(f"MERGE  local PR #{pr['number']} → {target} at {sha[:8]} (source {dry[:8]})")
    return sha


def render_nudge(head, pin, coupled):
    """Check the proposed wrapper with every sector's actual overlays before merge."""
    from pipeline import helm

    for target in TARGETS:
        tree = layout.trees(git, REPO, head, target)[0]
        root = Path("presubmit") / target
        root.mkdir(parents=True)
        layout.restore(REPO, tree, root, RC, "deploy")
        for region in layout.inventory(git, tree):
            overlay = root / "deploy" / region / "argocd-values-regional-cluster.yaml"
            assert "image" not in layout.api_values(git, tree, region)["app"]
            manifests = helm(
                root,
                RC,
                {"aws_region": region, "git_revision": head},
                overlay,
            )
            [deployment] = [
                d
                for d in yaml.safe_load_all(manifests)
                if d
                and d["kind"] == "Deployment"
                and d["metadata"]["name"] == "platform-api"
            ]
            pod = deployment["spec"]["template"]
            assert pod["spec"]["containers"][0][
                "image"
            ] == "example.invalid/rosa-seaplane-api:" + api_tag(pin)
            if coupled:
                assert (
                    pod["metadata"]["annotations"]["poc.example.invalid/coupled"]
                    == "true"
                )


def local_nudge(checkout):
    """Exercise the build, CI publisher, independent presubmit and external merger."""
    import konflux
    from tide import LABELS, github

    coupled = "--coupled" in sys.argv
    revision = konflux.checkout(checkout, coupled)
    print(f"BUILD  API merge {revision} for linux/amd64 and linux/arm64")
    oci = Path("oci").resolve()
    build(konflux.API, revision, oci)
    # The replay-only fixture must not override the real wrapper in this run.
    base = layout.commit(
        git, SOURCE, "Disable recorded fixture for live build", {PIN: None}
    )
    tide.protect(SOURCE, ["pin-verified"])
    with konflux.registry() as port:
        digest = konflux.publish(revision, port, oci)
        konflux.reject_job(REPO, base, port, "missing mirror")
        konflux.mirror(revision, digest, port)
        report = Path("push.json")
        signed = report.read_bytes()
        try:
            report.write_bytes(signed + b" ")
            konflux.reject_job(REPO, base, port, "tampered report")
        finally:
            report.write_bytes(signed)
        pin = konflux.job(REPO, base, port)
        assert pin["revision"] == revision and pin["digest"] == digest
        proposal = pin.pop("proposal")
        head, branch = proposal.pop("commit"), proposal["head"]
        assert proposal["base"] == SOURCE and branch == "ci/api-" + revision[:12]
        git("update-ref", "refs/heads/" + branch, head, "0" * 40)
        number = github("POST", "pulls", **proposal)["number"]
        print(f"NUDGE  CI opened local PR #{number} at {head[:8]}")
        changes = git("diff", "--no-renames", "--name-only", base, head).splitlines()
        for path in changes:
            print("  EDIT ", path)
        assert all(path.startswith(RC + "/") for path in changes)
        assert {RC + "/values.yaml", RC + "/Chart.sources.yaml"} <= set(changes)
        if coupled:
            assert {
                RC + "/Chart.yaml",
                RC + "/Chart.lock",
                RC + "/Chart.sources.sha256",
            } <= set(changes)
            assert len([p for p in changes if p.endswith(".tgz")]) == 2

        # A PR with an unrelated extra change must never receive pin-verified.
        git("read-tree", head)
        git(
            "update-index", "--add", "--cacheinfo", f"100644,{blob('unexpected')},extra"
        )
        bad = git(
            "commit-tree", git("write-tree"), "-p", base, "-m", "Negative control"
        )
        konflux.reject_job(REPO, base, port, "unrelated PR edit", bad)
        github("POST", f"issues/{number}/labels", labels=sorted(LABELS))
        assert not tide.nudge(SOURCE, branch, base, head, number)
        print("BLOCK  labels without pin-verified")
        assert konflux.job(REPO, base, port, head) == pin
        render_nudge(head, pin, coupled)
        github("POST", f"statuses/{head}", context="pin-verified", state="success")
        merged_sha = tide.nudge(SOURCE, branch, base, head, number)
        assert git("rev-parse", SOURCE) == merged_sha
        assert git("rev-parse", merged_sha + "^{tree}") == pin["tree"]
        assert konflux.job(REPO, merged_sha, port)["unchanged"]
        print("PASS   pin-verified, rendered API, simulated Tide and duplicate event")
    return merged_sha, pin


def api_wave(dry, started=None, pin=None):
    seed = git("rev-parse", dry + "^1")
    replay = pin is None
    if replay:
        assert git("diff", "--name-only", seed, dry) == PIN
        pin = json.loads(git("show", f"{dry}:{PIN}"))
    tag = api_tag(pin)
    print(f"API    {tag}")
    print(f"NUDGE  Seaplane merge {dry}")
    active = promote(seed, dry, started)
    for target, sha in active.items():
        before = layout.trees(git, REPO, seed, target)[0]
        if not replay:
            assert not git(
                "diff",
                "--name-only",
                before,
                sha,
                "--",
                ".",
                ":(exclude)hydrator.metadata",
                ":(exclude)" + RC,
            )
            wrapper = yaml.safe_load(git("show", f"{sha}:{RC}/values.yaml"))
            assert wrapper["seaplane-api"]["app"]["image"]["tag"] == tag
            assert git("rev-parse", f"{sha}:{RC}") == git(
                "rev-parse", f"{layout.runtime(git, dry)}:{RC}"
            )
            continue
        for region in layout.inventory(git, sha):
            values = layout.api_values(git, sha, region)
            assert values["app"]["image"]["tag"] == tag
            paths = git(
                "diff", "--name-only", before, sha, "--", f"deploy/{region}"
            ).splitlines()
            assert paths == [f"deploy/{region}/argocd-values-regional-cluster.yaml"], (
                paths
            )
    assert_order(TARGETS)
    print("PASS   one API digest through four sectors. All MC images unchanged.")


def assert_order(expected):
    prs = [p for p in api("pulls") if p["target"] != SOURCE]
    assert all(p.get("mergedAt") for p in prs)
    assert [pr["target"] for pr in sorted(prs, key=lambda p: p["mergedAt"])] == list(
        expected
    )


def replay_versions():
    """Replay the original fixture changes, excluding its later deletion."""
    fixture = "poc/gitops/fixture.json"
    commits = git(
        "log",
        "--format=%H",
        "--diff-filter=AM",
        "--first-parent",
        "-3",
        SOURCE,
        "--",
        fixture,
    ).splitlines()
    history = [
        json.loads(git("show", f"{commit}:{fixture}")) for commit in reversed(commits)
    ]
    versions = [
        (v["defaults"]["chart"], v["environments"]["stage"]["values"]["replicas"])
        for v in history
    ]
    assert len(versions) == 3, "Replay requires a full clone"
    return versions


def main():
    if not __debug__:
        raise RuntimeError("Enable Python assertions for the simulation")
    cluster = sys.argv[1]
    if run("kubectl", "config", "current-context") != "kind-" + cluster:
        raise RuntimeError("Expected the disposable kind cluster")
    if Path(api("info")["dataDir"]).resolve() != Path("data").resolve():
        raise RuntimeError("Unexpected SCM server")
    api(
        "github/apps",
        {
            "appID": 1,
            "publicKeyPEM": Path("public.pem").read_text(),
            "installations": [{"account": "demo", "id": 2}],
        },
    )
    repo = api(
        "repos",
        {
            "provider": "github",
            "owner": "demo",
            "name": "deploy",
            "defaultBranch": SOURCE,
        },
    )
    tide.repo = repo["id"]
    git(
        "fetch",
        "--quiet",
        "--no-tags",
        str(HERE.parents[1]),
        f"HEAD:refs/heads/{SOURCE}",
    )
    base = git("rev-parse", SOURCE)
    print(f"Source branch {SOURCE} starts at {base}")
    if git("ls-tree", "--name-only", base, "--", "deploy"):
        raise ValueError("The source branch must not contain deploy/")
    configure(base)
    print("ROUTE ", " → ".join(TARGETS))
    if any(mode in sys.argv for mode in ("--suite", "--scale", "--busy", "--overlap")):
        import scenarios

        return scenarios.execute(sys.modules[__name__], base)
    if "--from-api" in sys.argv:
        started = time.monotonic()
        dry, pin = local_nudge(Path(sys.argv[sys.argv.index("--from-api") + 1]))
        return api_wave(dry, started, pin)
    if "--api" in sys.argv:
        pin = git("show", base + ":" + PIN) + "\n"
        layout.commit(git, SOURCE, "Before recorded nudge", {PIN: None})
        return api_wave(
            layout.commit(git, SOURCE, "Replay recorded digest", {PIN: pin})
        )
    cfg = layout.load(REPO, base)
    layout.seed(cfg)
    versions = replay_versions() if "--replay" in sys.argv else [(1, 2), (2, 2), (2, 3)]

    def revision(index, title):
        version, count = versions[index]
        layout.image(cfg, f"v{version}")
        layout.replicas(cfg, layout.STAGE, count)
        layout.app(cfg, layout.GLOBAL)["serviceAccount"] = {
            "annotations": {"poc.example.invalid/chart": f"demo-v{version}"}
        }
        return change(cfg, title, reset_pin=True)

    seed = revision(0, "Seed the local baseline")
    dry = revision(1, "Update the image and its chart together")
    active = promote(seed, dry)
    dry = revision(2, "Change only the stage replica count")
    proposed = hydrate(dry)
    assert set(proposed) == {STAGE}
    previous = active[STAGE]
    active[STAGE] = merged(STAGE, proposed[STAGE], dry)
    assert previous != active[STAGE]
    state = pipeline(git, REPO, active[STAGE], previous)
    receipt(STAGE, active[STAGE], "deployed", state)
    qualify(STAGE, active[STAGE])
    wait("all notes updated and stage healthy", lambda: settled(active, dry))
    assert {t: git("rev-parse", t) for t in TARGETS} == active
    assert_order([*TARGETS, STAGE])
    print("PASS   four sectors in order, then stage alone. Five local promotion PRs.")


def measure(target, sha, ready=True, health="Healthy", alert=False):
    samples = {
        f"{reg}/{role}": True
        for reg, info in layout.inventory(git, sha).items()
        for role in ["rc", *info["management_clusters"]]
    }
    monitor = Monitor(frozenset(samples), minutes=ROUTE[target]["soakMinutes"])
    if alert:
        samples[next(iter(samples))] = False
    for minute in range(monitor.minutes + 1):
        result = monitor.observe(sha, minute, ready, health, samples)
    return result


def qualify(target, sha):
    values = measure(target, sha)
    if ROUTE[target].get("e2e"):
        values["e2e"] = "success"
    signals(target, sha, values)


def promote(seed, dry, started=None):
    old = start(seed)
    if "--approval" in sys.argv:
        if tide.review - {STAGE}:
            raise ValueError("The route already has an approval gate outside stage")
        tide.review.add(STAGE)
    proposed = hydrate(dry)
    assert set(proposed) == set(TARGETS)
    active = {}
    for target in TARGETS:
        sha = active[target] = merged(target, proposed[target], dry)
        health = "Degraded" if target == STAGE else "Healthy"
        failed = "eu-west-1/mc02" if target == FIRST else None
        state = pipeline(git, REPO, sha, old[target], failed, health)
        signals(
            target,
            sha,
            {"deployed": state, **measure(target, sha, state == "success", health)},
        )
        if target == INT:
            if started is not None:
                wait(
                    "simulated integration readiness",
                    lambda sha=sha: matches(
                        policies()[INT]["active"],
                        sha,
                        {**gates(INT, "success"), "e2e": "pending"},
                    ),
                )
                elapsed = time.monotonic() - started
                print(
                    f"TIMING {elapsed:.1f}s from API input to simulated integration readiness (local run only)"
                )
                assert elapsed < 210 * 60
            blocked(
                INT, sha, "e2e", "pending", STAGE, old[STAGE], "missing integration e2e"
            )
            receipt(INT, old[INT], "e2e", "success")
            wait(
                "old e2e received",
                lambda: tide.statuses(old[INT]).get("e2e") == "success",
            )
            blocked(
                INT,
                sha,
                "e2e",
                "pending",
                STAGE,
                old[STAGE],
                "green e2e on the old SHA",
            )
            receipt(INT, sha, "e2e", "failure")
            blocked(
                INT, sha, "e2e", "failure", STAGE, old[STAGE], "failed integration e2e"
            )
            receipt(INT, sha, "e2e", "success")
        elif target == STAGE:
            receipt(STAGE, sha, "e2e", "success")
            blocked(
                STAGE,
                sha,
                "argocd-health",
                "failure",
                FIRST,
                old[FIRST],
                "failed stage health",
            )
            assert pipeline(git, REPO, sha, old[target]) == "success"
            signals(STAGE, sha, measure(STAGE, sha, alert=True))
            blocked(
                STAGE,
                sha,
                "prometheus",
                "failure",
                FIRST,
                old[FIRST],
                "synthetic Prometheus alert",
            )
            signals(STAGE, sha, measure(STAGE, sha))
        elif target == FIRST:
            blocked(
                FIRST,
                sha,
                "deployed",
                "pending",
                LAST,
                old[LAST],
                "one MC failed Terraform",
            )
            assert pipeline(git, REPO, sha, old[FIRST]) == "success"
            signals(FIRST, sha, {"deployed": "success", **measure(FIRST, sha)})
    wait("all active revisions healthy", lambda: settled(active, dry))
    return active


if __name__ == "__main__":
    main()
