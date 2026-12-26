"""Read the pre-babysitpr review journal. Export structured evidence, never logs or executable commands."""

import argparse
import collections
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

SHA = re.compile("[0-9a-f]{40}")
TEST = re.compile(r"/(?:tests?|postgresTest|integrationTest)/|(?:test|spec)(?:s)?\.", re.IGNORECASE)
SOURCE = re.compile(r"\.(?:jsx?|tsx?|java|kt|py|go|rs)$")


def git(repo, *args):
    return subprocess.check_output(["git", "-C", repo, *args], env=dict(os.environ, GIT_NO_LAZY_FETCH="1"),
                                   text=True, timeout=60, stderr=subprocess.DEVNULL).strip()


def journal(root):
    for folder, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if not re.fullmatch(r"round-\d+|journeys|stalls|stack|evidence", d)]
        for name in sorted(names):
            if re.fullmatch(r"round-\d+\.json", name):
                yield Path(folder) / name


def read(path, default):
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 4_194_304:
        return default
    try:
        return json.loads(path.read_bytes())
    except (ValueError, UnicodeError):
        return default


def domain(path):
    p = path.lower()
    for category in ("interest", "repayment", "accounting", "ledger", "product", "teller", "loan", "payment",
                     "customer", "report", "deposit", "migration"):
        if category in p:
            return category
    return path.split("/")[0]


def family(repo, path, title, trigger):
    # Keep alternate phrasings for one symbol and reproducer in the same partition.
    tags = [repo, domain(path), Path(path).stem, title, trigger]
    normalized = "\n".join(" ".join(re.findall(r"\w+", part.casefold())) for part in tags)
    return hashlib.sha256(normalized.encode()).hexdigest()


def intent(folder):
    # Take only the opening PR summary archived BEFORE review. Never copy a prompt, verdict or logs.
    for file in sorted(folder.glob("review-*.prompt")):
        if file.is_symlink() or file.stat().st_size > 4_194_304:
            continue
        block = file.read_text().partition("\n<intent>\n")[2].partition("</intent>")[0]
        if not block:
            continue
        block = re.split(r"(?im)^##? (?:tests?|review|verification|evidence|checks|validation|fixes|notes)\b", block)[0]
        if re.search(r"(?i)secret|token=|password|private key|://[^/\s]+@|gh[pousr]_", block):
            return ""
        return block.strip()[:1200]
    return ""


def export(repo, target):
    root = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")) / "review"
    merged = {}
    for line in git(repo, "log", "--first-parent", "--format=%T %s", "origin/HEAD").splitlines():
        if m := re.search(r"\(#(\d+)\)$", line):
            merged[line[:40]] = int(m[1])
    rounds = {}
    landed = {}
    counts = collections.Counter()
    for path in journal(root):
        r = read(path, {})
        if not isinstance(r, dict):
            continue
        if r.get("tree") in merged:
            landed[path.parent] = merged[r["tree"]]
        if r.get("majors") and r.get("commit") and r.get("head"):
            rounds[r["head"], r["commit"]] = (path, r)
    result = []
    for (old, fix), (path, r) in sorted(rounds.items()):
        folder = path.with_suffix("")
        counts["rounds"] += 1
        if re.fullmatch("[0-9a-f]{10}", fix):
            fix = git(repo, "rev-parse", "--verify", fix + "^{commit}")
        if not all(SHA.fullmatch(s) for s in (old, fix)):
            counts["invalid"] += 1
            continue
        try:
            changed = git(repo, "diff", "--no-ext-diff", "--no-textconv", "--name-only", old, fix).splitlines()
        except subprocess.CalledProcessError:
            counts["missing"] += 1
            continue
        tests = sorted(p for p in changed if TEST.search(p))
        if tests:
            counts["with_tests"] += 1
            if any(f.get("file") in changed and not TEST.search(f["file"]) for f in r["majors"]):
                counts["overlap"] += 1
        base = folder / "base"
        base = base.read_text().strip() if base.is_file() and not base.is_symlink() else ""
        correction = read(folder / "fix.json", {})
        fixed = {title for title in correction.get("fixed", []) if isinstance(title, str)}
        rejected = {d.get("title") for d in r.get("rejected", []) if isinstance(d, dict)}
        labels = {}
        for file in folder.glob("review-*.json"):
            review = read(file, {})
            for f in (review.get("findings", []) if isinstance(review, dict) else []):
                if isinstance(f, dict):
                    labels[f.get("file"), f.get("title")] = f.get("severity")
        cases = []
        for f in r["majors"]:
            source, title = f["file"], f["title"]
            trigger = f.get("trigger", "")
            severity = f.get("severity") or labels.get((source, title))
            status = "disputed" if title in rejected else "corrected" if title in fixed else "unverified"
            counts[status] += 1
            cases.append(dict(path=source, line=f["line"], title=title[:350], trigger=trigger[:600],
                              cause=f.get("why", "")[:900], severity=severity, domain=domain(source),
                              family=family(target, source, title, trigger), disposition=status,
                              touched=source in changed and not TEST.search(source) and bool(SOURCE.search(source))))
        result.append(dict(old=old, fix=fix, base=base if SHA.fullmatch(base) else None,
                           branch=str(path.parent.relative_to(root)), round=r["round"], pr=landed.get(path.parent),
                           summary=intent(folder) if cases else "",
                           tests=tests, findings=cases))
    return dict(repo=target, rounds=result, counts=dict(counts))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("target")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    payload = export(args.repo, args.target)
    with args.output.open("x") as stream:
        json.dump(payload, stream)
    print(payload["counts"])
