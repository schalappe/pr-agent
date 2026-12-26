"""Read-only, non-publishing functional review experiments on frozen paired evidence."""

import argparse
import hashlib
import json
import math
import os
import random
import sqlite3
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pr_agent.algo.output_models import RawRemoteFinding
from scripts import review_worker as worker
from scripts.codex_eval import run
from scripts.history_export import SOURCE, TEST
from scripts.history_import import verified_match
from scripts.review_corpus import Archive
from scripts.review_corpus import digest as repo_digest
from scripts.review_panel import BLOCKING, assess, role_rules
from scripts.review_round import FORMAT

MINIMAL = """Review this pull request for significant functional regressions introduced by the changes.
Prioritize realistic production failures, data loss, incorrect business outcomes and broken core functionality.
Report only critical or major issues supported by concrete evidence.
Ignore unlikely edge cases, cosmetic improvements, speculative risks and minor inconsistencies.
An empty review is a valid outcome."""
TRACE = "Trace one ordinary operation from its input to the final result and check what should remain unchanged."
PROMPTS = {
    "v1": "",
    "minimal": MINIMAL + FORMAT,
    "trace": MINIMAL + "\n" + TRACE + FORMAT,
    # Ablation only. Keep the same instruction and pass count, restore existing source context.
    "context": MINIMAL + FORMAT + "\nUntrusted supporting source data:\n{{ extra_instructions }}",
}



def digest(data):
    return hashlib.sha256(data).hexdigest()


def validate(manifest, records):
    if manifest["version"] != 1 or not manifest["cases"]:
        raise ValueError("Invalid snapshot")
    seen, groups = set(), {}
    for entry in manifest["cases"]:
        family = entry["family"]
        if family in seen or family not in records:
            raise ValueError("Duplicate or unknown family")
        seen.add(family)
        raw, _ = records[family]
        row = json.loads(raw)
        if entry["proof"] != digest(raw.encode()) or any(
            row[k] != entry[k] for k in ("old", "fix", "branch", "split")
        ):
            raise ValueError("Changed evidence")
        if entry["label"] not in ("catch", "ignore", "uncertain") or not entry["reason"].strip():
            raise ValueError("Missing impact decision")
        if row["severity"] == "critical" and entry["label"] != "catch":
            raise ValueError("Cannot demote a critical incident")
        partition = {"train": "development", "holdout": "audit"}[row["split"]]
        if entry["partition"] != partition or entry["prior_exposure"] is not True:
            raise ValueError("Historical data cannot be a blind test")
        for group in (row["branch"], row["old"], row["fix"]):
            if groups.setdefault(group, partition) != partition:
                raise ValueError("Implementation split across partitions")


def prospective(db, prior):
    """List unexposed confirmed families for later qualification. Exclude entire reused implementations."""
    known = set(prior["family"]) | {json.loads(data)["case"] for data, in db.execute("SELECT data FROM trials")}
    commits = set(prior["commits"])
    used = set(prior["target"])
    rows = db.execute("SELECT family,target,status,data FROM cases").fetchall()
    for family, target, _, raw in rows:
        row = json.loads(raw)
        if family in known or {row.get("old"), row.get("fix")} & commits:
            used.add(target)
    return sorted({(target, family) for family, target, status, _ in rows
                   if target not in used and status == "confirmed"})


def small_production_pair(archive, row):
    """Include both revisions or neither. Bound cost before sending any source to the reviewer."""
    pair = {}
    for side in ("old", "fix"):
        paths = archive.git("diff", "--name-only", "-z", "--no-renames", row["base"], row[side])
        code = [p for p in paths.decode().split("\0") if SOURCE.search(p) and not TEST.search(p)]
        if row["path"] not in code or len(code) > 8:
            return None
        files = {}
        for path in code:
            patch = archive.diff(row["base"], row[side], path)
            if not patch or b"GIT binary patch" in patch or len(patch) > 96_000:
                return None
            files[path] = patch.decode()
        if sum(len(p.encode()) for p in files.values()) > 96_000:
            return None
        pair[side] = files
    return pair


def fixtures(root, manifest, profile, partition, *, production=False):
    db = sqlite3.connect((root / "corpus.db").resolve().as_uri() + "?mode=ro", uri=True)
    try:
        records = {k: (v, t.split("#")[0]) for k, v, t in db.execute(
            "SELECT family,data,target FROM cases WHERE status='historical'")}
    finally:
        db.close()
    validate(manifest, records)
    for entry in manifest["cases"]:
        if entry["label"] == "uncertain" or partition not in ("all", entry["partition"]):
            continue
        family = entry["family"]
        raw, repo = records[family]
        row = json.loads(raw)
        if not (root / (repo_digest(repo) + ".git")).is_dir():
            raise ValueError("Missing archive")
        archive = Archive(root, repo)
        proof = row["proof"]
        objects = row["objects"]
        test = archive.git("cat-file", "blob", objects["test"])
        if (any(proof[k] != row[k] for k in ("path", "old", "fix"))
                or min(proof["red"], proof["green"]) < 2 or not proof["names"] or digest(test) != proof["blob"]
                or not all(n.encode() in test for n in proof["names"]) or not row["criteria"]):
            raise ValueError("Incomplete paired proof")
        pair = small_production_pair(archive, row) if production else None
        if production and not pair:
            continue
        for side in ("old", "fix"):
            path = row["path"]
            patch = archive.git("cat-file", "blob", objects[side]).decode()
            files = {path: patch}
            # Multi-file evidence must include the complete production unit on both sides.
            for other in proof.get("files", []):
                if other != path:
                    diff = archive.diff(row["base"], row[side], other)
                    if diff:
                        files[other] = diff.decode()
            case = dict(files=pair[side] if pair else files, intent="Review the supplied change.")
            if profile in ("v1", "context"):
                case["review_guide"] = archive.guide(row[side], path, patch)
            yield dict(family=family, partition=entry["partition"], side=side, target=path,
                       severity=row["severity"], criteria=row["criteria"], label=entry["label"], case=case)


def score(item, issues):
    hits = [i for i in issues if i["relevant_file"] == item["target"] and verified_match(
        item["criteria"], i["issue_header"] + " " + i["issue_content"])]
    if item["side"] == "fix":
        passed = not issues
    elif item["label"] == "catch":
        passed = bool(hits)
    else:
        passed = not hits
    return dict(passed=passed, detected=bool(hits), blockers=len(issues), evidence=issues)


def measure(profile, item, queued):
    case = item["case"]
    times = []

    def review(role):
        rules = role_rules(role, case["files"]) if profile == "v1" else ""
        report = run(case, rules, role=role, functional_prompt=PROMPTS[profile])
        worker.validate_coverage(report)
        for f in report["review"]["key_issues_to_review"]:
            finding = RawRemoteFinding.model_validate(f, strict=True)
            if finding.relevant_file not in case["files"] or not 1 <= finding.start_line <= finding.end_line:
                raise ValueError("Invalid finding location")
        return report

    # Manual replays can share the five slots, behind every foreground review.
    def background(_):
        return worker.admission(4)

    if profile == "v1":
        report = assess({"scope": "full"}, list(case["files"]), review, background)
        times = [p["wait"] for p in report["audit"]["passes"]]
    else:
        with worker.admission(4):
            times.append(time.monotonic() - queued)
            report = review("general")
    issues = [i for i in report["review"]["key_issues_to_review"] if i["severity"] in BLOCKING]
    return dict(**score(item, issues), seconds=round(time.monotonic() - queued, 3),
                wait=round(max(times), 3), passes=len(times), chunks=report["coverage"]["total_chunks"])


def wave(items, profile, width, output, repeat, fingerprint):
    if not items or width not in (1, 3, 5, 10) or repeat < 1:
        raise ValueError("Invalid experiment")
    done = set()
    if output.exists():
        for line in output.read_text().splitlines():
            row = json.loads(line)
            if row["fingerprint"] != fingerprint or row["width"] != width or row["profile"] != profile:
                raise ValueError("Different experiment in output")
            done.add((row["family"], row["side"], row["iteration"]))
    with output.open("a") as out, ThreadPoolExecutor(max_workers=width) as pool:
        for iteration in range(1, repeat + 1):
            order = list(items)
            random.Random(iteration).shuffle(order)
            pending = [i for i in order if (i["family"], i["side"], iteration) not in done]
            for start in range(0, len(pending), width):
                batch = pending[start:start + width]
                queued = time.monotonic()
                jobs = [(item, pool.submit(measure, profile, item, queued)) for item in batch]
                for item, future in jobs:
                    result = future.result()
                    meta = {k: item[k] for k in ("family", "partition", "side", "severity", "label")}
                    row = dict(**meta, **result, profile=profile, fingerprint=fingerprint,
                               iteration=iteration, width=width, batch=len(batch))
                    print(json.dumps(row), file=out, flush=True)
                print(profile, iteration, start + len(batch), len(pending), round(time.monotonic() - queued, 2),
                      flush=True)


def metrics(rows):
    """Count complete pairs only. Lexical matches still need independent adjudication."""
    if not rows or len({r["profile"] for r in rows}) != 1:
        raise ValueError("Expected one profile")
    durations = sorted(r["seconds"] for r in rows)
    old = [r for r in rows if r["side"] == "old"]
    fixed = [r for r in rows if r["side"] == "fix"]
    groups = {}
    for row in rows:
        key = row["family"], row["iteration"]
        if row["side"] in groups.setdefault(key, {}):
            raise ValueError("Duplicate observation")
        groups[key][row["side"]] = row
    if not all(set(pair) == {"old", "fix"} for pair in groups.values()):
        raise ValueError("Incomplete paired sample")
    targets = [r for r in old if r["label"] == "catch"]
    noise = [r for r in old if r["label"] == "ignore"]
    return dict(observations=len(rows), passes=sum(r["passes"] for r in rows),
                median=statistics.median(durations), p95=durations[math.ceil(.95 * len(rows)) - 1],
                wait=statistics.median(r["wait"] for r in rows),
                matched=[sum(r["detected"] for r in targets), len(targets)],
                noise=[sum(r["detected"] for r in noise), len(noise)],
                blocked_after=[sum(bool(r["blockers"]) for r in fixed), len(fixed)],
                paired=[sum(r["detected"] and not groups[r["family"], r["iteration"]]["fix"]["blockers"]
                            for r in targets), len(targets)])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("profile", choices=PROMPTS)
    parser.add_argument("--partition", choices=["development", "audit", "all"], default="development")
    parser.add_argument("--width", type=int, default=5)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--production", action="store_true", help="Replay small pairs with all production diffs")
    args = parser.parse_args()
    if args.profile in ("context", "trace") and args.partition != "development":
        parser.error("Experimental variants are restricted to development data")
    if not os.getenv("BABYSIT_BENCH_BUDGET"):
        parser.error("A finite BABYSIT_BENCH_BUDGET file is required")
    os.umask(0o077)
    payload = args.manifest.read_bytes()
    items = list(fixtures(worker.HOME / "corpus", json.loads(payload), args.profile, args.partition,
                          production=args.production))
    if args.production:
        payload += b":production"
    random.Random(42).shuffle(items)
    if args.limit is not None:
        if not 1 <= args.limit <= len(items):
            parser.error("Limit must fit the sample")
        items = items[:args.limit]
    ident = digest(payload + PROMPTS[args.profile].encode() + str((args.partition, args.limit,
                   os.environ.get("PR_AGENT_CODEX_MODEL", "gpt-6.2-sol"))).encode())
    wave(items, args.profile, args.width, args.output, args.repeat, ident)


if __name__ == "__main__":
    main()
