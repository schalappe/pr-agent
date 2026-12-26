import json
import sqlite3
import subprocess
from datetime import UTC, datetime

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from pr_agent.algo.ai_handlers.codex_ai_handler import charge_benchmark
from scripts import corpus_bench as bench
from scripts import review_corpus as corpus
from scripts import review_worker as worker

PATH = "src/Choice.ts"
TEST = "tests/Choice.test.ts"
NAME = "allowsFalse"
COMMAND = "test-runner --filter allowsFalse"
TARGET = "a/b#12"


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "HOME", tmp_path)
    (tmp_path / "repos").write_text("a/b operator")
    (tmp_path / "rules.txt").write_text("Review the change.")
    key = Ed25519PrivateKey.generate()
    (tmp_path / "signing.pem").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    root = tmp_path / "corpus"
    db = corpus.connect(root)
    repo = tmp_path / "fixture"
    repo.mkdir()
    def git(*args):
        return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()
    def commit():
        git("add", ".")
        git("-c", "user.email=a@example.invalid", "-c", "user.name=test", "commit", "-qm", "test")
        return git("rev-parse", "HEAD")
    git("init", "-q")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / PATH).write_text("export const missing = (v) => v == null;\n")
    base = commit()
    (repo / PATH).write_text("export const missing = (v) => !v;\n")
    old = commit()
    (repo / TEST).write_text("test('allowsFalse', () => expect(missing(false)).toBe(false));\n")
    git("add", ".")
    red = git("write-tree")
    (repo / PATH).write_text("export const missing = (v) => v === undefined;\n")
    fix = commit()
    green = git("rev-parse", "HEAD^{tree}")
    archive = corpus.Archive(root, "a/b")
    archive.git("fetch", str(repo), *(f"{v}:refs/corpus/{v}" for v in (old, base, fix)))
    def api(repo, url):
        if url == "pulls/12":
            return dict(merged=True, head=dict(sha=fix), merge_commit_sha=fix)
        if url == "pulls/5":
            return dict(merged=True, head=dict(sha=old), merge_commit_sha=old)
        if url.endswith("/pulls"):
            return [dict(number=5, merged_at="yesterday", merge_commit_sha=old)]
        return dict(parents=[dict(sha=base)])
    monkeypatch.setattr(worker, "api", api)
    f = dict(relevant_file=PATH, issue_header="False rejected", start_line=1, severity="major",
             trigger="false input", introduced_by="truthiness", fix="accept false")
    key = corpus.digest(PATH, "false rejected")[:20]
    def receipt(n, sha, rows, scope="full", disputes=None):
        data = dict(request=dict(repo="a/b", number=12, round=n, sha=sha, mergeBase=base, scope=scope),
                    report=dict(audit=dict(head=sha, files=[PATH], issue_roles=[{"domain": "major"} for _ in rows],
                                           passes=[dict(role="general"), dict(role="domain")]),
                                review=dict(key_issues_to_review=rows, disputes=disputes or [])),
                    job=str(n), comment=n)
        return dict(receipt=worker.signed(data), job=str(n), comment=n)
    files = {
        "round-1/receipt.json": receipt(1, old, [f]),
        "round-1.json": dict(head=old, commit=fix, corrected=[f["issue_header"]],
                            regressions=[dict(id=key, red=1, green=2, domain="choice", intent="No is valid")]),
        "round-1/exec/1.json": dict(command=COMMAND, head=old, tree=red, started="1", exit=1,
                                    witness=dict(test=NAME, directory="", result="assertion")),
        "round-1/exec/2.json": dict(command=COMMAND, head=fix, tree=green, started="2", exit=0,
                                    witness=dict(test=NAME, directory="", result="pass")),
        "round-3/receipt.json": receipt(3, fix, []),
        "delivery-3.json": dict(job="3", merged=20, land=19, sha=fix),
        "verify-3.json": dict(head=fix, tree=green, checks=[dict(command=COMMAND, exit=0)], scenarios=[]),
    }
    source = sqlite3.connect(worker.HOME / "journal.db")
    source.execute("CREATE TABLE journals(target TEXT PRIMARY KEY,revision INTEGER,snapshot TEXT)")
    def run(rev=1):
        raw = json.dumps(dict(repo="a/b", number=12, files={k: json.dumps(v) for k, v in files.items()}))
        with source:
            source.execute("INSERT OR REPLACE INTO journals VALUES (?,?,?)", (TARGET, rev, raw))
        corpus.collect(db, root)
        return list(db.execute("SELECT * FROM cases"))
    return db, root, files, run, receipt


def test_confirmed_pair_survives_recollection(local):
    db, root, files, run, _ = local
    assert run()[0]["status"] == "confirmed"
    assert len(run()) == len(run(2)) == 1
    items = list(bench.live(db, root))
    assert [i["suite"] for i in items] == [bench.CATCH, bench.CLEAN]
    assert all(NAME not in str(i["input"]) for i in items)
    assert items[0]["pattern"](dict(relevant_file=PATH, start_line=1, end_line=1), "false input rejected")
    case = json.loads(db.execute("SELECT data FROM cases").fetchone()[0])
    assert case["roles"] == {"domain": "major"} and case["tests"] == [TEST]
    assert corpus.Archive(root, "a/b").git("cat-file", "-t", case["red_tree"]) == b"tree\n"


@pytest.mark.parametrize("change", ["infra", "dirty", "different", "stale", "pending", "no_final", "no_test"])
def test_insufficient_evidence_is_never_an_example(local, change):
    db, root, files, run, _ = local
    red = files["round-1/exec/1.json"]
    if change == "infra":
        red.pop("witness")
    elif change == "dirty":
        red["tree"] = "0"*40
    elif change == "different":
        red["command"] += " --other"
    elif change == "stale":
        files["verify-3.json"]["tree"] = "1"*40
    elif change == "pending":
        files.pop("delivery-3.json")
    elif change == "no_final":
        files["verify-3.json"]["checks"] = []
    else:
        files["round-1.json"]["regressions"][0]["testPath"] = "unrelated.test.ts"
    assert run()[0]["status"] == ("reproduced" if change in ("pending", "stale") else "uncertain")
    assert not list(bench.live(db, root))


def test_dismissed_needs_unchanged_challenge_and_bound_proof(local):
    db, root, files, run, receipt = local
    rnd = files["round-1.json"]
    key = rnd.pop("regressions")[0]["id"]
    rnd.update(rejected=[dict(id=key)], corrected=[], commit=None)
    dispute = dict(id=key, verdict="dismissed", reason="contract")
    files["round-2/receipt.json"] = receipt(2, rnd["head"], [], "challenge", [dispute])
    assert run()[0]["status"] == "dismissed"
    assert [i["suite"] for i in bench.live(db, root)] == [bench.DISMISSED]
    files["round-2/receipt.json"]["receipt"] = "invalid"
    run(2)
    assert bench.dashboard(db, root)["deferred"][0]["target"] == TARGET


def test_manual_candidate_and_escape_require_separate_proof(local):
    db, root, files, run, _ = local
    rnd = files["round-1.json"]
    proof = rnd["regressions"][0]
    proof.update(scenario="Choose no", reason="browser")
    proof.pop("red")
    proof.pop("green")
    files["verify-3.json"]["scenarios"].append(dict(name="Choose no", result="pass"))
    assert run()[0]["status"] == "probable"
    files["round-0/origins.json"] = [dict(path=PATH, old=rnd["head"], fix=rnd["commit"], line=1, severity="major",
                                          cause="truthiness", trigger="false input", expected="accept false",
                                          red=1, green=2, domain="choice")]
    for i in (1, 2):
        files[f"round-0/exec/{i}.json"] = files[f"round-1/exec/{i}.json"]
    run(2)
    assert bench.dashboard(db, root)["escaped"] == 0
    history = dict(head=rnd["head"], reviewers=["general"], files=[PATH], flagged=[])
    db.execute("INSERT INTO history VALUES(?,?)", ("a/b#5", json.dumps(history)))
    run(3)
    assert bench.dashboard(db, root)["escaped"] == 1


def test_budget_idle_and_holdout_guards(local, monkeypatch):
    db, root, *_ = local
    monkeypatch.setenv("BABYSIT_REVIEW_SLOTS", "5")
    monkeypatch.setenv("BABYSIT_BENCH_BUDGET", str(root / "remaining"))
    (root / "remaining").write_text("1")
    charge_benchmark()
    with pytest.raises(RuntimeError):
        charge_benchmark()
    with worker.admission(0), worker.admission(5, wait=False) as idle:
        assert not idle
    with pytest.raises(ValueError):
        bench.analyze([dict(split="holdout", passed=False)])
    calls = []
    monkeypatch.setattr(bench, "campaign", lambda *a, **k: calls.append((a, k)))
    now = datetime(2026, 12, 27, 3, tzinfo=UTC)
    for _ in range(2):
        bench.scheduled(db, root, now)
    assert len(calls) == 1 and calls[0][1]["tune"]
    assert bench.setting(db, "state") == "complete"


def test_repeated_comparison_and_approval(local):
    _, root, *_ = local
    good = [dict(case="a", suite=s, split="holdout", seconds=10, passed=True)
            for s in (bench.CATCH, bench.CLEAN) for _ in range(3)]
    before = [dict(r) for r in good]
    before[0]["passed"] = False
    assert bench.comparison(before, good)["eligible"]
    assert not bench.comparison(good, before)["eligible"]
    assert not bench.comparison([], good)["eligible"]
    build, text = bench.build_id(), "Bounded instruction"
    variant = corpus.digest(build, text)[:20]
    (root / "proposal.json").write_text(json.dumps(dict(build=build, text=text, eligible=True, variant=variant)))
    with pytest.raises(ValueError):
        bench.promote(root, "stale")
    assert not (root / "approved.txt").exists()
    bench.promote(root, variant)
    assert worker.review_rules().endswith(text)
    with pytest.raises(ValueError):
        bench.promote(root, variant)



def test_lost_reproduction_and_dashboard(local):
    db, root, files, run, _ = local
    delivery = files.pop("delivery-3.json")
    assert run()[0]["status"] == "reproduced"
    assert not bench.dashboard(db, root)["lost"]
    files["delivery-3.json"] = delivery
    files["verify-3.json"]["checks"] = []
    assert run(2)[0]["status"] == "uncertain"
    assert len(bench.dashboard(db, root)["lost"]) == 1
    assert (root / "dashboard.html").is_file()


def test_live_build_comparison_and_escaped_output(local):
    db, root, *_ = local
    row = dict(case="a", suite=bench.CATCH, severity="critical", source="journal", domain="<b>",
               passed=True, defective=True, seconds=4, passes=[], found=[])
    bench.store(db, "v1", "baseline", [row]*3)
    bench.store(db, "v2", "baseline", [dict(row, passed=False, seconds=5)])
    report = bench.dashboard(db, root)
    assert report["change"]["seconds_delta"] == 1
    assert report["change"]["regressions"] == [("a", bench.CATCH)]
    assert report["metrics"]["v1/baseline/journal"]["stable_correct"] == [1, 1]
    assert "<b>" not in (root / "dashboard.html").read_text()
