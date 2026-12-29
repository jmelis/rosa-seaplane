"""Drive a disposable Promoter installation. Run via run.sh."""

import json
import subprocess
import sys
import time
from pathlib import Path
from urllib.request import urlopen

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


def api(path, body=None):
    data = None if body is None else json.dumps(body).encode()
    with urlopen("http://127.0.0.1:19000/api/" + path, data, timeout=5) as response:
        return json.loads(response.read() or b"null")


def wait(description, condition):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        result = condition()
        if result:
            return result
        time.sleep(0.5)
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
                    values.update(layer.get("values", {}))
                regions[region] = {"values": values, "mcs": entry["mcs"]}
            snapshots[branch] = {"sector": branch, "regions": regions}
    return snapshots


def blob(contents):
    return git("hash-object", "-w", "--stdin", data=contents)


def change(config, message):
    """Make a descendant of the checked-out fork commit in the test repo only."""
    parent = git("rev-parse", SOURCE)
    git("read-tree", parent)
    content = blob(json.dumps(config, indent=2) + "\n")
    git("update-index", "--add", "--cacheinfo", f"100644,{content},{FIXTURE}")
    dry = git("commit-tree", git("write-tree"), "-p", parent, "-m", message)
    git("update-ref", f"refs/heads/{SOURCE}", dry, parent)
    return dry


def hydrate(dry, initial=False):
    """Only initial seeding writes active refs. Promoter owns every later merge."""
    config = json.loads(git("show", f"{dry}:{FIXTURE}"))
    snapshots = render(config)
    assert set(snapshots) == set(TARGETS)
    changed = {}
    metadata = json.dumps({"drySha": dry})
    for target, snapshot in snapshots.items():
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
            parents = [] if initial else ["-p", git("rev-parse", target)]
            sha = git("commit-tree", tree, *parents, "-m", f"{target} at {dry}")
            if initial:
                git("update-ref", f"refs/heads/{target}", sha)
            git("update-ref", f"refs/heads/{proposal}", sha)
            changed[target] = sha
        git("notes", "--ref", NOTES, "add", "-f", "-m", metadata, sha)
    return changed


def receipt(target, sha, key, phase):
    label = target.replace("/", "-") + "-" + key
    status = {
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
    run("kubectl", "apply", "-f", "-", data=json.dumps(status))

    def reported():
        obj = json.loads(run("kubectl", "get", "commitstatus", label, "-o", "json"))
        actual = obj.get("status", {})
        return (
            actual.get("observedGeneration") == obj["metadata"]["generation"]
            and actual.get("sha") == sha
            and actual.get("phase") == phase
        )

    wait(f"receipt {label} {phase} at {sha}", reported)


def policies():
    data = json.loads(run("kubectl", "get", "changetransferpolicies", "-o", "json"))
    return {
        item["spec"]["activeBranch"]: item.get("status", {}) for item in data["items"]
    }


def gates(target, phase):
    keys = ["health", "deployed"]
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

    def observed():
        states = policies()
        active = states.get(target, {}).get("active", {})
        proposed = states.get(downstream, {}).get("proposed", {})
        return (
            matches(active, sha, required)
            and matches(proposed, proposal, {"ordered": "pending"})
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
    print(f"BLOCK  {reason} → {downstream} stayed put")


def converge(sha, old, failing=None):
    """Simulate independent Terraform and Argo CD observations per cluster."""
    regions = json.loads(git("show", sha + ":sector.json"))["regions"]
    observations = {}
    for region, entry in regions.items():
        for role in ["rc", *(f"mc-{n + 1}" for n in range(entry["mcs"]))]:
            cluster = f"{region}/{role}"
            terraform = old if cluster == failing else sha
            argo = sha if terraform == sha else old
            observations[cluster] = (terraform, argo)
    if failing:
        assert observations[failing] == (old, old)
        assert all(
            state == (sha, sha) for k, state in observations.items() if k != failing
        )
    return (
        "success"
        if all(state == (sha, sha) for state in observations.values())
        else "pending"
    )


def settled(active, dry):
    states = policies()
    for target, sha in active.items():
        state = states.get(target, {})
        if not matches(state.get("active", {}), sha, gates(target, "success")):
            return False
        if state.get("proposed", {}).get("note", {}).get("drySha") != dry:
            return False
    return True


def merged(target, proposal, dry):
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
    assert sha == pr["mergeCommitSHA"]
    assert git("rev-parse", sha + "^{tree}") == git("rev-parse", proposal + "^{tree}")
    assert json.loads(git("show", sha + ":hydrator.metadata"))["drySha"] == dry
    assert git("ls-tree", "--name-only", sha).splitlines() == [
        "hydrator.metadata",
        "sector.json",
    ]
    assert (
        json.loads(git("show", sha + ":sector.json"))
        == render(json.loads(git("show", dry + ":" + FIXTURE)))[target]
    )
    print(f"MERGE  local PR #{pr['number']} → {target} at {sha[:8]} (source {dry[:8]})")
    return sha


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
    api(
        "repos",
        {
            "provider": "github",
            "owner": "demo",
            "name": "deploy",
            "defaultBranch": SOURCE,
        },
    )
    git(
        "fetch",
        "--quiet",
        "--no-tags",
        str(HERE.parents[1]),
        f"HEAD:refs/heads/{SOURCE}",
    )
    base = git("rev-parse", SOURCE)
    print(f"Source branch {SOURCE} starts at {base}")
    replay = sys.argv[2:] == ["--replay"]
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

    old = hydrate(seed, initial=True)
    run("kubectl", "apply", "-f", HERE / "strategy.yaml")
    wait("baseline policies", lambda: len(policies()) == len(TARGETS))

    config["defaults"]["chart"] += 1
    config["defaults"]["image"] = "v" + str(config["defaults"]["chart"])
    dry = (
        coupled if replay else change(config, "Update the image and its chart together")
    )
    assert json.loads(git("show", dry + ":" + FIXTURE)) == config
    proposed = hydrate(dry)
    assert set(proposed) == set(TARGETS)
    active = {}
    for target in TARGETS:
        sha = active[target] = merged(target, proposed[target], dry)
        if target == FIRST:
            receipt(FIRST, sha, "health", "success")
            receipt(FIRST, sha, "deployed", converge(sha, old[FIRST], "eu-west-1/mc-2"))
            blocked(
                FIRST,
                sha,
                "deployed",
                "pending",
                LAST,
                old[LAST],
                "one MC failed Terraform",
            )
            receipt(FIRST, sha, "deployed", converge(sha, old[FIRST]))
            continue
        receipt(target, sha, "deployed", converge(sha, old[target]))
        if target == INT:
            receipt(INT, sha, "health", "success")
            blocked(
                INT, sha, "e2e", "pending", STAGE, old[STAGE], "missing integration e2e"
            )
            receipt(INT, old[INT], "e2e", "success")
            blocked(
                INT,
                sha,
                "e2e",
                "pending",
                STAGE,
                old[STAGE],
                "green e2e on the old SHA",
            )
            receipt(INT, sha, "e2e", "success")
        elif target == STAGE:
            receipt(STAGE, sha, "e2e", "success")
            receipt(STAGE, sha, "health", "failure")
            blocked(
                STAGE,
                sha,
                "health",
                "failure",
                FIRST,
                old[FIRST],
                "failed stage health",
            )
            receipt(STAGE, sha, "health", "success")
        else:
            receipt(target, sha, "health", "success")

    wait("all active revisions healthy", lambda: settled(active, dry))
    config["environments"]["stage"]["values"]["replicas"] += 1
    dry = stage if replay else change(config, "Change only the stage replica count")
    assert json.loads(git("show", dry + ":" + FIXTURE)) == config
    proposed = hydrate(dry)
    assert set(proposed) == {STAGE}
    previous = active[STAGE]
    active[STAGE] = merged(STAGE, proposed[STAGE], dry)
    assert previous != active[STAGE]
    for key in gates(STAGE, "success"):
        receipt(STAGE, active[STAGE], key, "success")
    wait("all notes updated and stage healthy", lambda: settled(active, dry))
    assert {t: git("rev-parse", t) for t in TARGETS} == active
    pulls = sorted(api("pulls"), key=lambda p: p["mergedAt"])
    assert [pr["target"] for pr in pulls] == [*TARGETS, STAGE]
    print("PASS   four sectors in order, then stage alone. Five local promotion PRs.")


if __name__ == "__main__":
    main()
