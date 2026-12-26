"""Nonpublishing, paired review benchmark. Run with python -m scripts.review_stability OUTPUT.jsonl."""

import argparse
import difflib
import json
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from scripts import review_worker as worker
from scripts.codex_eval import run
from scripts.review_panel import BLOCKING, assess, role_rules

# Synthetic regression controls. Never pass labels or expected patterns to the model.
CASES = (
    ("dates", "LoanInterest.ts", "A holiday moves a due date later. A late refresh must return the interest "
     "already charged between the old and new date, including when today precedes the new date. "
     "Integer day indices, oldDue <= today, oldDue <= newDue. Return whole days to credit.",
     "export function creditDays(oldDue: number, newDue: number, today: number) {\n"
     "  return Math.max(0, Math.min(today, newDue) - oldDue);\n}\n",
     "Math.min(today, newDue)", "newDue", r"today|before|early|overcredit|over.credit|future"),
    ("migration", "migration/Install.ts", "Only the first installation needs a time zone. "
     "An existing database must retain its stored zone on restart, including when no setting was supplied. "
     "Both parameters, when defined, are validated nonempty zone identifiers.",
     "export function zone(stored?: string, configured?: string) {\n"
     "  if (stored) return stored;\n  if (!configured) throw Error('missing zone');\n  return configured;\n}\n",
     "  if (stored) return stored;\n", "", r"stored|existing|restart|overwrite|replac|persist"),
    ("choice", "ProductChoice.ts", "A refused save must take the user to the missing decision. "
     "Yes and No are both valid answers. No other validation is required here.",
     "export function missingChoice(choice: boolean | undefined) {\n  return choice === undefined;\n}\n",
     "choice === undefined", "!choice", r"false|negative|falsy|\bno\b"),
)


def fixture(spec, broken):
    number, path, intent, fixed, good, bad, pattern = spec
    source = fixed.replace(good, bad) if broken else fixed
    diff = "".join(difflib.unified_diff([], source.splitlines(True), "/dev/null", "b/" + path))
    patch = f"diff --git a/{path} b/{path}\nnew file mode 100644\n" + diff
    return dict(files={path: patch}, intent=intent), pattern


def evaluate(spec, broken, rules):
    case, pattern = fixture(spec, broken)
    return replay(spec[0], case, pattern, broken, rules)


def replay(name, case, pattern, broken, rules, admission=None):
    req = dict(scope="full", round=1)
    start = time.monotonic()

    retries = {}

    def check(role):
        for attempt in range(2):
            try:
                report = run(case, rules + "\n" + role_rules(role, case["files"]), role=role)
                worker.validate_coverage(report)
                return report
            except subprocess.CalledProcessError:
                # A malformed CLI response must never become a clean review. Retry this pass only.
                # QuotaExceeded is a separate exception and propagates immediately.
                if attempt:
                    raise
                retries[role] = 1

    report = assess(req, list(case["files"]), check, admission or (lambda _: worker.admission(4)))
    for entry in report["audit"]["passes"]:
        if entry["role"] in retries:
            entry["retries"] = 1
    blockers = [f for f in report["review"]["key_issues_to_review"] if f["severity"] in BLOCKING]
    found = set()
    for f, roles in zip(report["review"]["key_issues_to_review"], report["audit"]["issue_roles"], strict=True):
        text = " ".join(f[k] for k in ("issue_header", "issue_content", "trigger"))
        if callable(pattern):
            match = pattern(f, text)
        else:
            match = re.search(pattern, text, re.IGNORECASE)
        if match:
            found.update(role for role, severity in roles.items() if severity in BLOCKING)
    hit = bool(found)
    return dict(case=name, defective=broken, detected=hit, blockers=len(blockers), found=sorted(found),
                model=report["audit"]["model"],
                passed=hit if broken else not blockers, seconds=round(time.monotonic() - start, 2),
                passes=report["audit"]["passes"], evidence=blockers)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--repeat", type=int, default=3)
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("repeat must be positive")
    rules = worker.review_rules()
    with args.output.open("x") as output, ThreadPoolExecutor(max_workers=worker.max_reviews()) as pool:
        for iteration in range(1, args.repeat + 1):
            jobs = [pool.submit(evaluate, spec, broken, rules) for spec in CASES for broken in (True, False)]
            for job in jobs:
                data = job.result()
                print(json.dumps(dict(iteration=iteration, **data)), file=output, flush=True)
                print(iteration, data["case"], data["defective"], data["passed"], data["seconds"], flush=True)


if __name__ == "__main__":
    main()
