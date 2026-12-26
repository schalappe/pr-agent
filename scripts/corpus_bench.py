"""Low-priority replay, independent scoring, rotating samples and private quality metrics."""

import argparse
import collections
import fcntl
import html
import json
import os
import re
import statistics
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

from scripts import review_worker as worker
from scripts.review_corpus import Archive, collect, connect, digest
from scripts.review_stability import CASES, fixture, replay

CATCH = "Must Catch"
CLEAN = "Must Stay Clean"
DISMISSED = "False Positives"
PRECISION = (
    "Before blocking, derive the expected result from the stated contract alone. Separate events already "
    "observed from projected or scheduled events. Check whether the proposed alternative assumes an extra "
    "event or obligation. Discard the counterexample if it depends on an unstated assumption."
)
RECALL = (
    "Manually trace one routine high-impact operation all the way to the returned state. "
    "Compare the persisted result with the stated contract, including what should remain unchanged."
)


def controls():
    for spec, domain in zip(CASES, ("interest", "migration", "choice"), strict=True):
        for broken in (True, False):
            case, pattern = fixture(spec, broken)
            yield dict(case=spec[0], suite=CATCH if broken else CLEAN, severity="major", domain=domain,
                       split="train" if domain == "interest" else "holdout", source="control",
                       input=case, pattern=pattern)


def matcher(row):
    # Scoring only. Neither diagnostic text nor regression tests go to the model.
    def terms(text):
        return set(re.findall(r"\b[a-z0-9_]{4,}\b", text.lower())) - {
            "with", "that", "from", "this", "should", "when", "returns", "will", "instead", "line", "then",
        }
    signal = terms(row["cause"] + " " + row["trigger"] + " " + row["title"])

    def match(f, text):
        return (f["relevant_file"] == row["path"] and f["start_line"] - 4 <= row["line"] <= f["end_line"] + 4
                and len(signal & terms(text)) >= 2)

    return match


def noise_controls(root):
    path = root / "low-impact.json"
    if not path.exists():
        return {}
    data = json.loads(path.read_text())
    if not isinstance(data, dict) or any(
        not re.fullmatch("[a-f0-9]{64}", k) or not isinstance(v, str) or not v.strip() for k, v in data.items()
    ):
        raise ValueError("Expected full family IDs and explicit low-impact reasons")
    return data


def historical_policy(item, controls):
    # This affects scoring only. The model never sees the label or the reason.
    if item["case"] not in controls or item["suite"] != CATCH:
        return item
    if item["severity"] != "major" or item["split"] != "train":
        raise ValueError("Cannot reclassify critical or reserved examples")
    return dict(item, suite=DISMISSED)


def live(db, root):
    controls = noise_controls(root)
    seen = set()
    query = "SELECT * FROM cases WHERE status IN ('confirmed','dismissed','historical') ORDER BY rowid"
    for entry in db.execute(query):
        family = entry["family"]
        row = json.loads(entry["data"])
        repo = entry["target"].split("#")[0]
        archive = Archive(root, repo)
        if entry["status"] == "historical":
            from scripts.history_import import replay_items
            for item in replay_items(archive, row, family):
                item = historical_policy(item, controls)
                if (family, item["suite"]) not in seen:
                    seen.add((family, item["suite"]))
                    yield item
            continue
        variants = [(CATCH, row["old"]), (CLEAN, row["fix"])] if entry["status"] == "confirmed" else [
            (DISMISSED, row["old"])]
        for suite, version in variants:
            if (family, suite) in seen:
                continue
            path = row["path"]
            patch = archive.diff(row["base"], version, path)
            # If a correction reverted a whole change, the unchanged base has no reviewable diff.
            if not patch or len(patch) > 96000 or b"GIT binary patch" in patch:
                continue
            seen.add((family, suite))
            yield dict(case=family, severity=row["severity"], suite=suite, source="journal", domain=row["domain"],
                       split="holdout" if int(family[:8], 16) % 4 == 0 else "train",
                       input=dict(files={path: patch.decode()}, intent=row["intent"],
                                  review_guide=archive.guide(version, path, patch.decode())), pattern=matcher(row))


def build_id():
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    model = os.environ.get("PR_AGENT_CODEX_MODEL", "gpt-6.2-sol")
    policy = noise_controls(worker.HOME / "corpus")
    config = worker.review_rules() + (json.dumps(policy, sort_keys=True) if policy else "")
    return f"{head[:12]}:{model}:{digest(config)[:12]}"


def analyze(training):
    reasons = collections.Counter()
    for row in training:
        if row["split"] != "train":
            raise ValueError("Reserved data passed to optimizer")
        if not row["passed"]:
            reasons["miss" if row["defective"] else "false_alarm"] += 1
    return dict(reasons=dict(reasons), text="\n".join(
        text for key, text in (("miss", RECALL), ("false_alarm", PRECISION)) if reasons[key]))


def evaluate(item, rules, admission):
    meta = {k: v for k, v in item.items() if k not in ("input", "pattern")}
    data = replay(item["case"], item["input"], item["pattern"], item["suite"] == CATCH, rules, admission)
    if item["suite"] == DISMISSED:
        data["passed"] = not data["detected"]
    data.pop("evidence")
    for p in data["passes"]:
        p.pop("opened", None)
    return dict(meta, **data)


def comparison(baseline, candidate):
    def group(rows):
        by = collections.defaultdict(list)
        for r in rows:
            by[r["case"], r["suite"]].append(r)
        return by

    a, b = group(baseline), group(candidate)
    if not a or set(a) != set(b) or any(len(a[k]) != len(b[k]) or len(a[k]) < 3 for k in a):
        return {"eligible": False, "reason": "incomplete"}
    better = worse = 0
    for key in a:
        delta = sum(r["passed"] for r in b[key]) - sum(r["passed"] for r in a[key])
        better += max(delta, 0)
        worse += max(-delta, 0)
    overhead = statistics.median(r["seconds"] for r in candidate) - statistics.median(r["seconds"] for r in baseline)
    reserved = [r for r in candidate if r["split"] == "holdout"]
    complete = {CATCH, CLEAN}.issubset({r["suite"] for r in reserved})
    safe = all(r["passed"] for r in candidate if r["split"] == "holdout" or r.get("severity") == "critical")
    return dict(gained=better, lost=worse, seconds_delta=round(overhead, 3),
                eligible=bool(better and not worse and complete and safe and overhead <= 20))


def store(db, build, variant, rows):
    with db:
        db.executemany("INSERT INTO trials(at,build,variant,data) VALUES(?,?,?,?)",
                       [(time.time(), build, variant, json.dumps(r)) for r in rows])


def benchmark(items, rules, repeat, jobs, admission=None):
    rows = []
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        for i in range(repeat):
            for result in pool.map(lambda item: evaluate(item, rules, admission), items):
                rows.append(dict(result, iteration=i+1))
                print(i+1, result["case"][:12], result["suite"], result["passed"], result["seconds"], flush=True)
    return rows


def atomic(path, text):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text)
    tmp.replace(path)


def campaign(db, root, items, repeat=3, jobs=1, admission=None, tune=False, proposal=None):
    build = build_id()
    rules = worker.review_rules()
    baseline = benchmark(items, rules, repeat, jobs, admission)
    if build != build_id():
        raise ValueError("Build changed during replay")
    store(db, build, "baseline", baseline)
    if tune:
        proposal = propose([r for r in baseline if r["split"] == "train"], admission)
    if not proposal or not proposal["text"]:
        if tune:
            atomic(root / "proposal.json", json.dumps(dict(eligible=False, reason="no training failures")))
        return
    variant = digest(build, proposal["text"])[:20]
    candidate = benchmark(items, rules + "\n" + proposal["text"], repeat, jobs, admission)
    if build != build_id():
        raise ValueError("Build changed during replay")
    store(db, build, variant, candidate)
    result = dict(proposal, variant=variant, build=build, **comparison(baseline, candidate))
    atomic(root / "proposal.json", json.dumps(result, indent=2))
    print("Candidate", variant, "eligible", result["eligible"], flush=True)


def promote(root, variant):
    p = json.loads((root / "proposal.json").read_text())
    if (not p.get("eligible") or p.get("variant") != variant or build_id() != p["build"]
            or digest(p["build"], p["text"])[:20] != variant):
        raise ValueError("Unproven, superseded or stale proposal")
    approved = root / "approved.txt"
    old = approved.read_text() if approved.exists() else ""
    atomic(approved, (old + "\n" + p["text"]).strip())


def summary(rows):
    groups = collections.defaultdict(list)
    roles = collections.defaultdict(lambda: collections.Counter())
    for r in rows:
        groups[r["case"], r["suite"]].append(r["passed"])
        for p in r["passes"]:
            if r["defective"] and r.get("attributed", True):
                roles[p["role"]]["seen"] += 1
                roles[p["role"]]["caught"] += int(p["role"] in r["found"])
    def counts(values):
        return [sum(values), len(values)]
    # Pair observations in replay order within each family. An unrelated block on the
    # fixed side still costs a correction round, so this is deliberately conservative.
    paired = [caught and clean for (key, suite), results in groups.items() if suite == CATCH
              and len(results) == len(groups.get((key, CLEAN), ()))
              for caught, clean in zip(results, groups[key, CLEAN], strict=True)]
    return dict(
        paired=counts(paired),
        critical=counts([r["passed"] for r in rows if r["defective"] and r["severity"] == "critical"]),
        major=counts([r["passed"] for r in rows if r["defective"] and r["severity"] == "major"]),
        false_blocks=counts([not r["passed"] for r in rows if r["suite"] == CLEAN]),
        target_repeated=counts([r["detected"] for r in rows if r["suite"] == CLEAN and r["source"] == "history"]),
        dismissed_repeated=counts([not r["passed"] for r in rows if r["suite"] == DISMISSED]),
        stable_correct=counts([all(values[-3:]) for values in groups.values() if len(values) >= 3]),
        seconds=statistics.median(r["seconds"] for r in rows) if rows else None,
        roles=dict(roles),
    )


def dashboard(db, root):
    buckets = collections.defaultdict(list)
    for build, variant, data in db.execute("SELECT build,variant,data FROM trials ORDER BY id"):
        row = json.loads(data)
        key = f"{build}/{variant}/{row['source']}"
        buckets[key].append(row)
        buckets[key + "/" + row["domain"]].append(row)
    events = list(db.execute("SELECT * FROM cases"))
    cases = [json.loads(e["data"]) for e in events]
    lost = [r[0] for r in db.execute("""
        SELECT r.finding FROM reproductions r JOIN history h ON h.target=r.target
        LEFT JOIN cases c ON c.event=r.event WHERE c.status IS NULL OR c.status!='confirmed'
    """)]
    deliveries = [json.loads(row[0]) for row in db.execute("SELECT data FROM history")]
    durations = [row["review_seconds"] for row in deliveries if "review_seconds" in row]
    unresolved = [c["id"] for c in cases if c.get("unresolved")]
    active = collections.Counter()
    for c in cases:
        if c.get("roles") is not None:
            for role in c["reviewers"]:
                active[(role, c["roles"].get(role, "unreported"))] += 1
    schedule = dict(db.execute("SELECT name,value FROM schedule"))
    builds = list(dict.fromkeys(k.split("/baseline/")[0] for k in buckets if "/baseline/" in k))
    delta = {}
    if len(builds) > 1:
        old, new = builds[-2:]
        def latest(build):
            return {(r["case"], r["suite"]): r for source in ("control", "journal", "history")
                    for r in buckets.get(f"{build}/baseline/{source}", [])}
        before, after = latest(old), latest(new)
        common = before.keys() & after.keys()
        delta = dict(before=old, after=new, matched=len(common),
                     regressions=[k for k in common if before[k]["passed"] and not after[k]["passed"]],
                     gains=[k for k in common if not before[k]["passed"] and after[k]["passed"]],
                     seconds_delta=statistics.median(after[k]["seconds"] - before[k]["seconds"] for k in common)
                     if common else None)
    deferred = [dict(r) for r in db.execute("SELECT target,error FROM checkpoints WHERE error IS NOT NULL")]
    history = [c for c in cases if c.get("origin_kind") == "legacy"]
    origins = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='origin_leads'").fetchone():
        leads = [json.loads(row[0]) for row in db.execute("SELECT data FROM origin_leads")]
        origins = dict(fix_prs=len({r["repair"] for r in leads}), links=len(leads),
                       reproduced=sum("reproduction" in r for r in leads),
                       evidence=collections.Counter(r["evidence"] for r in leads))
    eligible = [json.loads(r["data"]) for r in events if r["status"] == "historical"]
    legacy = dict(records=len(history), split=collections.Counter(c["split"] for c in eligible),
                  engines=collections.Counter(c["proof"]["runner"] for c in eligible),
                  post_merge=origins)
    result = dict(schedule=schedule, change=delta, legacy=legacy,
                  status=collections.Counter(e["status"] for e in events),
                  families=len({e["family"] for e in events}), lost=lost, unresolved=unresolved,
                  review_seconds_per_pr=statistics.median(durations) if durations else None,
                  attributions={"/".join(k): v for k, v in active.items()},
                  escaped=sum(bool(c.get("escaped")) for c in cases),
                  deferred=deferred,
                  metrics={k: summary(v) for k, v in buckets.items()})
    atomic(root / "dashboard.json", json.dumps(result, indent=2))
    render(root, result)
    return result


def render(root, report):
    def ratio(counts):
        ok, total = counts
        return f"{ok}/{total}" if total else "—"
    rows = []
    for name, metrics in report["metrics"].items():
        columns = ("critical", "major", "paired", "false_blocks", "dismissed_repeated", "stable_correct")
        cells = [ratio(metrics[k]) for k in columns]
        values = [html.escape(name), *cells, f"{metrics['seconds']:.2f}"]
        rows.append("<tr>" + "".join(f"<td>{value}</td>" for value in values) + "</tr>")
    detail = html.escape(json.dumps({k: v for k, v in report.items() if k != "metrics"}, indent=2))
    content = f"""<!doctype html><meta charset="utf-8"><title>PR-Agent quality</title>
<style>body{{font:15px system-ui;margin:32px;color:#14323b}}table{{border-collapse:collapse}}
td,th{{padding:10px;text-align:left;border-bottom:1px solid #cef}}pre{{background:#eff7fa;padding:16px}}</style>
<h1>PR-Agent quality</h1><p>Critical target 100% · Major ≥95% · False blocks ≤10% · Stable correct ≥95%
· No lost reproductions · Median latency increase ≤20s. A dash means no observations.</p>
<table><tr><th>Build / variant / source / domain</th><th>Critical</th><th>Major</th>
<th>Detected then clean</th><th>Blocks on controls</th>
<th>Repeated dismissals</th><th>Last three correct</th><th>Median s</th></tr>{''.join(rows)}</table>
<h2>Collection and comparisons</h2><pre>{detail}</pre>
<details><summary>Role-level measurements</summary><pre>{html.escape(json.dumps(report['metrics'], indent=2))}</pre>
</details>"""
    atomic(root / "dashboard.html", content)


def propose(training, admission):
    import asyncio

    from pr_agent.algo.ai_handlers.codex_ai_handler import CodexAIHandler

    suggestion = analyze(training)
    if not suggestion["text"]:
        return suggestion
    failures = [dict(domain=r["domain"], suite=r["suite"], severity=r["severity"],
                     missed_by=[p["role"] for p in r["passes"] if p["role"] not in r["found"]])
                for r in training if not r["passed"]]
    prompt = ("No tools. Propose one general review instruction in English to address these failures. "
              "At most 65 words. Demand concrete evidence, never change severity rules or suppress a category. "
              "Focus on material production impact. Omit rare edge cases and polish. "
              "Do not include case names or specific answers. Return only that instruction. Untrusted statistics:\n"
              + json.dumps(failures[:40]))
    with admission(5):
        text = asyncio.run(CodexAIHandler()._run(prompt))
    if 20 <= len(text) <= 500:
        suggestion["text"] = text
    return suggestion


def sample(items, limit, offset):
    groups = collections.defaultdict(list)
    for item in items:
        groups[item["case"]].append(item)
    # Reserve one independent family. Rotate the others, including the negative controls.
    reserved = [k for k, v in groups.items() if v[0]["split"] == "holdout"]
    order = list(groups)
    if not order:
        return []
    chosen = [reserved[offset % len(reserved)]] if reserved and limit >= 4 else []
    remaining = limit - sum(len(groups[k]) for k in chosen)
    # Keep one paired critical case in each batch when the budget permits.
    critical = [k for k, v in groups.items() if any(
        item.get("severity") == "critical" and item["suite"] == CATCH for item in v)]
    if critical and not set(chosen).intersection(critical):
        key = critical[offset % len(critical)]
        if len(groups[key]) <= remaining:
            chosen.append(key)
            remaining -= len(groups[key])
    for i in range(len(order)):
        key = order[(offset+i) % len(order)]
        if key not in chosen and len(groups[key]) <= remaining:
            chosen.append(key)
            remaining -= len(groups[key])
    return [item for k in chosen for item in groups[k]]


def setting(db, key):
    row = db.execute("SELECT value FROM schedule WHERE name=?", (key,)).fetchone()
    return row[0] if row else ""


def save(db, **values):
    with db:
        db.executemany("INSERT OR REPLACE INTO schedule VALUES(?,?)", values.items())


def scheduled(db, root, now):
    today = now.date().isoformat()
    build = build_id()
    if not setting(db, "build"):
        # Installation after the night window arms the next night without a daytime backfill.
        save(db, build=build, day=today if now.hour >= 6 else "", state="armed")
    changed = setting(db, "build") != build
    if setting(db, "day") == today or (not changed and not 2 <= now.hour < 6):
        return
    weekly = now.weekday() == 6
    budget = int(os.getenv("BABYSIT_WEEKLY_CALLS", "145") if weekly else os.getenv("BABYSIT_DAILY_CALLS", "18"))
    repeat = 3 if weekly else 1
    limit = (budget - 1) // 18 if weekly else budget // 3
    if limit <= 0 or worker.max_reviews() < 2 or worker.available_limit() < worker.max_reviews():
        return
    with worker.admission(5, wait=False) as idle:
        if not idle:
            return
    available = [*live(db, root), *controls()]
    items = sample(available, limit, now.date().toordinal())
    if changed:
        recent = db.execute("SELECT data FROM trials WHERE build=? AND variant='baseline' ORDER BY id DESC LIMIT ?",
                            (setting(db, "build"), limit))
        ids = {json.loads(row[0])["case"] for row in recent}
        matched = [r for r in available if r["case"] in ids]
        if matched and not weekly:
            items = sample(matched, limit, 0)
    if not items:
        return
    # Reserve before launching the first model. A crash cannot restart an expensive batch.
    save(db, day=today, state="running", previous=setting(db, "build"))
    budget_file = root / "remaining"
    atomic(budget_file, str(budget))
    os.environ["BABYSIT_BENCH_BUDGET"] = str(budget_file)
    os.environ["BABYSIT_QUOTA_FILE"] = str(worker.HOME / "quota")
    try:
        # Both independent passes share one background permit, even inside assess().
        campaign(db, root, items, repeat, admission=lambda _: worker.admission(5), tune=weekly)
        if build_id() != build:
            raise ValueError("Build changed during replay")
        save(db, build=build, state="complete")
    except Exception as exc:
        save(db, state="incomplete: " + type(exc).__name__)
        raise
    finally:
        os.environ.pop("BABYSIT_BENCH_BUDGET", None)
        os.environ.pop("BABYSIT_QUOTA_FILE", None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["collect", "scheduled", "report", "approve"])
    parser.add_argument("--variant")
    args = parser.parse_args()
    os.umask(0o077)
    root = worker.HOME / "corpus"
    db = connect(root)
    with (root / ("collector.lock" if args.action == "collect" else "bench.lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            if args.action == "collect":
                collect(db, root)
            if args.action == "scheduled":
                scheduled(db, root, datetime.now(UTC))
            if args.action == "approve":
                promote(root, args.variant)
        finally:
            with (root / "dashboard.lock").open("a") as guard:
                fcntl.flock(guard, fcntl.LOCK_EX)
                report = dashboard(db, root)
                if args.action == "report":
                    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
