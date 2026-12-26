"""Run review-round fixtures through PR-Agent's real plain-diff provider, without publishing."""

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path


def recount(patch):
    """The hand-written eval cases have illustrative hunk sizes. Only recompute header counts."""
    lines = patch.splitlines(keepends=True)
    for i, line in enumerate(lines):
        match = re.match(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@(.*)", line)
        if not match:
            continue
        old = new = 0
        for row in lines[i + 1 :]:
            if row.startswith("@@"):
                break
            old += row.startswith((" ", "-"))
            new += row.startswith((" ", "+"))
        lines[i] = f"@@ -{match[1]},{old} +{match[2]},{new} @@{match[3]}\n"
    return "".join(lines).rstrip("\n") + "\n"


def run(case, rules, *, role="general", functional_prompt=None):
    with tempfile.TemporaryDirectory() as work:
        output = Path(work) / "report.json"
        context = rules + "\nIntent: " + case["intent"] + "\n" + case.get("review_guide", "")
        env = dict(
            os.environ,
            BABYSIT_V2="1",
            PR_AGENT_CODEX_EFFORT="medium" if role == "general" else "low",
            BABYSIT_QUOTA_FILE=str(Path(work) / "quota"),
            BABYSIT_MODE="standard",
            PR_AGENT_USE_CODEX="1",
            CONFIG__FALLBACK_MODELS="[]",
            PR_REVIEWER__EXTRA_INSTRUCTIONS=context,
        )
        if functional_prompt is not None:
            # Offline comparison only. Never change service or repository configuration.
            env.update(PR_REVIEWER__REQUIRE_SECURITY_REVIEW="false", CONFIG__USE_REPO_SETTINGS_FILE="false",
                       BABYSIT_RULES="", BABYSIT_ANCHORS="", BABYSIT_ROLE=role)
            if functional_prompt:
                env.update(PR_REVIEW_PROMPT__SYSTEM=functional_prompt, PR_REVIEWER__REQUIRE_TESTS_REVIEW="false",
                           PR_REVIEWER__REQUIRE_ESTIMATE_EFFORT_TO_REVIEW="false")
        full = case.get("whole_change", False)
        if full:
            if not functional_prompt:
                raise ValueError("Missing functional review prompt")
            # No working-tree enrichment from the benchmark runner's own checkout.
            context_file = Path(work) / "context.txt"
            context_file.write_text(case.get("review_context", context))
            env.update(PYTHONPATH=str(Path(__file__).resolve().parents[1]), BABYSIT_RULES=str(context_file),
                       PR_REVIEWER__EXTRA_INSTRUCTIONS="", CONFIG__USE_GLOBAL_SETTINGS_FILE="false",
                       CONFIG__PROPAGATE_COMMAND_ERRORS="true", PR_REVIEWER__ENABLE_LARGE_PR_CHUNKING="true",
                       CONFIG__MAX_MODEL_TOKENS="192000", CONFIG__REPO_CONTEXT_FILES="[]",
                       PR_REVIEWER__MAX_NUMBER_OF_CALLS="6", BABYSIT_SERIAL_CHUNKS="1")
        result = subprocess.run(
            [sys.executable, "-m", "pr_agent.cli", "--stdin", "--json-output", str(output), "review"],
            input="".join(case["files"].values()) if full else "".join(map(recount, case["files"].values())),
            cwd=work if full else None,
            text=True,
            env=env,
            stdout=sys.stderr,
            check=False,
            timeout=900,
        )
        if (Path(work) / "quota").exists():
            from scripts import review_worker
            (review_worker.HOME / "quota").touch(mode=0o600)
            raise review_worker.QuotaExceeded("Codex usage limit")
        result.check_returncode()
        report = json.loads(output.read_text())
        if set(case["files"]) - set(report["audit"]["files"]):
            raise ValueError("Missing diff in model request")
        return report


if __name__ == "__main__":
    print(json.dumps(run(json.load(sys.stdin), Path(sys.argv[1]).read_text())))
