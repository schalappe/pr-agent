"""Nonpublishing replay of a GitHub change. Uses the same reader and CLI as the queue."""

import argparse
import json
from pathlib import Path

from scripts.review_worker import api, execute

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("repo")
    parser.add_argument("number", type=int)
    parser.add_argument("output", type=Path)
    parser.add_argument("--deep", action="store_true")
    parser.add_argument("--since")
    args = parser.parse_args()
    pr = api(args.repo, f"pulls/{args.number}")
    base, head = pr["base"]["sha"], pr["head"]["sha"]
    common = api(args.repo, f"compare/{base}...{head}")["merge_base_commit"]["sha"]
    request = dict(
        policy=4,
        sha=head,
        base=base,
        mergeBase=common,
        scope="incremental" if args.since else "full",
        since=args.since,
        mode="deep" if args.deep else "standard",
        context="",
        number=args.number,
        repo=args.repo,
    )
    report = execute(args.repo, args.number, request, publish=False)
    with args.output.open("x") as output:
        json.dump(report, output)
    print(f"Files sent: {len(report['audit']['files'])}, sources opened: {len(report['audit']['opened'])}")
