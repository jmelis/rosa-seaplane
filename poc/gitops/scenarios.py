"""Integration scenarios against Promoter, a temporary Git repository and kind."""

import json
import sys
import time

from pipeline import application
from signals import Monitor


def execute(s, base):
    config = json.loads(s.git("show", base + ":" + s.FIXTURE))
    if "--scale" in sys.argv or "--busy" in sys.argv:
        return scale(s, config)
    if "--overlap" in sys.argv:
        return overlap(s, config)
    return suite(s, config)


def synthetic(s, target, sha):
    """Report each member to Promoter. Scale/control runs omit plan and Helm."""
    snapshot = json.loads(s.git("show", sha + ":sector.json"))
    apps = []
    for region, entry in snapshot["regions"].items():
        for i in range(entry["mcs"] + 1):
            role = f"mc-{i}" if i else "rc"
            name = f"{target.replace('/', '-')}-{region}-{role}"
            apps.append(application(target, name, sha, "Healthy"))
    s.run(
        "kubectl",
        "apply",
        "-f",
        "-",
        data=json.dumps({"apiVersion": "v1", "kind": "List", "items": apps}),
    )
    actual = json.loads(
        s.run(
            "kubectl",
            "get",
            "applications.argoproj.io",
            "-l",
            "experiment=sectors",
            "-o",
            "json",
        )
    )
    seen = {
        a["metadata"]["name"]: a["status"]["sync"]["revision"]
        for a in actual["items"]
        if a["spec"]["source"]["targetRevision"] == target
    }
    assert seen == {a["metadata"]["name"]: sha for a in apps}
    return len(apps)


def healthy(s, target, sha):
    values = s.gates(target, "success")
    del values["argocd-health"]
    values.update(s.measure(target, sha))
    s.signals(target, sha, values)
    s.wait(
        f"healthy {target} {sha[:8]}",
        lambda: s.matches(
            s.policies()[target]["active"], sha, s.gates(target, "success")
        ),
    )


def scale(s, cfg):
    """Hourly effective arrivals, one downstream release window every three arrivals."""
    s.TARGETS += ("environment/production/s3", "environment/production/s4")
    sectors = cfg["environments"]["production"]["sectors"] = {}
    for i in range(4):
        regions = {
            ("us-east-1" if n == 39 else f"lab-{n:02d}"): {"mcs": 1}
            for n in range(10 * i, 10 * i + 10)
        }
        sectors[f"s{i + 1}"] = {"regions": regions}
    seed = s.change(cfg, "Seed 40 production regions")
    active = s.start(seed)
    if "--busy" in sys.argv:
        return busy(s, cfg, active)
    admitted = {t: [] for t in s.TARGETS}
    start = time.monotonic()
    expected = []
    count = 0
    for n in range(1, 25):
        cfg["defaults"]["image"] = f"v{n + 2}"
        dry = s.change(cfg, f"Hourly image {n}")
        window = s.TARGETS if n % 3 == 0 else (s.INT,)
        print(f"ARRIVE hour {n:02d} {dry[:8]} • {len(window)} targets")
        proposed = s.hydrate(dry, only=window)
        assert tuple(proposed) == window
        for t in window:
            active[t] = sha = s.merged(t, proposed[t], dry)
            count += synthetic(s, t, sha)
            healthy(s, t, sha)
            admitted[t].append(n)
            expected.append(t)
        if len(window) > 1:
            s.wait("batch drain", lambda dry=dry: s.settled(active, dry))
        print(
            f"PROGRESS {n}/24, {len(expected)} merges in {time.monotonic() - start:.1f}s"
        )
    s.assert_order(expected)
    assert all(
        events == list(range(1, 25) if t == s.INT else range(3, 25, 3))
        for t, events in admitted.items()
    )
    assert len(expected) == 64 and count == 24 * 3 + 8 * (2 + 80)
    statuses = s.api("statuses")
    print("SCALE", json.dumps(admitted))
    print(
        f"PASS 40 production regions, 24 hourly inputs, {len(expected)} promotion PRs, {len(statuses)} test SCM status records, {count} member observations. Queue drained."
    )


def pause(message):
    print("BLOCK ", message)
    if "--step" in sys.argv:
        input("Press Enter to advance the experiment… ")


def decision(s, t, h, dry):
    prompt = f"approve {h[:8]}"
    if "--step" in sys.argv:
        while (
            input(f"Review {t}, source {dry[:8]}. Type '{prompt}' to approve: ").strip()
            != prompt
        ):
            print("No approval recorded.")
    s.tide.approve(t, h, dry)
    s.receipt(t, h, "policy", "success")
    print("APPROVE", t, h[:8], "source", dry[:8])


def overlap(s, cfg):
    """Replace a pending stage PR during integration soak, then exercise operator controls."""
    i, st, p, q = s.TARGETS
    seed = s.change(cfg, "Seed overlap scenario")
    active = s.start(seed)
    monitor = Monitor(frozenset({"rc", "mc-1", "mc-2"}), minutes=30)
    tide = s.tide

    def change(title, *targets):
        dry = s.change(cfg, title)
        heads = s.hydrate(dry)
        assert set(heads) == set(targets or s.TARGETS), heads
        print("SOURCE", dry[:8], title)
        return dry, heads

    def advance(t, dry, heads, force=False, ready=True):
        active[t] = sha = s.merged(t, heads[t], dry, force)
        synthetic(s, t, sha)
        if ready:
            healthy(s, t, sha)
        return sha

    def blocked(t, head, **checks):
        def pending():
            state = s.policies()[t].get("proposed", {})
            return s.matches(state, head, checks) and any(
                p["headSHA"] == head and p["state"] == "open" and not p["labels"]
                for p in s.api("pulls")
            )

        s.wait("waiting for blocked checks " + str(checks), pending)
        assert not tide.candidate(t, head)
        assert s.git("rev-parse", t) == active[t]

    def tick(sha, minute, sample=True):
        return monitor.observe(
            sha, minute, True, "Healthy", {"rc": True, "mc-1": True, "mc-2": sample}
        )

    tide.review.add(st)
    cfg["defaults"]["image"] = "v3"
    a, ha = change("A")
    first = advance(i, a, ha, ready=False)
    s.signals(i, first, {"deployed": "success", "e2e": "success", **tick(first, 0)})
    decision(s, st, ha[st], a)
    for minute in range(1, 21):
        assert tick(first, minute)["soak"] == "pending"
    blocked(st, ha[st], policy="success", ordered="pending")
    pause("A approved after integration started. Soak at minute 20 of 30.")
    # Supersede A while its approval is still green. The stage PR is reused.
    old_pr = next(pr["number"] for pr in s.api("pulls") if pr["headSHA"] == ha[st])
    tide.holds.add(q)
    cfg["defaults"]["image"] = "v4"
    b, hb = change("B replaces A")
    second = advance(i, b, hb, ready=False)
    assert tick(second, 21)["soak"] == "pending" and monitor.start == 21
    s.signals(i, second, {"deployed": "success", **tick(second, 21)})
    # A late green signal for the exact prior merge cannot qualify the new head.
    s.receipt(i, first, "e2e", "success")
    s.wait(
        "B missing e2e",
        lambda: s.matches(
            s.policies()[i]["active"],
            second,
            {**s.gates(i, "success"), "soak": "pending", "e2e": "pending"},
        ),
    )
    assert not tide.candidate(st, ha[st])
    s.receipt(i, second, "e2e", "success")
    for minute in range(22, 31):
        assert tick(second, minute)["soak"] == "pending"
    blocked(st, hb[st], ordered="pending", policy="pending")
    assert any(p["headSHA"] == hb[st] and p["number"] == old_pr for p in s.api("pulls"))
    pause("B at minute 9 of 30. Stale e2e, old head and approval A rejected.")
    gap = tick(second, 31, None)
    assert gap == {"soak": "pending", "prometheus": "pending"}
    s.signals(i, second, gap)
    s.wait(
        "missing telemetry",
        lambda: s.matches(
            s.policies()[i]["active"], second, {**s.gates(i, "success"), **gap}
        ),
    )
    for minute in range(32, 62):
        assert tick(second, minute)["soak"] == "pending"
    complete = tick(second, 62)
    assert complete["soak"] == "success"
    s.signals(i, second, complete)
    blocked(st, hb[st], ordered="success", policy="pending")
    pause(
        "30 continuous green minutes after a telemetry gap. B still needs its own approval."
    )
    decision(s, st, hb[st], b)
    advance(st, b, hb)
    advance(p, b, hb)
    blocked(q, hb[q], ordered="success", policy="pending")
    pause("production/s2 held while B reached production/s1")
    prod = cfg["environments"]["production"]
    last = prod["sectors"]["s2"]
    for version in [6, 7]:
        last["values"]["replicas"] = version
        c, hc = change(f"Held replica update {version}", q)
        blocked(q, hc[q], ordered="success", policy="pending")
    tide.holds.remove(q)
    s.receipt(q, hc[q], "policy", "success")
    advance(q, c, hc)
    assert not tide.candidate(q, hb[q])
    print("PASS  hold, cumulative catch-up and rejection of superseded proposal")
    prod["values"]["logLevel"] = "debug"
    d, hd = change("Production log level", p, q)
    before = advance(p, d, hd, ready=False)
    s.signals(
        p, before, {"deployed": "success", "prometheus": "success", "soak": "pending"}
    )
    blocked(q, hd[q], ordered="pending", policy="success")
    last["values"]["replicas"] = 8
    e, he = change("Urgent fix", q)
    blocked(q, he[q], ordered="pending", policy="success")
    pause(
        "First production sector still soaking. Force the entire second-sector queue."
    )
    forced = advance(q, e, he, force=True)
    values = json.loads(s.git("show", forced + ":sector.json"))["regions"]["us-west-2"][
        "values"
    ]
    assert values["replicas"] == 8 and values["logLevel"] == "debug"
    assert s.git("rev-parse", p) == before
    healthy(s, p, before)
    print("PASS  force shipped log level and queued replica fix together")
    sector = prod["sectors"]["s1"]
    sector["values"] = {"replicas": 9}
    f, hf = change("Bad sector setting", p)
    bad = advance(p, f, hf, ready=False)
    s.signals(
        p, bad, {"deployed": "success", "prometheus": "failure", "soak": "pending"}
    )
    s.wait(
        "failed production",
        lambda: s.matches(
            s.policies()[p]["active"],
            bad,
            {**s.gates(p, "success"), "prometheus": "failure", "soak": "pending"},
        ),
    )
    del sector["values"]
    g, hg = change("Revert bad setting on source", p)
    assert s.git("merge-base", g, f) == f and s.git(
        "rev-parse", g + "^{tree}"
    ) == s.git("rev-parse", e + "^{tree}")
    fixed = advance(p, g, hg, force=True)
    assert s.git("show", fixed + ":sector.json") == s.git(
        "show", before + ":sector.json"
    )
    assert not tide.candidate(p, hf[p], force=True)
    assert len(tide.approvals) == 2
    s.assert_order([i, i, st, p, q, p, q, p, p])
    print(
        "PASS  fresh approval, reset soak, replacement, hold, force and forward-only recovery"
    )


def suite(s, cfg):
    """Promote real definition edits and verify inventories and member outputs."""
    from copy import deepcopy

    from pipeline import BASE_TF, FEED_TF, INFRA_TF, RC, TF, pipeline

    _, st, p, q = s.TARGETS
    pin = s.git("show", s.SOURCE + ":" + s.PIN)
    prod = cfg["environments"]["production"]
    first, last = prod["sectors"].values()
    east = last["regions"]["us-east-1"]
    example = deepcopy(cfg)
    layers = example["environments"]["production"]
    sector = layers["sectors"]["s2"]
    region = sector["regions"]["us-east-1"]
    for expected, layer in zip((5, 4, 3, 1), (region, sector, layers, None)):
        assert (
            s.render(example)[q]["regions"]["us-east-1"]["values"]["replicas"]
            == expected
        )
        if layer:
            del layer["values"]["replicas"]
    print("PASS  region > sector > environment > global")

    def commit(title, files):
        parent = s.git("rev-parse", s.SOURCE)
        s.git("read-tree", parent)
        for path, contents in files.items():
            s.git(
                "update-index",
                "--add",
                "--cacheinfo",
                f"100644,{s.blob(contents)},{path}",
            )
        head = s.git("commit-tree", s.git("write-tree"), "-p", parent, "-m", title)
        s.git("update-ref", "refs/heads/" + s.SOURCE, head, parent)
        return head

    def values(title):
        return commit(title, {s.FIXTURE: json.dumps(cfg, indent=2)})

    s.change(cfg, "Seed without API pin")
    seed = commit("Baseline provider-free fixture", {TF: BASE_TF})
    active = s.start(seed)
    history = []
    template = RC + "/templates/poc.yaml"
    chart = """apiVersion: v1
kind: ConfigMap
metadata:
  name: lab-contract
data:
  contract: "one"
  zone: {{ .Values.global.zone | default "none" | quote }}
"""

    def rollout(dry, expected, phase=None, failures=None):
        previous = active.copy()
        changes = s.hydrate(dry)
        assert tuple(changes) == tuple(expected), (changes, expected)
        for t, head in changes.items():
            sha = active[t] = s.merged(t, head, dry)
            history.append(t)
            old = previous[t]
            if phase:
                evidence = {}
                if failures and t in failures:
                    assert (
                        pipeline(
                            s.git, s.REPO, sha, old, evidence={}, fail_apply=failures[t]
                        )
                        == "pending"
                    )
                    s.signals(
                        t,
                        sha,
                        {
                            "deployed": "pending",
                            "soak": "pending",
                            "prometheus": "success",
                        },
                    )
                    if t == p:
                        s.blocked(
                            p,
                            sha,
                            "deployed",
                            "pending",
                            q,
                            active[q],
                            "one simulated MC apply failed",
                        )
                    else:
                        s.wait(
                            "one lagging region",
                            lambda t=t, sha=sha: s.matches(
                                s.policies()[t]["active"],
                                sha,
                                {
                                    "deployed": "pending",
                                    "soak": "pending",
                                    "prometheus": "success",
                                    "argocd-health": "pending",
                                },
                            ),
                        )
                        pause(
                            "One region incomplete, independent region verified at the new revision"
                        )
                assert pipeline(s.git, s.REPO, sha, old, evidence=evidence) == "success"
                if t in prior:
                    infra = {n for n, (x, _) in evidence.items() if prior[t][n][0] != x}
                    manifests = {
                        n for n, (_, y) in evidence.items() if prior[t][n][1] != y
                    }
                    if phase in ("chart", "output"):
                        assert not infra and manifests == {
                            n for n in evidence if n.endswith("-rc")
                        }, (infra, manifests)
                    if phase in ("infra", "zoa"):
                        assert infra == set(evidence) and not manifests, (
                            infra,
                            manifests,
                        )
                prior[t] = evidence
            else:
                synthetic(s, t, sha)
            healthy(s, t, sha)
        s.wait("accepted and skipped sectors", lambda dry=dry: s.settled(active, dry))
        assert all(s.git("rev-parse", t) == active[t] for t in s.TARGETS)
        print("PASS ", s.git("log", "-1", "--format=%s", dry), list(changes))

    prior = {}
    coupled = commit("Image digest + chart template", {template: chart, s.PIN: pin})
    assert sorted(s.git("diff", "--name-only", seed, coupled).splitlines()) == sorted(
        [template, s.PIN]
    )
    rollout(coupled, s.TARGETS, "pair")
    rollout(
        commit("Chart only", {template: chart.replace('"one"', '"two"')}),
        s.TARGETS,
        "chart",
    )
    rollout(commit("Terraform only", {TF: INFRA_TF}), s.TARGETS, "infra")
    rollout(
        commit("Terraform output via Secret", {TF: FEED_TF}),
        s.TARGETS,
        "output",
        {p: "eu-west-1/mc-2", q: "us-east-1"},
    )
    cfg["defaults"]["zoa"] = "v2"
    rollout(values("Global Terraform pin"), s.TARGETS, "zoa")
    rollout(commit("Tooling only", {"ci/poc-test.sh": "echo test"}), [])
    prod["values"]["logLevel"] = "debug"
    rollout(values("Production value"), [p, q])
    last["values"]["logLevel"] = "warn"
    rollout(values("Sector value"), [q])
    before = s.snapshots_at(s.git("rev-parse", s.SOURCE))[q]["regions"]
    east["values"]["replicas"] = 6
    dry = values("Region value")
    after = s.snapshots_at(dry)[q]["regions"]
    assert [r for r in after if after[r] != before[r]] == ["us-east-1"]
    rollout(dry, [q])
    last["regions"]["lab-new"] = {"mcs": 1}
    membership = values("New region starts from admitted source")
    cfg["environments"]["stage"]["values"]["replicas"] += 1
    ahead = values("Stage only, already queued")
    rollout(membership, [q])
    assert s.git("rev-parse", s.SOURCE) == ahead != membership
    assert (
        json.loads(s.git("show", active[q] + ":hydrator.metadata"))["drySha"]
        == membership
    )
    rollout(ahead, [st])
    first["regions"]["lab-move"] = {"mcs": 1}
    rollout(values("Prepare moving region"), [p])

    def transfer():
        revisions = [
            json.loads(s.git("show", active[t] + ":hydrator.metadata"))["drySha"]
            for t in (p, q)
        ]
        if revisions[0] != revisions[1]:
            return False
        last["regions"]["lab-move"] = first["regions"].pop("lab-move")
        return True

    assert not transfer()
    print("BLOCK  destination behind, owner retained")
    prod["values"]["logFormat"] = "text"
    rollout(values("Common cut before ownership transfer"), [p, q])
    assert transfer()
    cut = values("Move region forward")
    for role in ["rc", "mc-1"]:
        s.run(
            "kubectl",
            "label",
            "applications.argoproj.io",
            p.replace("/", "-") + "-lab-move-" + role,
            "experiment=retired",
            "--overwrite",
        )
    rollout(cut, [p, q])
    assert [
        t for t, v in s.snapshots_at(cut).items() if "lab-move" in v["regions"]
    ] == [q]
    s.assert_order(history)
    print("PASS  changes, skips, failures and region lifecycle", len(history), "PRs")


def busy(s, cfg, active):
    """Drive the controller on a virtual clock. Receivers take the latest qualified predecessor."""
    from collections import deque

    targets = s.TARGETS
    pending = deque()
    revisions = {}
    admitted = {t: [] for t in targets}
    sequence = dict.fromkeys(targets, 0)
    due = {}
    expected = []
    count = 0
    for minute in range(24 * 60 + len(targets) * 180):
        if minute < 24 * 60 and minute % 60 == 0:
            n = minute // 60 + 1
            cfg["defaults"]["image"] = f"v{n + 2}"
            revisions[n] = s.change(cfg, f"Hourly change {n}")
            pending.append(n)
            print(
                f"ARRIVE minute {minute} source {n} while {len(due)} targets are being measured"
            )
        for t in list(due):
            if minute == due[t] - (30 if t == s.INT else 120):
                count += synthetic(s, t, active[t])
                s.signals(
                    t,
                    active[t],
                    {"deployed": "success", "prometheus": "success", "soak": "pending"},
                )
            if minute == due[t]:
                healthy(s, t, active[t])
                del due[t]
        # At a shared boundary the receiver must get the exact measured revision
        # before the sender changes. Only publish proposals as each slot opens.
        for j in reversed(range(len(targets))):
            t = targets[j]
            if t in due:
                continue
            if j:
                previous = targets[j - 1]
                if previous in due or sequence[previous] <= sequence[t]:
                    continue
                n = sequence[previous]
                assert (
                    json.loads(s.git("show", active[previous] + ":hydrator.metadata"))[
                        "drySha"
                    ]
                    == revisions[n]
                )
            elif pending:
                n = pending.popleft()
            else:
                continue
            dry = revisions[n]
            head = s.hydrate(dry, only=[t])[t]
            active[t] = s.merged(t, head, dry)
            # 20 minutes for deployment and 30/120 minutes for checks including soak.
            due[t] = minute + (50 if j == 0 else 140)
            sequence[t] = n
            admitted[t].append(n)
            expected.append(t)
            print(f"CLOCK  {minute} min {t} starts source {n}, due {due[t]}")
        if sequence[targets[-1]] == 24 and not due:
            break
    assert not pending and not due and set(sequence.values()) == {24}
    assert admitted[s.INT] == list(range(1, 25))
    for t in targets[1:]:
        assert 1 < len(admitted[t]) < 24 and admitted[t] == sorted(set(admitted[t]))
    s.assert_order(expected)
    print("BUSY", json.dumps(admitted))
    print(
        f"PASS  busy source drained at minute {minute}, {len(expected)} local PRs, {len(s.api('statuses'))} SCM check records, {count} member observations."
    )
