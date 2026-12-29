"""Drive a disposable Promoter installation. Run via run.sh."""

import json
import subprocess
import sys
import time
from functools import lru_cache
from pathlib import Path
from urllib.request import Request, urlopen

from nudge import PIN, api_tag, build
from pipeline import MC, RC, pipeline
from signals import Monitor
from tide import Tide

HERE = Path(__file__).resolve().parent
REPO = Path("data/github/demo/deploy.git")
SOURCE = "gitops-poc-main"
FIXTURE = "poc/gitops/fixture.json"
NOTES = "refs/notes/hydrator.metadata"
INT, STAGE, FIRST, LAST = TARGETS = (
    "environment/integration/s1",
    "environment/stage/s1",
    "environment/production/s1",
    "environment/production/s2",
)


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


def render(config):
    """Merge flat fixture values from least to most specific."""
    snapshots = {}
    for env, environment in config["environments"].items():
        for name, sector in environment["sectors"].items():
            branch = f"environment/{env}/{name}"
            regions = {}
            for region, entry in sector["regions"].items():
                values = config["defaults"].copy()
                for layer in (environment, sector, entry):
                    overrides = layer.get("values", {})
                    if {"image", "apiImage", "zoa", "chart"}.intersection(overrides):
                        raise ValueError(
                            f"Pins must be global. Check {branch} {region}"
                        )
                    values.update(overrides)
                regions[region] = {"values": values, "mcs": entry["mcs"]}
            snapshots[branch] = {"sector": branch, "regions": regions}
    return snapshots


def blob(contents):
    return git("hash-object", "-w", "--stdin", data=contents)


def change(config, message):
    """Make a descendant of the checked-out fork commit in the test repo only."""
    parent = git("rev-parse", SOURCE)
    git("read-tree", parent)
    git("update-index", "--index-info", data=f"0 {'0' * 40}\t{PIN}\n")
    content = blob(json.dumps(config, indent=2) + "\n")
    git("update-index", "--add", "--cacheinfo", f"100644,{content},{FIXTURE}")
    dry = git("commit-tree", git("write-tree"), "-p", parent, "-m", message)
    git("update-ref", f"refs/heads/{SOURCE}", dry, parent)
    return dry


@lru_cache(maxsize=256)
def snapshots_at(dry):
    config = json.loads(git("show", f"{dry}:{FIXTURE}"))
    if git("ls-tree", "--name-only", dry, "--", PIN):
        config["defaults"]["apiImage"] = api_tag(
            json.loads(git("show", f"{dry}:{PIN}"))
        )
    # Compare deployable definitions too. Exclude docs and tests from each tree.
    paths = [RC, MC, "terraform", "poc/gitops/prerequisites.tf", "config/templates"]
    entries = git("ls-tree", "-r", dry, "--", *paths).splitlines()

    def fingerprint(roots):
        import hashlib

        chosen = []
        for entry in entries:
            path = entry.split("\t", 1)[1]
            if (
                path.startswith(roots)
                and not path.endswith((".md", ".tftest.hcl"))
                and "/tests/" not in path
            ):
                chosen.append(entry)
        return hashlib.sha256("\n".join(chosen).encode()).hexdigest()

    definitions = {
        "terraform": fingerprint(("terraform/", "poc/gitops/prerequisites.tf")),
        "charts": fingerprint((RC, MC, "config/templates/")),
    }
    snapshots = render(config)
    for snapshot in snapshots.values():
        snapshot["definitions"] = definitions
    return snapshots


def hydrate(dry, initial=False, only=None):
    """Publish proposals to the test SCM. Only seeding writes active refs directly."""
    snapshots = snapshots_at(dry)
    assert set(snapshots) == set(TARGETS)
    changed = {}
    metadata = json.dumps({"drySha": dry})
    for target, snapshot in snapshots.items():
        if only is not None and target not in only:
            continue
        proposal = target + "-next"
        content = json.dumps(snapshot, sort_keys=True, indent=2)
        if not initial and git("show", proposal + ":sector.json") == content:
            sha = git("rev-parse", proposal)
        else:
            tree = git(
                "mktree",
                data=(
                    f"100644 blob {blob(metadata)}\thydrator.metadata\n"
                    f"100644 blob {blob(content)}\tsector.json\n"
                ),
            )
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
    strategy = (HERE / "strategy.yaml").read_text()
    if len(TARGETS) > 4:
        extra = "".join(
            f"    - branch: {t}\n      autoMerge: false\n" for t in TARGETS[4:]
        )
        strategy = strategy.replace(
            "---\napiVersion: promoter.argoproj.io/v1alpha1\nkind: ArgoCDCommitStatus",
            extra
            + "---\napiVersion: promoter.argoproj.io/v1alpha1\nkind: ArgoCDCommitStatus",
        )
    for t in TARGETS:
        tide.protect(t, ["policy", "ordered"])
    run("kubectl", "apply", "-f", "-", data=strategy)
    wait("baseline policies", lambda: len(policies()) == len(TARGETS))
    return active


def gates(target, phase):
    keys = ["argocd-health", "deployed", "soak", "prometheus"]
    if target in (INT, STAGE):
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
    assert json.loads(git("show", proposal + ":hydrator.metadata")) == {"drySha": dry}
    assert (
        json.loads(git("show", proposal + ":sector.json")) == snapshots_at(dry)[target]
    )
    assert git("ls-tree", "--name-only", proposal).splitlines() == [
        "hydrator.metadata",
        "sector.json",
    ]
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
    assert json.loads(git("show", sha + ":hydrator.metadata"))["drySha"] == dry
    assert git("ls-tree", "--name-only", sha).splitlines() == [
        "hydrator.metadata",
        "sector.json",
    ]
    assert json.loads(git("show", sha + ":sector.json")) == snapshots_at(dry)[target]
    print(f"MERGE  local PR #{pr['number']} → {target} at {sha[:8]} (source {dry[:8]})")
    return sha


def local_nudge(checkout, base):
    """Simulate a post-merge Konflux build and automated nudge in the test SCM."""
    revision = run(
        "git",
        "-C",
        checkout,
        "rev-parse",
        "--verify",
        f"refs/heads/{SOURCE}^{{commit}}",
    )
    if (
        len(
            run("git", "-C", checkout, "rev-list", "--parents", "-n1", revision).split()
        )
        != 3
    ):
        raise ValueError(f"Expected an API merge commit at {SOURCE}")
    print(f"BUILD  API merge {revision} for linux/amd64 and linux/arm64")
    pin = build(checkout, revision, Path("oci").resolve())
    # Replaying the same input starts just before the recorded nudge.
    if git("ls-tree", "--name-only", base, "--", PIN):
        recorded = git("rev-list", "--first-parent", "-1", base, "--", PIN)
        previous = json.loads(git("show", f"{recorded}:{PIN}"))
        if revision == previous["revision"]:
            # Restore just the old pin. Later harness/config commits must survive.
            git("read-tree", base)
            previous_base = recorded + "^1"
            if git("ls-tree", "--name-only", previous_base, "--", PIN):
                old = git("rev-parse", previous_base + ":" + PIN)
                git("update-index", "--cacheinfo", f"100644,{old},{PIN}")
            else:
                git("update-index", "--index-info", data=f"0 {'0' * 40}\t{PIN}\n")
            base = git(
                "commit-tree",
                git("write-tree"),
                "-p",
                base,
                "-m",
                "Replay previous pin",
            )
            git("update-ref", "refs/heads/" + SOURCE, base)
        else:
            run(
                "git",
                "-C",
                checkout,
                "merge-base",
                "--is-ancestor",
                previous["revision"],
                revision,
            )
    git("read-tree", base)
    contents = blob(json.dumps(pin, indent=2) + "\n")
    git("update-index", "--add", "--cacheinfo", f"100644,{contents},{PIN}")
    branch = "konflux/api-" + revision[:12]
    head = git(
        "commit-tree", git("write-tree"), "-p", base, "-m", f"Nudge API to {revision}"
    )
    git("update-ref", "refs/heads/" + branch, head)
    assert git("diff", "--name-only", base, head) == PIN
    assert json.loads(git("show", head + ":" + PIN)) == pin
    merged_sha = tide.nudge(SOURCE, branch, base, head, f"Nudge API to {api_tag(pin)}")
    assert git("rev-parse", SOURCE) == merged_sha
    print("NUDGE  simulated Tide merged the verified digest")
    return merged_sha


def api_wave(dry, started=None):
    seed = git("rev-parse", dry + "^1")
    assert git("diff", "--name-only", seed, dry) == PIN
    pin = json.loads(git("show", f"{dry}:{PIN}"))
    tag = api_tag(pin)
    print(f"API    {tag}")
    print(f"NUDGE  Seaplane merge {dry}")
    before = snapshots_at(seed)
    after = snapshots_at(dry)
    for target, snapshot in after.items():
        for region, entry in snapshot["regions"].items():
            old = before[target]["regions"][region]["values"].copy()
            assert old.get("apiImage") != tag
            assert entry["values"] == {**old, "apiImage": tag}
    promote(seed, dry, started)
    assert_order(TARGETS)
    print("PASS   one API digest through four sectors. All MC images unchanged.")


def assert_order(expected):
    prs = [p for p in api("pulls") if p["target"] != SOURCE]
    assert all(p.get("mergedAt") for p in prs)
    assert [pr["target"] for pr in sorted(prs, key=lambda p: p["mergedAt"])] == list(
        expected
    )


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
    if any(mode in sys.argv for mode in ("--suite", "--scale", "--busy", "--overlap")):
        import scenarios

        return scenarios.execute(sys.modules[__name__], base)
    if "--from-api" in sys.argv:
        started = time.monotonic()
        dry = local_nudge(Path(sys.argv[sys.argv.index("--from-api") + 1]), base)
        return api_wave(dry, started)
    if "--api" in sys.argv:
        recorded = git("rev-list", "--first-parent", "-1", base, "--", PIN)
        if not recorded:
            raise ValueError("No API nudge recorded on this branch")
        return api_wave(recorded)
    replay = "--replay" in sys.argv[2:]
    if replay:
        revisions = git(
            "rev-list", "--first-parent", "-3", SOURCE, "--", FIXTURE
        ).splitlines()
        if len(revisions) != 3:
            raise RuntimeError(
                "Replay requires the three fixture commits. Use a full clone."
            )
        stage, coupled, seed = revisions
        config = json.loads(git("show", seed + ":" + FIXTURE))
    else:
        config = json.loads((HERE / "fixture.json").read_text())
        seed = change(config, "Seed the local baseline")

    config["defaults"]["chart"] += 1
    config["defaults"]["image"] = "v" + str(config["defaults"]["chart"])
    dry = (
        coupled if replay else change(config, "Update the image and its chart together")
    )
    assert json.loads(git("show", dry + ":" + FIXTURE)) == config
    active = promote(seed, dry)
    config["environments"]["stage"]["values"]["replicas"] += 1
    dry = stage if replay else change(config, "Change only the stage replica count")
    assert json.loads(git("show", dry + ":" + FIXTURE)) == config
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
    snapshot = json.loads(git("show", sha + ":sector.json"))
    assert snapshot["sector"] == target
    samples = {
        f"{reg}/{role}": True
        for reg, info in snapshot["regions"].items()
        for role in ["rc", *(f"mc-{n + 1}" for n in range(info["mcs"]))]
    }
    monitor = Monitor(frozenset(samples))
    if alert:
        samples[next(iter(samples))] = False
    for minute in range(monitor.minutes + 1):
        result = monitor.observe(sha, minute, ready, health, samples)
    return result


def qualify(target, sha):
    values = measure(target, sha)
    if target in (INT, STAGE):
        values["e2e"] = "success"
    signals(target, sha, values)


def promote(seed, dry, started=None):
    old = start(seed)
    if "--approval" in sys.argv:
        tide.review.add(STAGE)
    proposed = hydrate(dry)
    assert set(proposed) == set(TARGETS)
    active = {}
    for target in TARGETS:
        if target in tide.review:
            from scenarios import decision

            head = proposed[target]
            wait(
                "approval is the last missing check",
                lambda t=target, h=head: matches(
                    policies()[t]["proposed"],
                    h,
                    {"ordered": "success", "policy": "pending"},
                ),
            )
            assert not tide.candidate(target, head)
            print("BLOCK  integration passed, stage needs approval on", head[:8])
            decision(sys.modules[__name__], target, head, dry)
        sha = active[target] = merged(target, proposed[target], dry)
        health = "Degraded" if target == STAGE else "Healthy"
        failed = "eu-west-1/mc-2" if target == FIRST else None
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
