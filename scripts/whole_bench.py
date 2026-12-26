"""Replay each PR revision once, even when multiple diagnoses share it."""

import argparse
import json
import os
import random
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from scripts import impact_lab as lab
from scripts import pr_candidate as candidate
from scripts import review_worker as worker
from scripts.review_corpus import Archive


def historical(root, manifest, notes):
    db = sqlite3.connect((root / "corpus.db").as_uri() + "?mode=ro", uri=True)
    try:
        records = {k: (v, t.split("#")[0]) for k, v, t in db.execute(
            "SELECT family,data,target FROM cases WHERE status='historical'")}
    finally:
        db.close()
    lab.validate(manifest, records)
    jobs = {}
    for entry in manifest["cases"]:
        if entry["label"] == "uncertain":
            continue
        key = entry["family"]
        raw, repo = records[key]
        row = json.loads(raw)
        archive = Archive(root, repo)
        for side in ("old", "fix"):
            job_id = (repo, row["base"], row[side])
            if job_id not in jobs:
                case, scope = candidate.change(archive.git, row["base"], row[side], notes.get(row["old"], ""))
                jobs[job_id] = dict(case=case, scope=scope, targets=[])
            job = jobs[job_id]
            if row["path"] not in job["case"]["files"]:
                raise ValueError("Missing scored file")
            job["targets"].append(dict(family=key, label=entry["label"], side=side,
                                       target=row["path"], criteria=row["criteria"]))
    return list(jobs.values())


def measure(job, start):
    result = candidate.review(job["case"], queued=start, profile=job.get("profile", "v2"))
    scores = []
    for item in job["targets"]:
        matched = lab.score(item, result["evidence"])["detected"]
        scores.append(dict(family=item["family"], side=item["side"], label=item["label"], match=matched))
    return dict(scope=job["scope"], scores=scores, **result)


def wave(jobs, filename, width, repeat):
    if not jobs or width < 1 or repeat < 1:
        raise ValueError("No experiment requested")
    paths = [Path(__file__), Path(candidate.__file__), Path(lab.__file__), Path(worker.__file__),
             Path(__file__).with_name("codex_eval.py"),
             Path(__file__).resolve().parents[1] / "pr_agent/commands/pr_reviewer.py"]
    if any(job.get("profile") == "v3" for job in jobs):
        paths.extend([candidate.ROUND_FILE, Path(__file__).with_name("review_round.py")])
    version = [lab.digest(path.read_bytes()) for path in paths]
    model = os.getenv("PR_AGENT_CODEX_MODEL", "gpt-6.2-sol")
    fingerprint = lab.digest(json.dumps([version, model, width, jobs], sort_keys=True).encode())
    scopes = {(job["scope"]["base"], job["scope"]["head"]) for job in jobs}
    if len(scopes) != len(jobs):
        raise ValueError("Duplicate revision")
    done = set()
    if filename.exists():
        for row in map(json.loads, filename.read_text().splitlines()):
            if row["fingerprint"] != fingerprint:
                raise ValueError("Mismatched experiment")
            identity = (row["scope"]["base"], row["scope"]["head"], row["iteration"])
            if identity in done or identity[:2] not in scopes or not 1 <= identity[2] <= repeat:
                raise ValueError("Invalid or duplicate receipt")
            done.add(identity)
    errors = 0
    with filename.open("a") as out, ThreadPoolExecutor(max_workers=width) as pool:
        for iteration in range(1, repeat + 1):
            order = [j for j in jobs if (j["scope"]["base"], j["scope"]["head"], iteration) not in done]
            random.Random(iteration).shuffle(order)
            for i in range(0, len(order), width):
                batch = order[i:i + width]
                start = time.monotonic()
                futures = {pool.submit(measure, job, start): job for job in batch}
                for future in as_completed(futures):
                    try:
                        result = future.result()
                    except worker.QuotaExceeded:
                        raise
                    except Exception as exc:
                        print("Incomplete", futures[future]["scope"]["head"][:9], type(exc).__name__, str(exc)[:155])
                        errors += 1
                        continue
                    row = dict(iteration=iteration, width=width, batch=len(batch), fingerprint=fingerprint, **result)
                    row["profile"] = futures[future].get("profile", "v2")
                    print(json.dumps(row), file=out, flush=True)
                    print("Done", iteration, row["scope"]["head"][:9], row["seconds"], len(row["passes"]),
                          len(row["evidence"]), flush=True)
    if errors:
        raise RuntimeError(f"{errors} failed reviews, resume after checking input or availability")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("intent", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--width", type=int, choices=[1, 3, 5, 10], default=5)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    if not os.getenv("BABYSIT_BENCH_BUDGET") or args.repeat < 1 or (args.limit is not None and args.limit < 1):
        parser.error("A finite budget and positive iteration count are required")
    os.umask(0o077)
    jobs = historical(worker.HOME / "corpus", json.loads(args.manifest.read_text()),
                      json.loads(args.intent.read_text()))
    print("Inventory", len(jobs), sum(len(j["targets"]) for j in jobs), flush=True)
    random.Random(42).shuffle(jobs)
    wave(jobs[:args.limit], args.output, args.width, args.repeat)
