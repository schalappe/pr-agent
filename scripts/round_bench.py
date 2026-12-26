"""Paired replay of the archived review-round instructions through PR-Agent."""

import argparse
import json
import os
import random
from pathlib import Path

from scripts import pr_trials, whole_bench


def phases(jobs, pinned, snapshots):
    # Preserve the previous shuffled order for the full campaign only.
    ordered = list(jobs)
    random.Random(42).shuffle(ordered)
    material = [j for j in jobs if any(t["side"] == "old" and t["label"] == "catch" for t in j["targets"])]
    yield "full", ordered, 5, 1
    yield "repeat", material, 5, 2
    if snapshots:
        yield "branches", snapshots, 3, 3
    cohort = pr_trials.cohort(jobs, 10, pinned)
    for width in (3, 5, 10):
        yield f"load{width}", cohort, width, 1


def slices(root, manifest):
    """Match the original development fixtures, including separate excerpts sharing a revision."""
    lab = whole_bench.lab
    heads = {entry["family"]: entry for entry in manifest["cases"]}
    runs = []
    for item in lab.fixtures(root, manifest, "minimal", "development"):
        case = item["case"]
        files = case["files"]
        # The slice id distinguishes different inputs cut from the same commit.
        scope = dict(base="slice:" + item["family"], head=heads[item["family"]][item["side"]],
                     files=len(files), bytes=sum(len(patch.encode()) for patch in files.values()))
        target = {key: item[key] for key in ("family", "side", "label", "target", "criteria")}
        runs.append(dict(case=dict(case, whole_change=True), scope=scope, targets=[target]))
    random.Random(42).shuffle(runs)
    return runs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("intent", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--pin", action="append")
    parser.add_argument("--slices-only", action="store_true")
    parser.add_argument("--branches", nargs=2, type=Path, metavar=("SNAPSHOTS", "ORIGINAL_PRIOR"))
    parser.add_argument("--profile", choices=["v2", "v3"], default="v3")
    args = parser.parse_args()
    budget = Path(os.environ.get("BABYSIT_BENCH_BUDGET", ""))
    if not budget.is_absolute() or not budget.is_file() or int(budget.read_text()) < 1:
        parser.error("A positive absolute budget file is required")
    os.umask(0o077)
    args.output.mkdir(parents=True, exist_ok=True)
    root = whole_bench.worker.HOME / "corpus"
    manifest = json.loads(args.manifest.read_text())
    if args.slices_only:
        if args.branches or args.pin:
            parser.error("The excerpt comparison uses only development fixtures")
        group = slices(root, manifest)
        whole_bench.wave([dict(job, profile=args.profile) for job in group], args.output / "slices.jsonl", 5, 1)
        return
    if not args.pin:
        parser.error("Pin the critical family for the load comparison")
    jobs = whole_bench.historical(root, manifest, json.loads(args.intent.read_text()))
    snapshots = []
    if args.branches:
        snapshots = pr_trials.fresh_jobs(*(json.loads(path.read_text()) for path in args.branches))
    for name, group, width, repeat in phases(jobs, args.pin, snapshots):
        print("Phase", name, len(group), width, repeat, flush=True)
        whole_bench.wave([dict(job, profile=args.profile) for job in group],
                         args.output / f"{name}.jsonl", width, repeat)


if __name__ == "__main__":
    main()
