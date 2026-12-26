import base64
import json

import pytest

from scripts import codex_reviews as jobs


def test_restrict_to_current_same_repo_draft():
    pr = {"state": "open", "draft": True, "head": {"sha": "abc", "repo": {"full_name": "org/project"}}}
    assert jobs.eligible(pr, "abc", "org/project")
    assert not jobs.eligible(pr, "def", "org/project")
    assert not jobs.eligible(pr, "abc", "fork/project")
    assert not jobs.eligible(dict(pr, draft=False), "abc", "org/project")
    assert not jobs.eligible(dict(pr, state="closed"), "abc", "org/project")


def test_report_round_trip_and_partial_rejection():
    coverage = dict(total_chunks=1, failed_chunks=0, files_not_reviewed=[], files_partially_reviewed=[])
    report = {"coverage": coverage, "review": {"key_issues_to_review": []}}
    assert json.loads(base64.b64decode(jobs.encode_report(report))) == report
    for changes in (dict(total_chunks=0), dict(failed_chunks=1), dict(files_not_reviewed=["f"]),
                    dict(files_partially_reviewed=["f"])):
        with pytest.raises(ValueError):
            jobs.encode_report(dict(report, coverage=coverage | changes))
    for issues in (None, [{}], [{"issue_content": "x"*65000}]):
        with pytest.raises(ValueError):
            jobs.encode_report(dict(report, review={"key_issues_to_review": issues}))


def test_only_exact_operator_requests(monkeypatch):
    sha = "a"*40
    body = f"<!-- babysitpr:v1 {sha} requested -->"
    job = dict(id=45, issue_url="https://api.github.com/repos/org/project/issues/42",
               user={"login": "owner"}, body=body)
    comments = [job, dict(job, user={"login": "visitor"}), dict(job, body="quote "+body)]
    calls = []

    def api(path, *args):
        if not args:
            return comments
        calls.append((path, args))
        job["body"] = args[-1].removeprefix("body=")

    monkeypatch.setenv("REVIEW_OPERATOR", "owner")
    monkeypatch.setattr(jobs, "api", api)
    monkeypatch.setattr(jobs, "review", lambda n, rev: "completed YQ==" if (n, rev) == (42, sha) else "failed")
    jobs.main()
    jobs.main()
    assert len(calls) == 1
    assert calls[0][0] == "issues/comments/45"
    assert job["body"].endswith("completed YQ== -->")
