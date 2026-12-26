"""Independent PR-Agent passes with one auditable outcome for a review request."""

import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import PurePosixPath

from pr_agent.algo.ai_handlers.business_context import related
from pr_agent.algo.ai_handlers.codex_context import Sources

PROSE = re.compile(r"\.(?:md|mdx|adoc|txt|rst)$", re.IGNORECASE)
HIGH = re.compile(
    r"loan|interest|money|ledger|accounting|payment|repayment|accrual|permission|auth|security|"
    r"transaction|migration|liquibase|concurren|lockservice|replay|recalculat|balance|credit|debit|"
    r"transfer|currency|deposit|withdraw|rounding|changelog|\.sql$", re.IGNORECASE,
)
VIEW = re.compile(r"\.(?:css|scss|html|vue|jsx|tsx|svg)$", re.IGNORECASE)
TEST = re.compile(r"/tests?/|(?:test|spec)(?:s)?\.", re.IGNORECASE)
BLOCKING = {"critical", "major"}
ROLES = {
    "general": "Trace the main user operation through its real callers against the ticket.",
    "domain": "Independently work one realistic transaction from prior state through the write and read-back.",
    "final": "Recheck the single most consequential operation independently for a missed blocker.",
}


def role_rules(role, paths=()):
    names = " ".join(p.lower() for p in paths if not PROSE.search(p) and not TEST.search(p))
    focus = [ROLES[role]]
    if re.search(r"loan|amount|product|interest|money|ledger|account|payment|credit|debit|transfer|saving", names):
        focus.append("Money: reconcile principal, fees and accrued amounts before and after the operation. "
                     "Reconcile an existing posting with a subsequent schedule update. "
                     "Distinguish actual from scheduled events.")
    if re.search(r"api|request|serializ|command|validat|resource|controller|dto|schema|product", names):
        focus.append("API: follow a client payload from parsing to persistence. Distinguish omission, explicit "
                     "clearing and invalid types only when they can silently overwrite stored values. "
                     "Check whether the old guard rejected a conversion indistinguishable from a deliberate clear.")
    if re.search(r"state|status|record|revision|approv|workflow|form|save|edit|submit|replay|transaction", names):
        focus.append("State: trace which persisted revision governs a decision and which operation owns a pending "
                     "write across normal edits, reopening and retries. Distinguish effective date from write order. "
                     "Follow the commit or approval through a fresh read.")
    focus.append("Use linked excerpts as evidence only. Distinguish what the code enforces from what it assumes. "
                 "Report only critical or major regressions. Give one realistic trigger, changed expression, "
                 "contract and material wrong outcome. Respect caller guarantees and upstream checks. "
                 "Skip rare combinations, harmless validation differences, polish and hypothetical risks. "
                 "Do not inflate severity to fit the threshold. No quota of findings.")
    return "\n".join(focus)


def risk(paths):
    code = [p for p in paths if not PROSE.search(p)]
    if not code:
        return "prose"
    if any(HIGH.search(p) for p in code):
        return "sensitive"
    if all(VIEW.search(p) for p in code):
        return "ui"
    return "logic"


def pinned(repo, sha, paths):
    """Stable anchor excerpts at the reviewed revision, shared by all independent sessions."""
    sources = Sources(repo, sha)
    ordered = sorted(paths, key=lambda p: (
        bool(PROSE.search(p)), bool(TEST.search(p)), not HIGH.search(p), p,
    ))
    changed = []
    for path in ordered:
        if path in sources.files and path in sources.candidates(path):
            changed.append(path)
        if len(changed) >= 6 and sum(bool(TEST.search(p)) for p in changed) >= 2:
            break
    if not changed:
        return {}
    selected = changed[:2]
    selected.extend(p for p in related(ordered, sources.files) if p in sources.candidates(p))
    selected.extend([p for p in changed if TEST.search(p) and p not in selected][:2])
    stems = [PurePosixPath(p).stem for p in changed[:2]]
    for stem in stems:
        for name in (stem + "Test", stem + ".test", stem + "Service", stem.removesuffix("Impl")):
            selected.extend(sources.candidates(name))
    # When a changed interface and its implementation live in different packages,
    # include concrete consumers with a matching symbol even outside the diff.
    for stem in stems:
        if len(stem) < 5:
            continue
        selected.extend(sorted(p for p in sources.files if stem in PurePosixPath(p).stem and
                               p not in selected and not TEST.search(p) and p in sources.candidates(p))[:1])
    selected.extend(changed)
    selected = list(dict.fromkeys(selected))[:6]
    with ThreadPoolExecutor(max_workers=4) as pool:
        return {p: text for p, text in zip(selected, pool.map(sources.read, selected), strict=True)}


def merge(reports, level):
    base = reports[0]
    if len(reports) > 1 and not all(r.get("markdown", "").strip() for r in reports if "markdown" in r):
        raise ValueError("Missing review output")
    audit = base["audit"]
    rows = []
    issues = {}
    authors = {}
    severity = ["nit", "minor", "major", "critical"]
    opened = set()
    for report in reports:
        a = report["audit"]
        if any(a.get(k) != audit.get(k) for k in ("head", "since", "files", "excluded")):
            raise ValueError("Reviewers disagree on coverage")
        opened.update(a["opened"])
        findings = report["review"]["key_issues_to_review"]
        rows.append(dict(report["pass"], findings=len(findings), opened=sorted(a["opened"]),
                         mode=a.get("mode", "standard"), effort=a.get("effort"),
                         blockers=sum(item["severity"] in BLOCKING for item in findings)))
        for item in findings:
            key = (item["relevant_file"], item["start_line"], item["issue_header"].casefold(),
                   " ".join(item["trigger"].casefold().split()))
            authors.setdefault(key, {})[report["pass"]["role"]] = item["severity"]
            if key not in issues or severity.index(item["severity"]) > severity.index(issues[key]["severity"]):
                issues[key] = item
    # Apply the threshold after reconciliation so dissent on a blocker remains auditable.
    visible = {key: item for key, item in issues.items() if item["severity"] in BLOCKING}
    suppressed = len(issues) - len(visible)
    issues = visible
    audit.update(risk=level, passes=rows, opened=sorted(opened), issue_roles=[authors[key] for key in issues],
                 model=audit.get("model") or os.environ.get("PR_AGENT_CODEX_MODEL", "gpt-6.2-sol"))
    # Keep every distinct counterexample even when multiple reports point to one line.
    # This avoids marking two independent diagnoses resolved with a single label.
    base["review"]["key_issues_to_review"] = list(issues.values())
    if len(reports) > 1 or suppressed:
        lines = ["### Independent reviews · " + ", ".join(r["role"] for r in rows)]
        lines.extend(
            f"- **{item['severity']}** · {item['relevant_file']}:{item['start_line']} · "
            f"{item['issue_header']} — {item['issue_content']}\n  {item['fix']}"
            for item in issues.values()
        )
        base["markdown"] = "\n".join(lines + ([] if issues else ["No findings."]))
    return base


def assess(req, paths, run, admission):
    level = risk(paths)
    complete = req["scope"] != "incremental"
    v3 = req.get("policy") == 4
    dual = req["scope"] == "challenge" if v3 else complete and level in ("logic", "sensitive")

    def review(role):
        priority = {"general": int(req.get("round", 1) > 1), "domain": 2, "final": 3}[role]
        queued = time.monotonic()
        with admission(priority):
            start = time.monotonic()
            report = run(role)
            report["pass"] = dict(role=role, wait=round(start - queued, 3),
                                  seconds=round(time.monotonic() - start, 3))
            return report

    if dual:
        with ThreadPoolExecutor(max_workers=2) as pool:
            reports = list(pool.map(review, ("general", "domain")))
    else:
        reports = [review("general")]
    if not v3 and complete and level == "sensitive" and not any(
        item["severity"] in BLOCKING for r in reports for item in r["review"]["key_issues_to_review"]
    ):
        reports.append(review("final"))
    if v3 and dual:
        # Both sessions judge every ID. Preserve an upheld objection from either session.
        decisions = {}
        for report in reports:
            for decision in report["review"]["disputes"]:
                if decision["id"] not in decisions or decision["verdict"] == "upheld":
                    decisions[decision["id"]] = decision
        reports[0]["review"]["disputes"] = list(decisions.values())
    return merge(reports, level)
