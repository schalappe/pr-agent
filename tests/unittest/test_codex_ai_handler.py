import asyncio
import sys

import pytest

from pr_agent.algo.ai_handlers.codex_ai_handler import CodexAIHandler


@pytest.mark.parametrize("behavior", ["ok", "empty", "error", "timeout"])
def test_codex_completion(tmp_path, monkeypatch, behavior):
    binary = tmp_path / "codex"
    binary.write_text(f"""#!{sys.executable}
import os, sys, time
assert 'OPENAI_API_KEY' not in os.environ and 'GITHUB_TOKEN' not in os.environ
assert 'read-only' in sys.argv and '--ignore-user-config' in sys.argv
assert 'gpt-6.2-sol' in sys.argv
prompt = sys.stdin.read()
assert 'instructions' in prompt and 'diff data' in prompt
if '{behavior}' == 'timeout':
    time.sleep(10)
if '{behavior}' == 'error':
    sys.exit(1)
open(sys.argv[sys.argv.index('-o') + 1], 'w').write('' if '{behavior}' == 'empty' else 'review: ok')
""")
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "unused")
    monkeypatch.setenv("GITHUB_TOKEN", "unused")
    monkeypatch.delenv("PR_AGENT_CODEX_MODEL", raising=False)
    handler = CodexAIHandler()
    if behavior == "timeout":
        handler.timeout = 0.1
    call = handler.chat_completion("budget", "instructions", "diff data")
    if behavior == "ok":
        assert asyncio.run(call) == ("review: ok", "stop")
    else:
        with pytest.raises({"empty": ValueError, "error": RuntimeError, "timeout": TimeoutError}[behavior]):
            asyncio.run(call)


def test_quota_event_only_on_cli_error(tmp_path, monkeypatch):
    from pr_agent.algo.ai_handlers.codex_ai_handler import quota_failure

    assert not quota_failure(b'{"type":"item.completed","message":"429"}')
    assert not quota_failure(b'{"type":"error","message":"not logged in"}')
    assert quota_failure(b'{"type":"error","message":"rate_limit_exceeded"}')
    binary = tmp_path / "codex"
    binary.write_text(f"""#!{sys.executable}
import json, sys
assert '--json' in sys.argv
print(json.dumps(dict(type='turn.failed', error=dict(message="You've hit your usage limit"))))
sys.exit(1)
""")
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    marker = tmp_path / "quota"
    monkeypatch.setenv("BABYSIT_QUOTA_FILE", str(marker))
    with pytest.raises(RuntimeError, match="Codex CLI failed"):
        asyncio.run(CodexAIHandler()._run("test"))
    assert marker.exists()
