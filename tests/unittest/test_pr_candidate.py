import json
import subprocess
from contextlib import nullcontext
from pathlib import Path

import pytest

from scripts import codex_eval
from scripts import pr_candidate as candidate
from scripts import whole_bench as bench


@pytest.fixture(autouse=True)
def no_live_slot(monkeypatch):
    monkeypatch.setattr(candidate.worker, "admission", lambda priority: nullcontext())


CASE = dict(files={"a.py": "patch"}, intent="Business requirement", whole_change=True)
FINDING = dict(relevant_file="a.py", issue_header="Lost changes", start_line=2, end_line=3,
               severity="major", issue_content="New edits disappear", introduced_by="New update",
               trigger="Save twice", fix="Keep the new value")


def report(*findings):
    return dict(audit=dict(files=["a.py"], model="fixture"), review=dict(key_issues_to_review=list(findings)),
                coverage=dict(total_chunks=1, failed_chunks=0, files_not_reviewed=[], files_partially_reviewed=[]))


def exercise(*answers, dispute=False):
    replies = iter(answers)

    def fake(case, rules, **options):
        assert case == CASE and not rules
        assert options == {"role": "general", "functional_prompt": candidate.PROMPT}
        return next(replies)

    result = candidate.review(CASE, reviewer=fake, dispute=dispute)
    assert next(replies, None) is None
    return result


def test_one_pass_unless_critical_or_disputed():
    assert not exercise(report())["blocked"]
    result = exercise(report(FINDING))
    assert result["blocked"] and len(result["passes"]) == 1
    assert result["reason"] is None
    assert not exercise(report(dict(FINDING, severity="minor")))["blocked"]
    disputed = exercise(report(), report(), dispute=True)
    assert disputed["blocked"] and disputed["reason"] == "dispute"


def test_second_pass_never_cancels_the_first():
    critical = dict(FINDING, severity="critical")
    result = exercise(report(critical), report())
    assert result["reason"] == "critical" and result["blocked"]
    assert result["evidence"] == [critical]
    assert [p["evidence_indices"] for p in result["passes"]] == [[0], []]
    result = exercise(report(critical), report(critical, FINDING))
    assert result["evidence"] == [critical, FINDING]
    assert result["passes"][1]["evidence_indices"] == [0, 1]


@pytest.mark.parametrize("change", [{"relevant_file": "unknown"}, {"start_line": 6}, {"issue_header": " "},
                                    {"issue_content": ""}, {"severity": "invalid"}, {"start_line": True}])
def test_bad_finding_is_incomplete(change):
    with pytest.raises(ValueError):
        exercise(report(dict(FINDING, **change)))


def test_second_pass_and_first_pass_coverage_required():
    partial = report()
    partial["coverage"]["files_partially_reviewed"] = ["a.py"]
    with pytest.raises(ValueError, match="Partial"):
        exercise(report(dict(FINDING, severity="critical")), partial)
    with pytest.raises(ValueError, match="scope"):
        exercise(dict(report(), audit=dict(files=[])))


def test_change_reads_pinned_commits_not_local_files(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", tmp_path, "-c", "user.email=test@example.com",
                                        "-c", "user.name=Test", "-c", "commit.gpgSign=false", *args]).decode().strip()

    git("init", "-q")
    (tmp_path / "obsolete").write_text("old implementation\n")
    git("add", ".")
    git("commit", "-qm", "base")
    (tmp_path / "obsolete").unlink()
    for path in ["a.py", "a_test.py", "schema.yml", "openapi.json"]:
        (tmp_path / path).write_text("pinned\n")
    (tmp_path / "sample").write_bytes(b"binary\0blob")
    git("add", ".")
    git("commit", "-qm", "head")
    (tmp_path / "a.py").write_text("uncommitted")
    case, scope = candidate.checkout(tmp_path, "HEAD^", "HEAD", "request")
    assert set(case["files"]) == {"a.py", "a_test.py", "schema.yml"}
    assert scope["deleted"] == ["obsolete"] and "old implementation" in case["review_guide"]
    assert scope["omitted"] == {"openapi.json": "generated", "sample": "binary"}
    assert scope["head"] == git("rev-parse", "HEAD")
    assert "uncommitted" not in repr(case)
    with pytest.raises(ValueError, match="No reviewable"):
        candidate.checkout(tmp_path, "HEAD", "HEAD", "")


def test_plain_diff_receives_context_in_isolation(monkeypatch):
    def fake(cmd, **kwargs):
        env = kwargs["env"]
        assert "--stdin" in cmd and env["BABYSIT_SERIAL_CHUNKS"] == "1"
        assert env["CONFIG__MAX_MODEL_TOKENS"] == "192000"
        assert Path(kwargs["cwd"]) == Path(env["BABYSIT_RULES"]).parent
        assert CASE["intent"] in Path(env["BABYSIT_RULES"]).read_text()
        assert kwargs["input"] == "patch"
        assert env["CONFIG__USE_REPO_SETTINGS_FILE"] == "false"
        Path(cmd[cmd.index("--json-output") + 1]).write_text(json.dumps(report()))
        return subprocess.CompletedProcess(cmd, 0)
    monkeypatch.setattr(codex_eval.subprocess, "run", fake)
    assert codex_eval.run(CASE, "", functional_prompt=candidate.PROMPT) == report()
    with pytest.raises(ValueError, match="Missing functional"):
        codex_eval.run(CASE, "")


def test_wave_resume_and_experiment_isolation(monkeypatch, tmp_path):
    job = dict(scope=dict(base="one", head="two"), case=CASE, targets=[])
    output = tmp_path / "measurements"
    calls = []
    result = exercise(report())
    monkeypatch.setattr(candidate, "review", lambda case, **kw: calls.append(case) or result)
    for _ in range(2):
        bench.wave([job], output, 3, 2)
    assert calls == [CASE, CASE]
    with pytest.raises(ValueError, match="Mismatched"):
        bench.wave([job], output, 5, 2)
    with pytest.raises(ValueError, match="Duplicate revision"):
        bench.wave([job, job], output, 3, 2)
    output.write_text(output.read_text() * 2)
    with pytest.raises(ValueError, match="duplicate receipt"):
        bench.wave([job], output, 3, 2)


def test_partial_results_never_look_like_a_success(monkeypatch, tmp_path):
    def broken(*args):
        raise ValueError("Partial")
    monkeypatch.setattr(bench, "measure", broken)
    output = tmp_path / "results"
    with pytest.raises(RuntimeError, match="failed reviews"):
        bench.wave([dict(scope=dict(base="x", head="y"))], output, 1, 1)
    assert output.read_text() == ""


def test_new_revisions_exclude_prior_targets_and_strip_diagnoses():
    from scripts.pr_trials import fresh_jobs

    prior = dict(target=["repo#1"], commits=["past"])
    job = dict(scope=dict(head="new", files=1), target="repo#2", case=dict(CASE, review_guide=""),
               targets=["known diagnosis"])
    assert fresh_jobs([job], prior) == [dict(scope=job["scope"], case=job["case"], targets=[])]
    for items in ([job, job], [dict(job, target="repo#1")], [dict(job, scope=dict(head="past"))],
                  [dict(job, case=dict(job["case"], expected="answer"))], [dict(job, scope=dict(head="x", files=2))]):
        with pytest.raises(ValueError):
            fresh_jobs(items, prior)


def test_load_cohort_pins_required_revisions_before_sorting():
    from scripts.pr_trials import cohort

    jobs = [dict(scope=dict(bytes=n, head=str(n)), targets=[dict(family=str(n // 2))]) for n in range(6)]
    assert cohort(jobs, 3, ["2"]) == [jobs[4], jobs[5], jobs[0]]
    with pytest.raises(ValueError, match="Missing"):
        cohort(jobs, 3, ["2", "3"])
    with pytest.raises(ValueError, match="size"):
        cohort(jobs, 1, ["2"])


def test_round_snapshot_separates_initial_and_incremental_tasks():
    full, followup = candidate.round_prompt(), candidate.round_prompt(True)
    for prompt in (full, followup):
        assert "introduced_by" in prompt and "already_judged" in prompt
        assert "ultra-rare edge cases" in prompt
        assert "{{ extra_instructions }}" in prompt and "{{ diff_hunk_format }}" in prompt
        assert "key_issues_to_review" in prompt
        assert "/Users/" not in prompt and "/home/" not in prompt and "cat <bundle path>" not in prompt
    assert "Power of Ten" in full and "Power of Ten" not in followup
    assert "Re-review only" not in full and "Re-review only" in followup
    assert candidate.PROMPT not in full


def test_v3_critical_does_not_fan_out_and_inputs_are_isolated():
    calls = []

    def fake(case, rules, **options):
        calls.append(case)
        assert not rules and options["functional_prompt"] == candidate.round_prompt()
        return report(dict(FINDING, severity="critical"))

    result = candidate.review(CASE, reviewer=fake, profile="v3")
    assert result["blocked"] and len(result["passes"]) == len(calls) == 1
    assert "review_context" not in CASE
    assert "<intent>\nBusiness requirement\n</intent>" in calls[0]["review_context"]


def test_round_context_includes_the_deletion_and_no_duplicate_paths():
    guide = 'Excluded artifacts: {"file":"binary"}\nDeleted files:\n-removed\nChanged paths for all chunks: ["a.py"]'
    case = dict(CASE, judged="Decision", review_guide=guide)
    rendered = candidate.round_context(case, incremental=True)
    assert rendered.count("a.py") == 1
    assert "<already_judged>Decision</already_judged>" in rendered
    assert "<deleted>-removed</deleted>" in rendered
    assert "<scope>incremental re-review</scope>" in rendered
    assert '<generated>Excluded artifacts: {"file":"binary"}</generated>' in rendered


def test_legacy_incremental_and_unknown_profiles_cannot_fall_back():
    for options in (dict(profile="v1"), dict(profile="v2", incremental=True)):
        with pytest.raises(ValueError, match="profile"):
            candidate.review(CASE, reviewer=None, **options)


def test_trials_separate_targets_and_replay_the_same_load_cohort():
    from scripts.round_bench import phases

    jobs = [dict(scope=dict(bytes=i, head=str(i)), targets=[dict(family=str(i // 2),
                 side="old" if i % 2 == 0 else "fix", label="ignore" if i < 10 else "catch")]) for i in range(12)]
    plan = list(phases(jobs, ["5"], [dict(case=CASE)]))
    assert [(k, len(items), w, n) for k, items, w, n in plan] == [
        ("full", 12, 5, 1), ("repeat", 1, 5, 2), ("branches", 1, 3, 3),
        ("load3", 10, 3, 1), ("load5", 10, 5, 1), ("load10", 10, 10, 1)]
    assert plan[1][1] == [jobs[10]]
    assert plan[3][1] == plan[4][1] == plan[5][1]
    assert all(j in plan[3][1] for j in jobs[10:])


def test_round_fingerprint_tracks_profile_and_prompt_bytes(tmp_path, monkeypatch):
    snapshot = tmp_path / "snapshot.toml"
    snapshot.write_bytes(candidate.ROUND_FILE.read_bytes())
    monkeypatch.setattr(candidate, "ROUND_FILE", snapshot)
    job = dict(scope=dict(base="one", head="two"), case=CASE, targets=[], profile="v3")
    output = tmp_path / "output"
    response = exercise(report())
    monkeypatch.setattr(candidate, "review", lambda *args, **kw: response)
    bench.wave([job], output, 1, 1)
    assert json.loads(output.read_text())["profile"] == "v3"
    with pytest.raises(ValueError, match="Mismatched"):
        bench.wave([dict(job, profile="v2")], output, 1, 1)
    snapshot.write_text(snapshot.read_text() + "\n")
    with pytest.raises(ValueError, match="Mismatched"):
        bench.wave([job], output, 1, 1)


def test_slices_keep_two_diagnoses_from_one_head_separate(monkeypatch, tmp_path):
    from scripts.round_bench import slices

    manifest = dict(cases=[dict(family=f, old="shared") for f in ("a", "b")])
    items = [dict(family=f, label="catch", side="old", case=CASE, target="a.py", criteria=["private"])
             for f in ("a", "b")]
    monkeypatch.setattr(bench.lab, "fixtures", lambda *args: items)
    jobs = slices(tmp_path, manifest)
    assert len({j["scope"]["base"] for j in jobs}) == 2
    assert all(j["scope"]["head"] == "shared" and "private" not in repr(j["case"]) for j in jobs)
