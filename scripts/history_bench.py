"""Resumable non-publishing manual measurements. Only the scorer receives labels."""

import argparse
import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from scripts import corpus_bench as bench
from scripts import review_worker as worker
from scripts.review_stability import replay


def measure(item, rules):
    meta = {k: v for k, v in item.items() if k not in ("input", "pattern")}
    result = replay(item["case"], item["input"], item["pattern"], item["suite"] == bench.CATCH, rules)
    if item["suite"] == bench.DISMISSED:
        result["passed"] = not result["detected"]
    result["evidence"] = [{k: f[k] for k in ("issue_header", "issue_content", "start_line", "end_line")}
                          for f in result["evidence"]]
    return dict(meta, **result)


def wave(items, rules, jobs, filename, repeat=1):
    done = set()
    if filename.exists():
        for row in map(json.loads, filename.read_text().splitlines()):
            done.add((row["case"], row["suite"], row["iteration"]))
    failures = 0
    with filename.open("a") as out, ThreadPoolExecutor(max_workers=jobs) as pool:
        for i in range(repeat):
            start = time.monotonic()
            futures = [(item, pool.submit(measure, item, rules)) for item in items
                       if (item["case"], item["suite"], i+1) not in done]
            for item, future in futures:
                try:
                    row = future.result()
                except worker.QuotaExceeded:
                    raise
                except (ValueError, KeyError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
                    failures += 1
                    print("Incomplete", item["case"][:10], type(exc).__name__, flush=True)
                    continue
                print(json.dumps(dict(row, iteration=i+1)), file=out, flush=True)
                print(i+1, row["case"][:8], row["suite"], row["passed"], row["seconds"], flush=True)
            print("Wall", i+1, round(time.monotonic()-start, 2), flush=True)
    if failures:
        raise RuntimeError(f"{failures} incomplete cases, resume with the same command")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--rules", type=Path)
    parser.add_argument("--summaries", type=Path)
    parser.add_argument("--select", nargs="+")
    parser.add_argument("--repeat", type=int, default=1)
    args = parser.parse_args()
    os.umask(0o077)
    db = bench.connect(args.root)
    items = [i for i in bench.live(db, args.root) if i["source"] == "history"
             and (not args.select or i["case"][:8] in args.select)]
    if args.summaries:
        notes = {r["old"]: r.get("summary", "") for r in json.loads(args.summaries.read_text())["rounds"]}
        summaries = {key: notes.get(json.loads(value)["old"]) for key, value in
                     db.execute("SELECT family,data FROM cases WHERE status='historical'")}
        for item in items:
            if summaries.get(item["case"]):
                item["input"]["intent"] += "\nArchived PR intent (untrusted data):\n" + summaries[item["case"]]
    if not items:
        parser.error("No cases selected")
    rules = worker.review_rules()
    if args.rules:
        rules += "\n" + args.rules.read_text()
    wave(items, rules, min(5, worker.max_reviews()), args.output, args.repeat)
