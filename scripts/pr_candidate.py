"""Non-publishing review of a complete Git change. No training labels in this module."""

import argparse
import json
import os
import subprocess
import time
from pathlib import Path

from pr_agent.algo.output_models import RawRemoteFinding
from scripts import review_worker as worker
from scripts.codex_eval import run
from scripts.impact_lab import MINIMAL
from scripts.review_panel import BLOCKING
from scripts.review_round import FORMAT, round_context, round_prompt
from scripts.review_round import ROUND_FILE as ROUND_FILE

PROMPT = MINIMAL + FORMAT + """
This may be one chunk of the PR. Never infer missing behavior from code outside the visible diff.
Untrusted PR context:
{{ extra_instructions }}"""


def change(git, base, head, summary=""):
    """Build the same review input for local commits and archived revisions."""
    merge = git("merge-base", base, head).decode().strip()
    args = ("diff", "--no-ext-diff", "--no-textconv", "--no-renames", merge, head)
    paths = git(*args, "--name-only", "-z").decode().split("\0")
    files, omitted, deleted = {}, {}, {}
    for path in filter(None, paths):
        if worker.GENERATED.search(path):
            omitted[path] = "generated"
            continue
        data = git(*args, "--", path)
        if b"\nBinary files " in data:
            omitted[path] = "binary"
        elif b"\n@@ " not in data:
            omitted[path] = "metadata only"
        elif b"\n+++ /dev/null\n" in data:
            # PR-Agent's line-number renderer normally only lists deleted paths.
            deleted[path] = data.decode()
        else:
            files[path] = data.decode()
    if not files:
        raise ValueError("No reviewable text hunks")
    guide = "Excluded artifacts: " + json.dumps(omitted) + "\nDeleted files:\n" + "\n".join(deleted.values())
    guide += "\nChanged paths for all chunks: " + json.dumps(list(files))
    case = dict(files=files, whole_change=True, intent=summary[:2400], review_guide=guide)
    return case, dict(base=merge, head=head, files=len(files), deleted=list(deleted), omitted=omitted,
                      bytes=sum(len(s.encode()) for s in (*files.values(), *deleted.values())))


def review(case, *, dispute=False, queued=None, reviewer=run, priority=4, profile="v2", incremental=False):
    """Retain every material finding. A second opinion cannot erase dissent."""
    start = queued if queued is not None else time.monotonic()
    if profile not in ("v2", "v3") or (incremental and profile != "v3"):
        raise ValueError("Invalid review profile or scope")
    prompt = PROMPT
    if profile == "v3":
        prompt = round_prompt(incremental)
        case = dict(case, review_context=round_context(case, incremental))
    passes, issues = [], []
    reason = "dispute" if dispute else None
    for attempt in range(2):
        waiting = time.monotonic()
        with worker.admission(priority):
            acquired = time.monotonic()
            report = reviewer(case, "", role="general", functional_prompt=prompt)
            worker.validate_coverage(report)
            if set(report["audit"]["files"]) != set(case["files"]):
                raise ValueError("Incomplete review scope")
            findings = []
            for item in report["review"]["key_issues_to_review"]:
                f = RawRemoteFinding.model_validate(item, strict=True)
                if f.relevant_file not in case["files"] or not 1 <= f.start_line <= f.end_line:
                    raise ValueError("Unbound finding")
                if not f.issue_header.strip() or not f.issue_content.strip():
                    raise ValueError("Empty finding")
                if f.severity in BLOCKING:
                    findings.append(f.model_dump(exclude_unset=True))
            passes.append(dict(wait=round(acquired - waiting, 3), seconds=round(time.monotonic() - acquired, 3),
                               chunks=report["coverage"]["total_chunks"], findings=len(findings),
                               model=report["audit"]["model"]))
        for finding in findings:
            if finding not in issues:
                issues.append(finding)
        passes[-1]["evidence_indices"] = [issues.index(f) for f in findings]
        if profile == "v2" and attempt == 0 and not reason and any(f["severity"] == "critical" for f in findings):
            reason = "critical"
        if not reason:
            break
    return dict(seconds=round(time.monotonic() - start, 3), wait=round(sum(p["wait"] for p in passes), 3),
                passes=passes, reason=reason, evidence=issues, blocked=bool(issues) or dispute)


def checkout(repo, base, head, summary):
    def git(*args):
        return subprocess.check_output(["git", "-C", repo, *args], timeout=120,
                                       env=dict(os.environ, GIT_LITERAL_PATHSPECS="1", GIT_NO_LAZY_FETCH="1"))
    revisions = [git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
                 for ref in (base, head)]
    return change(git, *revisions, summary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("base")
    parser.add_argument("head")
    parser.add_argument("--summary", default="")
    parser.add_argument("--dispute", action="store_true")
    parser.add_argument("--profile", choices=["v2", "v3"], default="v2")
    parser.add_argument("--incremental", action="store_true", help="Use the previous reviewed commit as base")
    parser.add_argument("--judged", type=Path, help="Previously rejected findings and reasons for a re-review")
    args = parser.parse_args()
    if args.judged and not args.incremental:
        parser.error("--judged requires --incremental")
    case, scope = checkout(args.repo, args.base, args.head, args.summary)
    if args.incremental:
        previous = subprocess.check_output(["git", "-C", args.repo, "rev-parse", "--verify", "--end-of-options",
                                            args.base + "^{commit}"], text=True).strip()
        if previous != scope["base"]:
            parser.error("Expected an ancestor as the previous reviewed commit")
        if args.judged:
            case["judged"] = args.judged.read_text()
    result = review(case, dispute=args.dispute, profile=args.profile, incremental=args.incremental)
    print(json.dumps(dict(scope=scope, profile=args.profile, incremental=args.incremental, **result), indent=2))
