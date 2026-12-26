"""Single-consumer GitHub review queue. Run from the checkout with a systemd user timer."""
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path


def gh(*args):
    return subprocess.check_output(["gh", *args], text=True, timeout=60).strip()


def api(path, *args):
    return json.loads(gh("api", f"repos/{os.environ['REVIEW_REPO']}/{path}", *args))


def eligible(pr, sha, repo):
    return (pr["state"] == "open" and pr["draft"] and pr["head"]["sha"] == sha
            and (pr["head"]["repo"] or {}).get("full_name") == repo)


def validate_coverage(data):
    coverage = data["coverage"]
    issues = data["review"]["key_issues_to_review"]
    if not isinstance(issues, list) or not all(isinstance(item, dict) and item.get("issue_content") for item in issues):
        raise ValueError("Malformed findings")
    if (coverage["total_chunks"] < 1 or coverage["failed_chunks"] != 0
            or coverage["files_not_reviewed"] != [] or coverage["files_partially_reviewed"] != []):
        raise ValueError("Partial review")


def encode_report(data):
    validate_coverage(data)
    payload = json.dumps(data, ensure_ascii=False).encode()
    encoded = base64.b64encode(payload).decode()
    if len(encoded) > 64000:
        raise ValueError("Report exceeds GitHub comment limit")
    return encoded


def review(number, sha):
    repo = os.environ["REVIEW_REPO"]
    if not eligible(api(f"pulls/{number}"), sha, repo):
        return "stale"
    env = dict(os.environ, PR_AGENT_USE_CODEX="1", GITHUB__USER_TOKEN=gh("auth", "token"),
               CONFIG__FALLBACK_MODELS="[]", CONFIG__USE_REPO_SETTINGS_FILE="false",
               CONFIG__PUBLISH_OUTPUT_PROGRESS="false", CONFIG__MAX_MODEL_TOKENS="64000",
               CONFIG__PROPAGATE_COMMAND_ERRORS="true", PR_REVIEWER__ENABLE_REVIEW_LABELS_SECURITY="false",
               PR_REVIEWER__ENABLE_REVIEW_LABELS_EFFORT="false")
    with tempfile.TemporaryDirectory() as work:
        report = Path(work) / "report.json"
        subprocess.run([sys.executable, "-m", "pr_agent.cli", "--pr_url",
                        f"https://github.com/{repo}/pull/{number}", "--json-output", str(report), "review"],
                       env=env, check=True, timeout=1500)
        if not eligible(api(f"pulls/{number}"), sha, repo):
            return "stale"
        return "completed " + encode_report(json.loads(report.read_text()))


def main():
    comments = api("issues/comments?sort=updated&direction=desc&per_page=100")
    for comment in reversed(comments):
        if comment["user"]["login"] != os.environ["REVIEW_OPERATOR"]:
            continue
        match = re.fullmatch(r"<!-- babysitpr:v1 ([0-9a-f]{40}) requested -->", comment["body"])
        if not match:
            continue
        sha = match[1]
        number = int(comment["issue_url"].split("/")[-1])
        print(f"Reviewing #{number} at {sha}", flush=True)
        try:
            result = review(number, sha)
        except Exception as error:
            print(f"Review failed: {error}", flush=True)
            result = "failed"
        state = result.split(" ", 1)[0]
        body = f"PR-Agent · {sha[:12]} · {state}\n<!-- babysitpr:v1 {sha} {result} -->"
        api(f"issues/comments/{comment['id']}", "-X", "PATCH", "-f", f"body={body}")


if __name__ == "__main__":
    main()
