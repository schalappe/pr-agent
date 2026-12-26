"""Locate earlier merged edits touched by later fixes. Git attribution is a lead, not a proof."""

import argparse
import json
import os
import re
import subprocess
from collections import Counter
from pathlib import Path

from scripts.history_export import SOURCE, TEST
from scripts.history_replay import UNIT, UNSUPPORTED, git
from scripts.review_corpus import digest, sha


def pull(subject):
    match = re.search(r"\(#(\d+)\)$|^Merge pull request #(\d+) ", subject)
    return int(match[1] or match[2]) if match else None


def origins(repo, tip, limit):
    log = git(repo, "log", "--first-parent", "--format=%H %s", sha(tip)).decode().splitlines()
    numbers = {row[:40]: pull(row[41:]) for row in log}
    for line in log[:limit]:
        fix = line[:40]
        if not numbers[fix] or not re.match(r"fix\b|Merge pull request #\d+ from [^/]+/fix/", line[41:]):
            continue
        parent = git(repo, "rev-parse", fix + "^1").decode().strip()
        paths = git(repo, "diff", "--name-only", parent, fix).decode().splitlines()
        tests = [p for p in paths if TEST.search(p) and SOURCE.search(p) and not UNSUPPORTED.search(p)]
        if not tests:
            continue
        for path in paths:
            if TEST.search(path) or not SOURCE.search(path) or UNSUPPORTED.search(path):
                continue
            patch = git(repo, "diff", "--no-ext-diff", "--no-textconv", "-U0", parent, fix, "--", path)
            ranges = [(int(m[1]), int(m[2] or 1)) for m in re.finditer(rb"^@@ -(\d+)(?:,(\d+))? ", patch, re.MULTILINE)]
            ranges = [(start, size) for start, size in ranges if size and start]
            if not ranges:
                continue
            selectors = [arg for start, size in ranges[:12] for arg in ("-L", f"{start},+{size}")]
            try:
                lines = git(repo, "blame", "--first-parent", "--line-porcelain", *selectors, parent, "--", path)
            except subprocess.CalledProcessError:
                continue
            prior = Counter(m[1].decode() for m in re.finditer(rb"^([a-f0-9]{40}) \d+ \d+", lines, re.MULTILINE))
            for old, overlap in prior.most_common():
                if numbers.get(old) and numbers[old] != numbers[fix]:
                    yield dict(old=old, fix=fix, parent=parent, path=path, tests=tests, overlap=overlap,
                               origin=numbers[old], repair=numbers[fix])


def selection(repo, leads):
    for r in leads:
        path = r["path"]
        tests = [t for t in r["tests"] if (UNIT.fullmatch(t) and path.startswith("frontend/src/")) or
                 ("/src/test/java/" in t and t.endswith("Test.java") and Path(path).stem in Path(t).stem
                  and "Postgres" not in t and path.split("/src/")[0] == t.split("/src/")[0])]
        if not tests or git(repo, "diff", "--name-only", r["old"], r["parent"], "--", path):
            continue
        yield dict(r, tests=tests, findings=[dict(path=path, disposition="corrected", touched=True)])


def save(db, target, records, proofs=()):
    verified = {(p["old"], p["fix"], p["path"]): p for p in proofs}
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS origin_leads(id TEXT PRIMARY KEY, target TEXT, data TEXT)")
        for row in records:
            original = f"{target}#{row['origin']}"
            prior = db.execute("SELECT data FROM history WHERE target=?", (original,)).fetchone()
            observed = [json.loads(c[0]) for c in db.execute("SELECT data FROM cases WHERE target=?", (original,))]
            flagged = any(c.get("path") == row["path"] for c in observed)
            if prior:
                flagged |= row["path"] in json.loads(prior[0])["flagged"]
            evidence = "prior_report_on_file" if flagged else "no_record" if not prior else "needs_reproduction"
            proof = verified.get((row["old"], row["fix"], row["path"]))
            if proof and proof["test"] in row["tests"] and proof["red"] >= 2 and proof["green"] >= 2:
                row = dict(row, reproduction=proof)
                if proof.get("parent_reproduced"):
                    evidence = "predates_suspected_origin"
                elif evidence == "needs_reproduction":
                    evidence = "inspect_prior_review"
            key = digest(target, row["old"], row["fix"], row["path"])
            db.execute("INSERT OR REPLACE INTO origin_leads VALUES(?,?,?)",
                       (key, original, json.dumps(dict(row, evidence=evidence))))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("tip")
    parser.add_argument("output", type=Path)
    parser.add_argument("--limit", type=int, default=300)
    parser.add_argument("--selection", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    leads = list(origins(args.repo, args.tip, args.limit))
    with args.output.open("x") as stream:
        json.dump(leads, stream)
    if args.selection:
        with args.selection.open("x") as stream:
            json.dump(dict(rounds=list(selection(args.repo, leads))), stream)
    print(len(leads), "leads from", len({item['repair'] for item in leads}), "fix PRs")
