import asyncio
import json
from contextlib import nullcontext

import pytest

from pr_agent.algo.ai_handlers.business_context import excerpt, related
from pr_agent.algo.ai_handlers.codex_ai_handler import CodexAIHandler
from pr_agent.algo.output_models import RawRemoteFinding, RemoteFinding
from scripts import corpus_bench as bench
from scripts import review_panel as panel
from scripts.review_corpus import Archive


@pytest.mark.parametrize("severity", ["minor", "nit"])
def test_incremental_low_impact_not_in_markdown_or_receipt(severity):
    def run(role):
        finding = dict(relevant_file="a.ts", issue_header="cosmetic", start_line=3, trigger="demo", severity=severity)
        return dict(audit=dict(files=["a.ts"], opened=[]), markdown="cosmetic", review=dict(
            key_issues_to_review=[finding], disputes=[{"id": "a", "verdict": "dismissed"}]))
    result = panel.assess(dict(scope="incremental"), ["a.ts"], run, lambda _: nullcontext())
    assert result["review"]["key_issues_to_review"] == []
    assert result["review"]["disputes"][0]["id"] == "a"
    assert result["audit"]["issue_roles"] == []
    assert result["audit"]["passes"][0]["blockers"] == 0
    assert "cosmetic" not in result["markdown"]


def test_focus_is_relevant_and_independent():
    for role in panel.ROLES:
        assert "Money:" in panel.role_rules(role, ["LoanService.java"])
        assert "API:" in panel.role_rules(role, ["ItemDataValidator.java"])
        assert "State:" in panel.role_rules(role, ["useOrderSave.ts"])
        guide = panel.role_rules(role, ["tests/LoanTest.java", "docs/API.md"])
        assert "Money:" not in guide and "API:" not in guide
        assert "critical or major" in guide


def test_source_selection_and_excerpt_bounds():
    path = "service/src/main/java/data/PriceDataValidator.java"
    reader = "service/src/main/java/parser/JsonParserHelper.java"
    model = "service/src/main/java/domain/Price.java"
    files = [model, path, reader, "x/src/test/java/Price.java", ".scratch/src/main/java/domain/Price.java"]
    assert related([path], files) == [reader, model]
    assert related([path], files + ["other/src/main/java/Price.java"]) == [reader]
    body = "header\n" * 150 + "apply(amountParamName);\n" + "large\n" * 100
    start, snippet = excerpt(model, body, ".parameter(amountParamName)")
    assert start == 145 and "apply" in snippet and len(snippet.splitlines()) <= 42
    assert related(["docs/readme.md"], files) == []


def test_worker_uses_same_pinned_contract_without_extra_inference(monkeypatch, tmp_path):
    path = "frontend/src/app/pages/useOrderSave.ts"
    command = "frontend/src/app/state/command.ts"
    data = {path: "changed", command: "header\n"*110 + "export function useCommand() { /* real write */ }"}

    class Sources:
        files = data

        def __init__(self, repo, revision):
            assert revision == "reviewed"

        def candidates(self, name):
            return [name] if name in data else []

        def read(self, name):
            return data[name]

    monkeypatch.setattr(panel, "Sources", Sources)
    anchors = tmp_path / "anchors.json"
    anchors.write_text(json.dumps(panel.pinned("org/app", "reviewed", [path])))
    monkeypatch.setenv("BABYSIT_V2", "1")
    monkeypatch.setenv("BABYSIT_MODE", "deep")
    monkeypatch.setenv("BABYSIT_ANCHORS", str(anchors))
    handler = CodexAIHandler()
    calls = []

    async def record(prompt):
        calls.append(prompt)
        return "ok"

    monkeypatch.setattr(handler, "_run", record)
    asyncio.run(handler.chat_completion("model", "instructions", f"## File: '{path}'\n@@ -1 +1 @@\n+changed"))
    assert len(calls) == 1 and "real write" in calls[0]
    assert handler.opened == set(data)


def test_scoring_only_noise_policy(tmp_path):
    item = dict(case="a"*64, suite=bench.CATCH, severity="major", split="train", input={"intent": "original"})
    path = tmp_path / "low-impact.json"
    path.write_text(json.dumps({item["case"]: "duplicate toast"}))
    policy = bench.noise_controls(tmp_path)
    scored = bench.historical_policy(item, policy)
    assert scored["suite"] == bench.DISMISSED and item["suite"] == bench.CATCH
    assert scored["input"] == item["input"]
    assert bench.historical_policy(dict(item, suite=bench.CLEAN), policy)["suite"] == bench.CLEAN
    for protected in (dict(item, split="holdout"), dict(item, severity="critical")):
        with pytest.raises(ValueError):
            bench.historical_policy(protected, policy)
    path.write_text('{"abcd": "too short"}')
    with pytest.raises(ValueError):
        bench.noise_controls(tmp_path)


def test_reserve_critical_pair_and_holdout_without_exceeding_budget():
    items = [dict(case=k, suite=suite, severity="critical" if k == "c" else "major",
                  split="holdout" if k == "h" else "train")
             for k in "abhc" for suite in (bench.CATCH, bench.CLEAN)]
    for offset in range(5):
        pair = bench.sample(items, 4, offset)
        assert len(pair) == 4 and {i["case"] for i in pair} == {"h", "c"}
        assert len(bench.sample(items, 1, offset)) <= 1
    rows = [dict(i, seconds=5, passed=i["case"] != "c") for i in items for _ in range(3)]
    before = [dict(r) for r in rows]
    before[0]["passed"] = False
    assert not bench.comparison(before, rows)["eligible"]


def test_detection_with_a_block_on_the_fix_is_not_a_paired_success():
    base = dict(case="a", source="history", severity="major", passes=[], seconds=3, detected=True)
    old = dict(base, suite=bench.CATCH, defective=True, passed=True)
    fixed = dict(base, suite=bench.CLEAN, defective=False, passed=False)
    assert bench.summary([old, fixed])["paired"] == [0, 1]
    assert bench.summary([old, dict(fixed, passed=True)])["paired"] == [1, 1]
    assert bench.summary([old])["paired"] == [0, 0]


def test_archive_reads_only_the_requested_revision(monkeypatch):
    old, fix = "a"*40, "b"*40
    path = "service/src/main/java/data/PriceDataValidator.java"
    model = "service/src/main/java/domain/Price.java"
    archive = object.__new__(Archive)
    blobs = {old: b"old writer", fix: b"new writer"}

    def git(*args):
        if args[0] == "ls-tree":
            return f"100644 blob {args[-1]}\t{model}\0".encode()
        if args[1] == "-s":
            return str(len(blobs[args[-1]])).encode()
        return blobs[args[-1]]

    monkeypatch.setattr(archive, "git", git)
    guide = archive.guide(old, path, "diff")
    assert "old writer" in guide and "new writer" not in guide
    assert "new writer" in archive.guide(fix, path, "diff")


def test_raw_ratings_and_publication_contract():
    item = dict(relevant_file="a.ts", issue_header="Title", issue_content="Proof", start_line=2,
                end_line=3, trigger="demo", introduced_by="change", fix="action")
    for value in ("minor", "nit"):
        assert RawRemoteFinding(**item, severity=value).severity == value
        with pytest.raises(ValueError):
            RemoteFinding(**item, severity=value)
    for value in ("major", "critical"):
        assert RemoteFinding(**item, severity=value).severity == value
