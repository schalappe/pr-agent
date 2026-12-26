import base64
import hashlib
import json
import zlib
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from pr_agent.algo.ai_handlers import codex_context
from pr_agent.git_providers.github_provider import GithubProvider
from scripts import review_worker as worker

REPO = "example/app"
HEAD = "a" * 40
BASE = "b" * 40


@pytest.fixture(autouse=True)
def config(monkeypatch, tmp_path):
    monkeypatch.setattr(worker, "HOME", tmp_path)


@pytest.fixture()
def req():
    return dict(
        sha=HEAD,
        base=BASE,
        mergeBase=BASE,
        repo=REPO,
        number=7,
        mode="standard",
        scope="full",
        since=None,
        round=1,
        context="{}",
        attempt=0,
    )


@pytest.fixture()
def report():
    return dict(
        markdown="## Native review",
        review={"key_issues_to_review": []},
        coverage=dict(total_chunks=1, failed_chunks=0, files_not_reviewed=[], files_partially_reviewed=[]),
        audit=dict(head=HEAD, files=["main.py"], opened=[], model="test", effort="medium", since=None),
    )


def comment_for(req):
    raw = json.dumps(req, separators=(",", ":")).encode()
    job = hashlib.sha256(raw).hexdigest()
    body = f"<!-- babysitpr:v2 {job} requested {base64.b64encode(raw).decode()} -->"
    return dict(
        user={"login": "tester"},
        body=body,
        id=1,
        issue_url="https://api.github.com/repos/example/app/issues/7",
        created_at="2026-01-01T10:00:00Z",
    )


def test_request_binding(req):
    comment = comment_for(req)
    assert worker.parse_request(comment["body"])[1] == req
    assert worker.parse_request("quoted " + comment["body"]) is None
    with pytest.raises(ValueError):
        worker.parse_request(comment["body"].replace(comment["body"].split()[2], "0" * 64))
    with pytest.raises(ValueError):
        worker.parse_request(comment_for(dict(req, scope="challenge"))["body"])


def test_validate_finding_and_explicit_exclusions(req, report, tmp_path):
    (tmp_path / "example_app.exclude").write_text("spec.xlsx\n")
    item = dict(
        issue_header="Rounding",
        issue_content="Lost cents",
        relevant_file="main.py\n",
        severity="major\n",
        trigger="Half cent",
        introduced_by="New rounding",
        start_line=2,
        end_line=3,
        fix="Round once",
    )
    report["review"]["key_issues_to_review"] = [item]
    worker.validate(report, req, ["main.py", "spec.xlsx", "bun.lock"])
    assert report["audit"]["excluded"] == ["bun.lock", "spec.xlsx"]
    assert item["severity"] == "major"
    for change in (
        dict(start_line=True),
        dict(issue_content=" "),
        dict(trigger=""),
        dict(severity="maybe"),
        dict(relevant_file="other.py"),
    ):
        report["review"]["key_issues_to_review"] = [dict(item, **change)]
        with pytest.raises(ValueError):
            worker.validate(report, req, ["main.py"])


def test_fail_closed(req, report):
    with pytest.raises(ValueError, match="missing paths"):
        worker.validate(report, req, ["main.py", "other.py"])
    with pytest.raises(ValueError, match="baseline"):
        worker.validate(report, dict(req, scope="incremental", since=BASE), ["main.py"])
    report["audit"]["opened"] = ["README.md"]
    with pytest.raises(ValueError, match="Unproven"):
        worker.validate(report, dict(req, mode="deep"), ["main.py"])
    report["review"]["security_concerns"] = "Broken permissions"
    with pytest.raises(ValueError, match="Unclassified"):
        worker.validate(report, req, ["main.py"])
    report["coverage"]["failed_chunks"] = 1
    with pytest.raises(ValueError, match="Partial"):
        worker.validate(report, req, ["main.py"])


def test_crash_before_patch_resumes_without_rereview(monkeypatch, tmp_path, req, report):
    key = Ed25519PrivateKey.generate()
    (tmp_path / "signing.pem").write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    comment = comment_for(req)
    execute = Mock(return_value=report)
    api = Mock(side_effect=[comment, comment, ConnectionError(), comment, {}])
    monkeypatch.setattr(worker, "api", api)
    monkeypatch.setattr(worker, "execute", execute)
    worker.process(REPO, "other", comment)
    api.assert_not_called()
    with pytest.raises(ConnectionError):
        worker.process(REPO, "tester", comment)
    worker.process(REPO, "tester", comment)
    execute.assert_called_once()
    assert api.call_args_list[2] == api.call_args_list[-1]
    result = api.call_args.args[-1]
    assert result.startswith("body=**PR-Agent** · No major or critical findings.")
    assert "## Native review" not in result
    assert result.endswith(" -->")
    raw, signature = map(base64.b64decode, result.split()[-2].split("."))
    key.public_key().verify(signature, raw)
    decoded = json.loads(zlib.decompress(raw))
    assert "markdown" not in decoded["report"]
    assert decoded["request"] == req
    assert decoded["comment"] == comment["id"]


def test_paginated_inbox_keeps_cursor_on_transport_failure(monkeypatch, tmp_path):
    api = Mock(return_value=[[1], [2]])
    process = Mock(side_effect=[None, ConnectionError(), None, None])
    monkeypatch.setattr(worker, "api", api)
    monkeypatch.setattr(worker, "process", process)
    with pytest.raises(ConnectionError):
        worker.inbox(REPO, "tester")
    assert not list(tmp_path.glob("*.cursor"))
    worker.inbox(REPO, "tester")
    ids = [call.args[-1] for call in process.call_args_list]
    assert sorted(ids[:2]) == sorted(ids[2:]) == [1, 2]
    assert api.call_args.args[-2:] == ("--paginate", "--slurp")
    assert (tmp_path / "example_app.cursor").is_file()


def test_stale_draft_does_not_run(monkeypatch, req):
    monkeypatch.setattr(
        worker, "api", lambda *_: dict(base={"sha": BASE}, head={"sha": HEAD}, state="open", draft=False)
    )
    with pytest.raises(ValueError, match="Stale draft"):
        worker.execute(REPO, 7, req)


def test_exact_incremental_commit_without_comment(monkeypatch):
    monkeypatch.setenv("BABYSIT_V2", "1")
    monkeypatch.setenv("BABYSIT_SINCE", BASE)
    provider = object.__new__(GithubProvider)
    provider.pr_commits = [SimpleNamespace(sha=BASE), SimpleNamespace(sha=HEAD)]
    provider.incremental = SimpleNamespace()
    assert provider.get_commit_range() == provider.pr_commits[1:]
    assert provider.incremental.last_seen_commit.sha == BASE
    monkeypatch.setenv("BABYSIT_SINCE", HEAD)
    with pytest.raises(ValueError, match="baseline"):
        provider.get_commit_range()


def test_sources_resolve_only_bounded_regular_files(monkeypatch):
    def entry(path, mode="100644"):
        return dict(path=path, size=1, type="blob", sha=HEAD, mode=mode)

    api = Mock(
        side_effect=[
            dict(
                truncated=False,
                tree=[entry("src/main.py"), entry(".env"), entry(".cache/other.py"), entry("link.py", "120000")],
            ),
            dict(content=base64.b64encode(b"value = 7").decode()),
        ]
    )
    monkeypatch.setattr(codex_context, "github", api)
    sources = codex_context.Sources(REPO, HEAD)
    opened = set()
    assert "value = 7" in sources.excerpts([{"file": p} for p in (".env", "other.py", "link.py", "main")], opened)
    assert opened == {"src/main.py"}
    assert api.call_count == 2


def test_rejected_blocker_requires_explicit_independent_decision(req, report):
    issue = "d" * 20
    req.update(scope="challenge", mode="deep", context=json.dumps({"rounds": [{"rejected": [{"id": issue}]}]}))
    report["audit"]["opened"] = ["main.py"]
    with pytest.raises(ValueError, match="Missing independent"):
        worker.validate(report, req, ["main.py"])
    decision = dict(id=issue, verdict="upheld", reason="Still present")
    report["review"]["disputes"] = [decision]
    with pytest.raises(ValueError, match="Unreported disputed"):
        worker.validate(report, req, ["main.py"])
    decision.update(verdict="dismissed", reason="Handled in caller")
    worker.validate(report, req, ["main.py"])


def test_timer_defers_busy_review_without_advancing_cursor(tmp_path, monkeypatch, req):
    monkeypatch.setenv("BABYSIT_REVIEW_SLOTS", "2")
    cursor = tmp_path / "example_app.cursor"
    cursor.write_text("2025-01-02T03:04:05Z")
    comment = comment_for(req)
    monkeypatch.setattr(worker, "pages", lambda *_: [comment])
    process = Mock()
    monkeypatch.setattr(worker, "process_locked", process)
    with worker.capacity(REPO, req["number"]):
        worker.inbox(REPO, "tester")
        process.assert_not_called()
        assert cursor.read_text() == "2025-01-02T03:04:05Z"
        with worker.capacity(REPO, 28), worker.capacity(REPO, 29, wait=False) as acquired:
            assert acquired is False
    worker.inbox(REPO, "tester")
    process.assert_called_once()
    assert cursor.read_text() != "2025-01-02T03:04:05Z"


def test_shared_capacity_and_recovery(monkeypatch, tmp_path):
    import os
    from contextlib import ExitStack

    monkeypatch.delenv("BABYSIT_REVIEW_SLOTS", raising=False)
    assert worker.max_reviews() == 5
    with ExitStack() as stack:
        def acquire(pr):
            return stack.enter_context(worker.capacity(REPO, pr, wait=False))

        assert all(acquire(n) for n in range(5))
        assert not acquire(5)
        assert not acquire(1)
    monkeypatch.setenv("BABYSIT_REVIEW_SLOTS", "3")
    marker = tmp_path / "quota"
    marker.touch()
    os.utime(marker, (1000, 1000))
    for age, expected in [(0, 0), (119, 0), (120, 1), (180, 2), (240, 3), (900, 3)]:
        monkeypatch.setattr(worker.time, "time", lambda age=age: 1000 + age)
        assert worker.available_limit() == expected
        with ExitStack() as stack:
            assert all(acquire(n) for n in range(expected))
            assert not acquire(9)
    monkeypatch.setenv("BABYSIT_REVIEW_SLOTS", "0")
    with pytest.raises(ValueError):
        worker.max_reviews()


def test_quota_defers_original_comment(monkeypatch, tmp_path, req):
    from pathlib import Path

    comment = comment_for(req)
    cursor = tmp_path / "example_app.cursor"
    cursor.write_text("2025-01-02T03:04:05Z")
    monkeypatch.setattr(worker, "pages", lambda *_: [comment])
    read = Mock(return_value=comment)
    monkeypatch.setattr(worker, "api", read)
    monkeypatch.setattr(worker, "instructions", lambda *_: "rules")
    monkeypatch.setattr(worker, "gh", lambda *_: "test")

    def limited(args, **kwargs):
        Path(kwargs["env"]["BABYSIT_QUOTA_FILE"]).touch()
        raise worker.subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(worker.subprocess, "run", limited)
    monkeypatch.setattr(worker, "execute", worker.run_cli)
    worker.inbox(REPO, "tester")
    read.assert_called_once_with(REPO, "issues/comments/1")
    assert cursor.read_text() == "2025-01-02T03:04:05Z"
    assert worker.available_limit() == 0
    assert not list((tmp_path / "receipts").iterdir())


@pytest.mark.parametrize("scope", ["full", "incremental", "challenge"])
def test_v3_uses_the_benchmark_prompt_and_medium_on_every_pass(monkeypatch, req, scope):
    from pathlib import Path

    from scripts import pr_candidate

    issue = "b" * 20
    req.update(policy=4, scope=scope, since=BASE if scope == "incremental" else None,
               _paths=["main.py"], _rules="ticket evidence",
               mode="deep" if scope == "challenge" else "standard",
               context=json.dumps({"rounds": [{"rejected": [{"id": issue}]}]}))
    assert worker.parse_request(comment_for(req)["body"])[1] == req
    monkeypatch.setattr(worker, "gh", lambda *args: "")
    monkeypatch.setenv("PR_AGENT_CODEX_MODEL", "legacy")

    def cli(args, env, **kwargs):
        prompt = pr_candidate.round_prompt(scope == "incremental")
        if scope == "challenge":
            assert issue in env["PR_REVIEW_PROMPT__SYSTEM"]
            assert env["PR_REVIEW_PROMPT__SYSTEM"].startswith(prompt)
        else:
            assert env["PR_REVIEW_PROMPT__SYSTEM"] == prompt
        assert env["PR_AGENT_CODEX_MODEL"] == "gpt-6.3-astra"
        assert env["PR_AGENT_CODEX_EFFORT"] == "medium"
        assert env["BABYSIT_SERIAL_CHUNKS"] == "1"
        assert env["CONFIG__MAX_MODEL_TOKENS"] == "192000"
        assert env["PR_REVIEWER__REQUIRE_TICKET_ANALYSIS_REVIEW"] == "false"
        assert "ticket evidence" in Path(env["BABYSIT_RULES"]).read_text()
        Path(args[args.index("--output") + 1]).write_text("ok")
        Path(args[args.index("--json-output") + 1]).write_text("{}")
    monkeypatch.setattr(worker.subprocess, "run", cli)
    assert worker.run_cli(REPO, 7, req)["markdown"] == "ok"


def test_v3_rejects_wrong_model_or_effort(req, report):
    req.update(policy=4)
    for model, effort in (("gpt-6.2-sol", "medium"), ("gpt-6.3-astra", "low")):
        report["audit"].update(model=model, effort=effort)
        with pytest.raises(ValueError, match="Wrong V3"):
            worker.validate(report, req, ["main.py"])


def test_v3_deep_signed_result_has_one_pass(monkeypatch, req, report):
    req.update(policy=4, mode="deep")
    report["audit"].update(model="gpt-6.3-astra", opened=["main.py"])
    monkeypatch.setattr(worker, "pinned", lambda *_: {"main.py": "example"})
    monkeypatch.setattr(worker, "intent", lambda *_: "ticket")
    monkeypatch.setattr(worker, "run_cli", lambda *args: report)
    result = worker.review_change(REPO, 7, req, ["main.py"])
    assert result["audit"]["profile"] == "v3"
    assert [p["role"] for p in result["audit"]["passes"]] == ["general"]
