"""Import legacy evidence from an operator-controlled offline clone, retaining distinct provenance."""

import argparse
import collections
import hashlib
import itertools
import json
import os
import re
import subprocess
from pathlib import Path

from scripts import review_worker as worker
from scripts.history_replay import git, source
from scripts.review_corpus import Archive, connect, digest, sha


def partition(rows, frozen=None):
    """Keep the entire implementation together. Find the closest achievable quarter by family count."""
    fixed = dict(frozen or {})
    groups = collections.defaultdict(set)
    for r in rows:
        groups[r["branch"]].add(r["family"])
    choices = {0: set()}
    for key in sorted(groups, key=digest):
        if key in fixed:
            continue
        for size, members in list(choices.items()):
            choices.setdefault(size + len(groups[key]), members | {key})
    want = sum(map(len, groups.values())) / 4 - sum(len(groups[k]) for k in groups if fixed.get(k) == "holdout")
    chosen = choices[min(choices, key=lambda count: (abs(count-want), -count))]
    return {k: fixed.get(k, "holdout" if k in chosen else "train") for k in groups}


def merge_index(repo, tip):
    mapping = {}
    history = git(repo, "log", "--first-parent", "--format=%H %s", sha(tip)).decode().splitlines()
    for line in history:
        if m := re.search(r"Merge pull request #(\d+) from [^/]+/(.+)$", line):
            mapping.setdefault(m[2], (line[:40], int(m[1])))
    return mapping


def path_check(path):
    if (not path or path.startswith(("/", "-")) or ".." in Path(path).parts
            or not re.fullmatch(r"[\w./$()@ +-]+", path)):
        raise ValueError("Invalid source path")
    return path


def proof_for(repo, row, finding, proof):
    if not proof or proof["red"] < 2 or proof["green"] < 2 or not proof["names"]:
        return False
    if proof["test"] not in row["tests"] or proof["path"] != finding["path"]:
        return False
    test = path_check(proof["test"])
    blob = source(repo, row["fix"], test)
    return (hashlib.sha256(blob).hexdigest() == proof["blob"]
            and all(name.encode() in blob for name in proof["names"]))


def capture(archive, repo, row, case, proof):
    path = path_check(case["path"])
    base = sha(row["base"])
    snapshots = {}
    for key in ("old", "fix"):
        revision = sha(row[key])
        patch = git(repo, "diff", "--no-ext-diff", "--no-textconv", base, revision, "--", path)
        if not patch or len(patch) > 96000 or b"GIT binary patch" in patch:
            return False
        snapshots[key] = patch
        snapshots[key + "_source"] = source(repo, revision, path)
    if snapshots["old"] == snapshots["fix"]:
        return False
    for extra in proof.get("files", []):
        if extra != path:
            for key in ("old", "fix"):
                snapshots[key + ":" + extra] = source(repo, row[key], path_check(extra))
    snapshots["test"] = source(repo, row["fix"], proof["test"])
    case["objects"] = {}
    for name, blob in snapshots.items():
        key = archive.git("hash-object", "-w", "--stdin", data=blob).decode().strip()
        archive.git("update-ref", "refs/history/" + key, key)
        case["objects"][name] = key
    case["proof"] = proof
    return True


def archive_commits(archive, repo, refs):
    # The source clone is disposable. Import reachable objects without working trees or remotes.
    refs = sorted({sha(ref) for ref in refs if ref})
    missing = []
    for revision in refs:
        try:
            if archive.git("rev-parse", "--verify", "refs/corpus/" + revision).decode().strip() == revision:
                continue
        except subprocess.CalledProcessError:
            pass
        missing.append(revision)
    for start in range(0, len(missing), 80):
        batch = missing[start:start + 80]
        archive.git("fetch", "--atomic", "--no-tags", "--no-recurse-submodules", str(repo.resolve()),
                    *(f"{oid}:refs/corpus/{oid}" for oid in batch))


def verified_match(criteria, text):
    text = text.casefold()
    return bool(criteria) and all(any(term.casefold() in text for term in group) for group in criteria)


def ingest(db, root, repo, manifest, proofs, tip, criteria=None):
    target = manifest["repo"]
    archive = Archive(root, target)
    mapping = merge_index(repo, tip)
    pairs = {(p["old"], p["fix"], p["path"]): p for p in proofs}
    db.execute("CREATE TABLE IF NOT EXISTS legacy_rounds(id TEXT PRIMARY KEY, target TEXT, data TEXT)")
    existing = {v["branch"]: v["split"] for v in (
        json.loads(r[0]) for r in db.execute("SELECT data FROM cases WHERE status='historical'"))}
    rows = []
    rounds = list(manifest["rounds"])
    archive_commits(archive, repo, (row[k] for row in rounds for k in ("old", "fix", "base")))
    for row in rounds:
        old, fix, branch = sha(row["old"]), sha(row["fix"]), row["branch"]
        number = row.get("pr")
        if branch in mapping:
            merge, pr = mapping[branch]
            if not subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor", fix, merge]).returncode:
                number = pr
        target_id = f"{target}#{number}" if number else f"{target}#legacy-{digest(branch)[:16]}"
        db.execute("INSERT OR REPLACE INTO legacy_rounds VALUES(?,?,?)",
                   (digest(target, old, fix), target_id, json.dumps(row)))
        for f in row["findings"]:
            event = digest(target, old, fix, f["family"])
            case = dict(f, branch=branch, old=old, fix=fix, base=row["base"], round=row["round"],
                        pr=number, id=event, roles=None, reviewers=[], model=None, origin_kind="legacy")
            status = "contested" if f["disposition"] == "disputed" else "unverified"
            proof = pairs.get((old, fix, f["path"]))
            if (proof and row["base"] and f["touched"] and f["disposition"] == "corrected"
                    and f["severity"] in ("major", "critical") and proof_for(repo, row, f, proof)):
                related = [other for other in row["findings"] if other["path"] == f["path"]
                           and other["disposition"] == "corrected"]
                case["proof"] = proof
                if len(related) > 1:
                    status = "ambiguous"
                elif capture(archive, repo, row, case, proof):
                    status = "historical"
                    case["intent"] = row.get("reference_intent") or (
                        "Review this change against its existing behavior and contract.")
            rows.append((target_id, case, status))
    # Do not score the next defective state as an unconditional clean control.
    faulty = {c["objects"]["old_source"] for _, c, s in rows if s == "historical"}
    usable = [c for _, c, s in rows if s == "historical" and c["objects"]["fix_source"] not in faulty]
    split = partition(usable, existing)
    counts = collections.Counter()
    with db:
        for target_id, case, status in rows:
            if status == "historical":
                if case["objects"]["fix_source"] in faulty:
                    status = "intermediate"
                else:
                    case["split"] = split[case["branch"]]
                    if criteria is not None:
                        case["criteria"] = criteria.get(case["family"][:8])
                        if not case["criteria"]:
                            status = "ambiguous"
            counts[status] += 1
            db.execute("INSERT INTO cases VALUES(?,?,?,?,?) ON CONFLICT(event) DO UPDATE SET "
                       "status=excluded.status, data=excluded.data, target=excluded.target "
                       "WHERE excluded.status IN ('historical','intermediate') OR cases.status!='historical' "
                       "OR json_type(excluded.data, '$.criteria')='array'",
                       (case["id"], case["family"], target_id, status, json.dumps(case)))
    return counts


def replay_items(archive, row, family):
    from scripts.corpus_bench import CATCH, CLEAN, matcher

    def match(f, text):
        if row.get("criteria"):
            return f["relevant_file"] == row["path"] and verified_match(
                row["criteria"], f["issue_header"] + " " + f["issue_content"])
        return matcher(row)(f, text)

    for key, suite in (("old", CATCH), ("fix", CLEAN)):
        patch = archive.git("cat-file", "blob", sha(row["objects"][key])).decode()
        yield dict(case=family, severity=row["severity"], suite=suite, source="history", domain=row["domain"],
                   split=row["split"], pattern=match,
                   input=dict(files={row["path"]: patch}, intent=row["intent"],
                              review_guide=archive.guide(row[key], row["path"], patch)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("tip")
    parser.add_argument("proofs", nargs="+", type=Path)
    parser.add_argument("--criteria", type=Path)
    parser.add_argument("--leads", type=Path)
    parser.add_argument("--origin-proofs", nargs="+", type=Path)
    parser.add_argument("--root", type=Path, default=worker.HOME / "corpus")
    args = parser.parse_args()
    os.umask(0o077)
    records = list(itertools.chain.from_iterable(map(json.loads, p.read_text().splitlines()) for p in args.proofs))
    db = connect(args.root)
    manifest = json.loads(args.manifest.read_text())
    criteria = json.loads(args.criteria.read_text()) if args.criteria else None
    print(ingest(db, args.root, args.repo, manifest, records, args.tip, criteria))
    if args.leads:
        from scripts.history_origins import save
        witnesses = [json.loads(line) for p in (args.origin_proofs or []) for line in p.read_text().splitlines()]
        archive_commits(Archive(args.root, manifest["repo"]), args.repo,
                        (w[k] for w in witnesses for k in ("old", "fix")))
        save(db, manifest["repo"], json.loads(args.leads.read_text()), witnesses)
    print([tuple(r) for r in db.execute("SELECT status,count(*),count(DISTINCT family) FROM cases GROUP BY status")])
