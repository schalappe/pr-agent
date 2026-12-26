import json
import os
import sqlite3
from contextlib import nullcontext

import pytest

from scripts import impact_lab as lab


def snapshot():
    row = dict(old="a"*40, fix="b"*40, branch="sample", split="train", severity="major")
    raw = json.dumps(row)
    entry = dict(row, family="1"*64, proof=lab.digest(raw.encode()), partition="development", label="catch",
                 reason="Incorrect persisted amount", prior_exposure=True)
    return dict(version=1, cases=[entry]), {entry["family"]: (raw, "a/b")}


def test_reviewed_snapshot_is_immutable_and_never_blind():
    manifest, records = snapshot()
    lab.validate(manifest, records)
    entry = manifest["cases"][0]
    for override in (dict(prior_exposure=False), dict(partition="audit"), dict(label="unknown"),
                     dict(reason="  "), dict(proof="changed"), dict(old=entry["fix"])):
        with pytest.raises(ValueError):
            lab.validate(dict(manifest, cases=[dict(entry, **override)]), records)
    with pytest.raises(ValueError):
        lab.validate(dict(manifest, cases=[entry, entry]), records)


def test_branch_never_crosses_partitions():
    manifest, records = snapshot()
    entry = manifest["cases"][0]
    companion = dict(entry, family="2"*64, old="c"*40, fix="d"*40, split="holdout", partition="audit")
    raw = json.dumps(companion)
    companion["proof"] = lab.digest(raw.encode())
    records[companion["family"]] = (raw, "a/b")
    manifest["cases"].append(companion)
    with pytest.raises(ValueError, match="split across"):
        lab.validate(manifest, records)


def test_critical_never_becomes_noise():
    manifest, records = snapshot()
    entry = manifest["cases"][0]
    raw = json.dumps(dict(entry, severity="critical"))
    entry.update(proof=lab.digest(raw.encode()), label="ignore")
    records[entry["family"]] = (raw, "a/b")
    with pytest.raises(ValueError, match="critical"):
        lab.validate(manifest, records)


def test_noise_and_clean_are_different_questions():
    item = dict(label="ignore", side="old", target="a.py", criteria=[["amount"], ["rounded"]])
    other = dict(relevant_file="a.py", issue_header="Amount", issue_content="Rejected")
    hit = dict(other, issue_content="Rounded")
    assert lab.score(item, [other])["passed"]
    assert not lab.score(item, [hit])["passed"]
    assert not lab.score(dict(item, side="fix"), [other])["passed"]
    assert not lab.score(dict(item, label="catch"), [other])["passed"]
    assert lab.score(dict(item, label="catch"), [hit])["passed"]
    assert not lab.score(dict(item, label="catch"), [dict(hit, relevant_file="b.py")])["passed"]


def test_minimal_never_sends_label_or_invokes_another_reviewer(monkeypatch):
    calls = []

    def review(case, rules, **kw):
        calls.append((case, rules, kw))
        return dict(coverage=dict(total_chunks=1, failed_chunks=0, files_not_reviewed=[], files_partially_reviewed=[]),
                    review=dict(key_issues_to_review=[]))
    monkeypatch.setattr(lab, "run", review)
    monkeypatch.setattr(lab.worker, "admission", lambda priority: nullcontext())
    item = dict(case=dict(files={"Loan.java": "patch"}, intent="Review"), side="old", label="catch",
                criteria=[["hidden answer"]], target="Loan.java")
    result = lab.measure("minimal", item, lab.time.monotonic())
    assert result["passes"] == len(calls) == 1
    assert not result["passed"] and calls[0][1] == ""
    assert "hidden answer" not in repr(calls)
    assert lab.TRACE not in calls[0][2]["functional_prompt"]


def test_offline_prompt_does_not_change_live_configuration(monkeypatch):
    from scripts import codex_eval

    def fake(*args, **kwargs):
        env = kwargs["env"]
        assert env["PR_REVIEW_PROMPT__SYSTEM"] == lab.PROMPTS["minimal"]
        assert env["BABYSIT_MODE"] == "standard" and not env["BABYSIT_RULES"] and not env["BABYSIT_ANCHORS"]
        assert "--stdin" in args[0]
        raise RuntimeError("offline only")
    monkeypatch.setattr(codex_eval.subprocess, "run", fake)
    monkeypatch.setenv("BABYSIT_RULES", "live.txt")
    with pytest.raises(RuntimeError, match="offline only"):
        codex_eval.run(dict(files={"x": "diff"}, intent="review"), "", functional_prompt=lab.PROMPTS["minimal"])
    assert os.environ["BABYSIT_RULES"] == "live.txt"


def test_resume_cannot_mix_variants(tmp_path, monkeypatch):
    output = tmp_path / "reviews.jsonl"
    item = dict(family="a", partition="development", side="old", severity="major", label="catch")
    calls = []
    monkeypatch.setattr(lab, "measure", lambda profile, item, start: calls.append(item) or {"passed": False})
    for _ in range(2):
        lab.wave([item], "minimal", 5, output, 2, "one")
    assert len(calls) == 2
    with pytest.raises(ValueError, match="Different"):
        lab.wave([item], "trace", 5, output, 2, "two")
    with pytest.raises(ValueError, match="Different"):
        lab.wave([item], "minimal", 5, output, 2, "two")


def test_metrics_do_not_count_repeated_blocks_and_missing_controls_as_wins():
    old = dict(family="a", iteration=1, side="old", detected=True, blockers=1, passes=1, profile="minimal",
               label="catch", seconds=3, wait=.1)
    fixed = dict(old, side="fix", seconds=10, detected=False)
    noise = dict(old, family="b", label="ignore", detected=False, blockers=0)
    rows = [old, fixed, noise, dict(noise, side="fix")]
    result = lab.metrics(rows)
    assert result["matched"] == [1, 1] and result["paired"] == [0, 1]
    assert result["p95"] == 10 and result["noise"] == [0, 1] and result["blocked_after"] == [1, 2]
    with pytest.raises(ValueError, match="Incomplete"):
        lab.metrics(rows[:-1])
    with pytest.raises(ValueError, match="Duplicate"):
        lab.metrics(rows + [old])


def test_each_experiment_changes_only_one_variable():
    assert lab.PROMPTS["trace"].replace("\n" + lab.TRACE, "") == lab.PROMPTS["minimal"]
    assert lab.PROMPTS["context"].startswith(lab.PROMPTS["minimal"])
    assert "extra_instructions" in lab.PROMPTS["context"]
    assert "extra_instructions" not in lab.PROMPTS["minimal"]


def test_prospective_rejects_reused_implementations_even_when_renamed():
    db = sqlite3.connect(":memory:")
    db.executescript("create table trials(data); create table cases(family,target,status,data);")
    db.execute("insert into trials values (?)", (json.dumps({"case": "exposed"}),))
    for family, target, state, old in [
        ("prior", "#1", "confirmed", "new"), ("renamed", "#1", "confirmed", "new"),
        ("exposed", "#2", "confirmed", "new"), ("other", "#3", "confirmed", "old"),
        ("fresh", "#4", "confirmed", "new"), ("maybe", "#5", "uncertain", "new"),
        ("also", "#6", "confirmed", "new"),
    ]:
        db.execute("insert into cases values (?,?,?,?)", (family, target, state, json.dumps(dict(old=old))))
    assert lab.prospective(db, dict(target=["#6"], family=["prior"], commits=["old"])) == [("#4", "fresh")]
    db.close()


def test_small_production_pair_includes_callers_and_bounds_both_sides():
    class Archive:
        other = b"src/Caller.java"

        def git(self, *args):
            paths = [b"src/Price.java", b"src/test/PriceTest.java", b"ui/price.spec.ts", b"notes.md"]
            if args[-1] == "fixed":
                paths.append(self.other)
            return b"\0".join(paths)

        def diff(self, base, version, path):
            return path.encode()

    archive = Archive()
    row = dict(base="base", old="before", fix="fixed", path="src/Price.java")
    pair = lab.small_production_pair(archive, row)
    assert list(pair["old"]) == ["src/Price.java"]
    assert list(pair["fix"]) == ["src/Price.java", "src/Caller.java"]
    archive.other = b"\0".join(f"{i}.java".encode() for i in range(8))
    assert lab.small_production_pair(archive, row) is None
