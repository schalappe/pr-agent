"""Independent, unlabelled PR repeats or comparable bursts on pinned historical revisions."""

import argparse
import json
import os
from pathlib import Path

from scripts import whole_bench as bench


def fresh_jobs(entries, prior):
    """Exclude reused implementations and all scoring information before review."""
    seen = set(prior["commits"])
    used = set(prior["target"])
    jobs = []
    for entry in entries:
        target = entry["target"]
        scope = entry["scope"]
        if not target or target in used or scope["head"] in seen:
            raise ValueError("Reused implementation")
        used.add(target)
        seen.add(scope["head"])
        case = entry["case"]
        if set(case) != {"files", "intent", "whole_change", "review_guide"} or case["whole_change"] is not True:
            raise ValueError("Expected complete unlabelled change")
        if not case["files"] or len(case["files"]) != scope["files"]:
            raise ValueError("Missing changed files")
        jobs.append(dict(case=case, scope=scope, targets=[]))
    return jobs


def cohort(jobs, size, pinned):
    """Include both sides of any preselected family, then take the shortest other diffs."""
    required = [job for job in jobs if any(t["family"] in pinned for t in job["targets"])]
    if set(pinned) - {t["family"] for job in required for t in job["targets"]}:
        raise ValueError("Missing pinned family")
    if len(required) > size or not 1 <= size <= len(jobs):
        raise ValueError("Invalid cohort size")
    others = sorted((job for job in jobs if job not in required),
                    key=lambda job: (job["scope"]["bytes"], job["scope"]["head"]))
    return required + others[:size - len(required)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--fresh", nargs=2, type=Path, metavar=("SNAPSHOTS", "PRIOR"))
    choice.add_argument("--load", nargs=2, type=Path, metavar=("MANIFEST", "INTENT"))
    parser.add_argument("--pin", action="append", default=[])
    parser.add_argument("--size", type=int, default=10)
    parser.add_argument("--widths", type=int, nargs="+", choices=(1, 3, 5, 10), default=[3, 5, 10])
    args = parser.parse_args()
    if not os.getenv("BABYSIT_BENCH_BUDGET"):
        parser.error("Set an absolute BABYSIT_BENCH_BUDGET file")
    os.umask(0o077)
    args.output.mkdir(parents=True, exist_ok=True)
    if args.fresh:
        entries, prior = (json.loads(p.read_text()) for p in args.fresh)
        bench.wave(fresh_jobs(entries, prior), args.output / "fresh.jsonl", 3, 3)
    else:
        manifest, notes = (json.loads(p.read_text()) for p in args.load)
        jobs = cohort(bench.historical(bench.worker.HOME / "corpus", manifest, notes), args.size, args.pin)
        for width in args.widths:
            print("Wave", width, len(jobs), flush=True)
            bench.wave(jobs, args.output / f"load{width}.jsonl", width, 1)


if __name__ == "__main__":
    main()
