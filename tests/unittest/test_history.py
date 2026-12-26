import hashlib
import json
import subprocess

import pytest

from scripts import corpus_bench, history_bench, history_export, history_origins, review_worker
from scripts.history_import import ingest, partition, verified_match
from scripts.history_replay import failures, source
from scripts.review_corpus import connect


@pytest.fixture
def example(tmp_path, monkeypatch):
    repo = tmp_path / "source"
    repo.mkdir()
    monkeypatch.setattr(review_worker, "HOME", tmp_path)
    (tmp_path / "repos").write_text("a/b owner")

    def git(*args):
        return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()

    def commit(message):
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=t@example.invalid", "commit", "-qm", message)
        return git("rev-parse", "HEAD")

    git("init", "-q", "-b", "main")
    path = "frontend/src/choice.ts"
    test = "frontend/src/choice.test.ts"
    (repo / path).parent.mkdir(parents=True)
    (repo / path).write_text("export const missing = (v) => v == null;\n")
    base = commit("base")
    (repo / path).write_text("export const missing = (v) => !v;\n")
    old = commit("feat: require choice (#123)")
    (repo / path).write_text("export const missing = (v) => v === undefined;\n")
    (repo / test).write_text("test('allowsFalse', () => expect(missing(false)).toBe(false));\n")
    fix = commit("fix: accept negative choice (#456)")
    git("update-ref", "refs/remotes/origin/HEAD", fix)
    folder = repo / ".git/review/topic/round-1"
    folder.mkdir(parents=True)
    (folder / "base").write_text(base)
    f = dict(file=path, title="rejects no", trigger="negative", why="false is a value", line=1)
    (folder / "review-A.json").write_text(json.dumps(dict(findings=[dict(f, severity="major")])))
    (folder / "review-A.prompt").write_text("rules\n<intent>\nBoth answers valid\n## Evidence\nprivate\n</intent>")
    (folder / "fix.json").write_text(json.dumps(dict(fixed=[f["title"]])))
    (folder.parent / "round-1.json").write_text(json.dumps(dict(
        round=1, tree=git("write-tree"), head=old, commit=fix[:10], majors=[f], rejected=[])))
    manifest = history_export.export(repo, "a/b")
    root = tmp_path / "corpus"
    db = connect(root)
    proof = dict(old=old, fix=fix, path=path, test=test, red=2, green=2, names=["allowsFalse"], runner="bun",
                 blob=hashlib.sha256((repo / test).read_bytes()).hexdigest())
    return repo, root, db, manifest, proof


def test_private_replay_is_idempotent_and_independent(example):
    repo, root, db, manifest, proof = example
    r = manifest["rounds"][0]
    assert manifest["counts"]["overlap"] == 1
    assert r["summary"] == "Both answers valid" and r["fix"] == proof["fix"]
    assert r["pr"] == 456
    for _ in range(2):
        ingest(db, root, repo, manifest, [proof], proof["fix"])
    repo.rename(repo.parent / "moved")
    replay = list(corpus_bench.live(db, root))
    assert len(replay) == 2 and replay[0]["case"] == replay[1]["case"]
    assert all("allowsFalse" not in str(i["input"]) and "rejects no" not in str(i["input"]) for i in replay)
    assert db.execute("SELECT COUNT(*) FROM legacy_rounds").fetchone()[0] == 1
    assert corpus_bench.dashboard(db, root)["legacy"]["engines"] == {"bun": 1}


@pytest.mark.parametrize("reason", ["once", "wrong_blob", "no_trigger", "dispute", "ambiguous", "unmatched"])
def test_insufficient_evidence_is_not_a_reference(example, reason):
    repo, root, db, manifest, proof = example
    findings = manifest["rounds"][0]["findings"]
    if reason == "once":
        proof["red"] = 1
    elif reason == "wrong_blob":
        proof["blob"] = "0"*64
    elif reason == "no_trigger":
        proof["names"] = ["unrelated"]
    elif reason == "dispute":
        findings[0]["disposition"] = "disputed"
    elif reason == "ambiguous":
        findings.append(dict(findings[0], family="b"*64))
    ingest(db, root, repo, manifest, [proof], proof["fix"], {} if reason == "unmatched" else None)
    assert not list(corpus_bench.live(db, root))
    assert db.execute("SELECT count(*) FROM cases").fetchone()[0] >= 1


def test_independent_partition_respects_frozen_families():
    items = [dict(branch=str(i//2), family=str(i)) for i in range(16)]
    partitions = partition(items)
    assert partitions == partition(items[::-1])
    assert sum(partitions[row["branch"]] == "holdout" for row in items) == 4
    assert partition(items, {"1": "holdout", "6": "train"})["1"] == "holdout"
    assert partition(items, {"1": "holdout", "6": "train"})["6"] == "train"


def test_git_overlap_is_a_lead_not_a_miss(example):
    repo, root, db, _, proof = example
    leads = list(history_origins.origins(repo, proof["fix"], 1))
    assert len(leads) == 1 and leads[0]["origin"] == 123 and leads[0]["repair"] == 456
    assert len(list(history_origins.selection(repo, leads))) == 1
    history_origins.save(db, "a/b", leads, [dict(proof, parent_reproduced="abc")])
    result = corpus_bench.dashboard(db, root)
    assert result["escaped"] == 0
    assert result["legacy"]["post_merge"]["evidence"]["predates_suspected_origin"] == 1


def test_no_incidental_match_or_infrastructure_failure():
    text = "expect(value).toBe(true)\nExpected true\n(fail) allowsFalse [1ms]"
    assert failures(1, text, ["allowsFalse"]) == ["allowsFalse"]
    assert not failures(1, text + " TypeError", ["allowsFalse"])
    assert not failures(124, text, ["allowsFalse"])
    assert not failures(1, text, ["anotherTest"])
    assert verified_match([["cancel"], ["repeat", "same"]], "Same value after cancellation")
    assert not verified_match([["cancel"], ["repeat", "same"]], "Same value after record change")
    with pytest.raises(ValueError):
        source(".", "0"*40, "../outside")


def test_resume_does_not_charge_same_iteration(tmp_path, monkeypatch):
    item = dict(case="a", suite="example")
    out = tmp_path / "results.jsonl"
    monkeypatch.setattr(history_bench, "measure", lambda *_: dict(item, passed=True, seconds=2))
    history_bench.wave([item], "", 1, out)
    history_bench.wave([item], "", 1, out, repeat=3)
    assert [json.loads(x)["iteration"] for x in out.read_text().splitlines()] == [1, 2, 3]


def test_malformed_replay_retries_only_the_failed_role(monkeypatch):
    from contextlib import nullcontext

    from scripts import review_stability

    calls = []

    def fake(*args, role):
        calls.append(role)
        if len(calls) == 1:
            raise subprocess.CalledProcessError(1, "review")
        return {"coverage": dict(total_chunks=1, failed_chunks=0, files_not_reviewed=[], files_partially_reviewed=[]),
                "review": {"key_issues_to_review": []}, "audit": {"opened": [], "files": ["Form.tsx"]}}

    monkeypatch.setattr(review_stability, "run", fake)
    args = ("example", {"files": {"Form.tsx": ""}}, "issue", False, "rules", lambda _: nullcontext())
    result = review_stability.replay(*args)
    assert calls == ["general", "general"] and result["passes"][0]["retries"] == 1

    def exhausted(*args, **kwargs):
        raise review_worker.QuotaExceeded()

    monkeypatch.setattr(review_stability, "run", exhausted)
    with pytest.raises(review_worker.QuotaExceeded):
        review_stability.replay(*args)


def test_multi_file_reference_comes_from_one_private_manifest_round():
    from scripts.history_java import reference

    paths = ["backend/demo/src/main/java/A.java", "backend/demo/src/main/java/B.java"]
    test = "backend/demo/src/test/java/ATest.java"
    row = dict(branch="demo", old="a"*40, fix="b"*40, base="c"*40, files=paths,
               tests=[test], modules=["demo"], findings=[dict(path=paths[0])])
    assert reference([row], "demo") == (row, paths, test)
    for invalid in [[], [row, row], [dict(row, modules=[".."])], [dict(row, old="HEAD")],
                    [dict(row, files=paths[::-1])], [dict(row, tests=["../" + test])]]:
        with pytest.raises(ValueError):
            reference(invalid, "demo")
