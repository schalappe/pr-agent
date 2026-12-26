from contextlib import nullcontext

import pytest

from scripts import review_panel as panel
from scripts import review_worker as worker
from scripts.review_stability import CASES, fixture


@pytest.mark.parametrize(("path", "level", "expected"), [
    ("docs/loans.md", "prose", ["general"]),
    ("Header.tsx", "ui", ["general"]),
    ("src/service.ts", "logic", ["general", "domain"]),
    ("Loan.java", "sensitive", ["general", "domain", "final"]),
    ("db/migrations/Accounts.sql", "sensitive", ["general", "domain", "final"]),
])
def test_review_plan(path, level, expected):
    def run(role):
        return dict(audit=dict(files=[path], opened=[path]), review=dict(key_issues_to_review=[]))
    for scope in ("full", "incremental"):
        result = panel.assess(dict(scope=scope), [path], run, lambda _: nullcontext())
        assert result["audit"]["risk"] == level
        assert [p["role"] for p in result["audit"]["passes"]] == (
            expected if scope == "full" else ["general"]
        )


def test_dissent_blocks_and_duplicate_cannot_downgrade():
    def run(role):
        assert role != "final"
        item = dict(relevant_file="Loan.java", issue_header="Missing refund", start_line=3,
                    trigger="closed account", severity="major" if role == "domain" else "minor",
                    issue_content="Proof", fix="credit it")
        return dict(audit=dict(files=["Loan.java"], opened=["Loan.java"]), review=dict(key_issues_to_review=[item]))
    report = panel.assess(dict(scope="full"), ["Loan.java"], run, lambda _: nullcontext())
    assert len(report["review"]["key_issues_to_review"]) == 1
    assert report["review"]["key_issues_to_review"][0]["severity"] == "major"
    assert "Missing refund" in report["markdown"]
    assert report["audit"]["issue_roles"] == [{"general": "minor", "domain": "major"}]


def test_incomplete_or_failed_pass_cannot_be_clean():
    for fail in (True, False):
        def run(role, fail=fail):
            if fail and role == "domain":
                raise ValueError("failed")
            return dict(audit=dict(files=[role], opened=[]), review=dict(key_issues_to_review=[]))
        with pytest.raises(ValueError):
            panel.assess(dict(scope="full"), ["Loan.java"], run, lambda _: nullcontext())


def test_priorities_release_and_defer(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "HOME", tmp_path)
    monkeypatch.setenv("BABYSIT_REVIEW_SLOTS", "1")
    with worker.waiting("1p"):
        with worker.admission(2, wait=False) as domain:
            assert not domain
        with worker.admission(0, wait=False) as first:
            assert first
            with worker.admission(0, wait=False) as other:
                assert not other
    with worker.admission(3, wait=False) as final:
        assert final
    assert not list((tmp_path / "locks").glob("waiting-*"))


def test_independent_contexts(monkeypatch, tmp_path):
    monkeypatch.setattr(worker, "HOME", tmp_path)
    monkeypatch.setattr(worker, "common_rules", lambda *_: "ticket and repository")
    monkeypatch.setattr(worker, "pinned", lambda *_: {"Loan.java": "anchor"})
    req = dict(repo="a/b", sha="abc", mode="standard", scope="full", context="previous verdict")
    prompts = {}

    def cli(repo, number, request):
        prompts[request["_role"]] = worker.instructions(repo, request)
        assert request["_anchors"] == {"Loan.java": "anchor"}
        return dict(markdown="ok", audit=dict(head="abc", since=None, files=["Loan.java"], opened=["Loan.java"]),
                    review=dict(key_issues_to_review=[]),
                    coverage=dict(total_chunks=1, failed_chunks=0, files_not_reviewed=[], files_partially_reviewed=[]))

    monkeypatch.setattr(worker, "run_cli", cli)
    worker.review_change("a/b", 1, req, ["Loan.java", "frontend/openapi.json"])
    assert all("frontend/openapi.json" in prompt and "DID change" in prompt for prompt in prompts.values())
    assert "previous verdict" in prompts["general"]
    for role in ("domain", "final"):
        assert "previous verdict" not in prompts[role]
        assert "ticket and repository" in prompts[role]
    assert len(set(prompts.values())) == 3


def test_cases_have_distinct_controls():
    for case in CASES:
        defect, _ = fixture(case, True)
        fixed, _ = fixture(case, False)
        assert defect["files"] != fixed["files"]
        assert defect["intent"] == fixed["intent"]


def test_v3_preserves_dissent_in_a_challenge_and_never_runs_a_third_pass():
    def run(role):
        upheld = role == "domain"
        finding = dict(relevant_file="Loan.java", start_line=2, issue_header="Fee",
                       trigger="Payment", severity="major", issue_content="Double", fix="Once")
        decision = dict(id="x", verdict="upheld" if upheld else "dismissed", reason=role)
        return dict(audit=dict(files=["Loan.java"], opened=["Loan.java"], model="gpt-6.3-astra"),
                    review=dict(key_issues_to_review=[finding] if upheld else [], disputes=[decision]))
    for scope in ("full", "incremental", "challenge"):
        result = panel.assess(dict(scope=scope, policy=4), ["Loan.java"], run, lambda _: nullcontext())
        challenge = scope == "challenge"
        assert len(result["audit"]["passes"]) == (2 if challenge else 1)
        assert bool(result["review"]["key_issues_to_review"]) == challenge
        if challenge:
            assert result["review"]["disputes"][0]["verdict"] == "upheld"
