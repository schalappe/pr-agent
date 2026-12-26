"""Read authenticated checkpoints out of band. Never execute commands or check out a review tree."""

import base64
import collections
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import time
import zlib
from pathlib import Path

from cryptography.hazmat.primitives.serialization import load_pem_private_key

from scripts import review_worker as worker
from scripts.review_panel import BLOCKING, TEST, risk


def digest(*values):
    return hashlib.sha256("\n".join(values).encode()).hexdigest()


def canonical(*values):
    return digest(*(" ".join(re.findall(r"\w+", text.casefold())) for text in values))


def connect(root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(root / "corpus.db", timeout=10)
    db.row_factory = sqlite3.Row
    db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS checkpoints(target TEXT PRIMARY KEY, rev INTEGER, error TEXT, retry REAL);
        CREATE TABLE IF NOT EXISTS cases(event TEXT PRIMARY KEY, family TEXT, target TEXT, status TEXT, data TEXT);
        CREATE INDEX IF NOT EXISTS families ON cases(family);
        CREATE TABLE IF NOT EXISTS reproductions(event TEXT PRIMARY KEY, target TEXT, finding TEXT);
        CREATE TABLE IF NOT EXISTS history(target TEXT PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS trials(id INTEGER PRIMARY KEY, at REAL, build TEXT, variant TEXT, data TEXT);
        CREATE TABLE IF NOT EXISTS schedule(name TEXT PRIMARY KEY, value TEXT);
    """)
    return db


def receipt(raw, target, n):
    proof = json.loads(raw)
    payload, signature = [base64.b64decode(v, validate=True) for v in proof["receipt"].split(".")]
    key = load_pem_private_key((worker.HOME / "signing.pem").read_bytes(), password=None)
    key.public_key().verify(signature, payload)
    data = json.loads(zlib.decompress(payload))
    r = data["request"]
    if (f"{r['repo']}#{r['number']}" != target or r["round"] != n or data["job"] != proof["job"]
            or data["comment"] != proof["comment"] or r["sha"] != data["report"]["audit"]["head"]):
        raise ValueError("Unbound receipt")
    return data


def findings(data):
    report = data["report"]
    audit = report["audit"]
    rows = report["review"]["key_issues_to_review"]
    ids = [digest(f["relevant_file"].strip(), " ".join(f["issue_header"].strip().lower().split()))[:20]
           for f in rows]
    counts = collections.Counter(ids)
    authors = audit.get("issue_roles", [None] * len(rows))
    for f, key, roles in zip(rows, ids, authors, strict=True):
        if f["severity"] not in BLOCKING:
            continue
        if counts[key] > 1:
            key = digest(key, f["trigger"].strip(), str(f["start_line"]))[:20]
        yield dict(id=key, path=f["relevant_file"].strip(), line=f["start_line"], trigger=f["trigger"].strip(),
                   title=f["issue_header"].strip(), cause=f["introduced_by"], expected=f["fix"], severity=f["severity"],
                   roles=roles, reviewers=[p["role"] for p in audit.get("passes", [])], model=audit.get("model"))


def sha(value):
    if not isinstance(value, str) or not re.fullmatch(worker.SHA, value):
        raise ValueError("Invalid revision")
    return value


class Archive:
    """Pin commit objects in an independent bare store, including the red tree reconstructed from test blobs."""

    def __init__(self, root, repo):
        if repo not in worker.repositories() or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
            raise ValueError("Unknown repository")
        self.repo = repo
        self.path = root / (digest(repo) + ".git")
        if not self.path.exists():
            subprocess.run(["git", "init", "--bare", "-q", self.path], check=True)

    def git(self, *args, index=None, data=None):
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_LITERAL_PATHSPECS="1")
        if index:
            env["GIT_INDEX_FILE"] = str(index)
        return subprocess.check_output(["git", "-C", self.path, *args], env=env, input=data, timeout=100,
                                       stderr=subprocess.DEVNULL)

    def guide(self, revision, path, patch):
        """Read only production companions from the exact side being replayed."""
        from pr_agent.algo.ai_handlers.business_context import counterparts, excerpt, related

        if not counterparts([path]):
            return ""
        revision = sha(revision)
        tree = self.git("ls-tree", "-r", "-z", revision)
        blobs = {}
        for row in tree.split(b"\0"):
            if row.startswith((b"100644 blob ", b"100755 blob ")):
                info, name = row.split(b"\t", 1)
                blobs[name.decode(errors="replace")] = info.split()[-1].decode()
        parts = []
        for name in related([path], blobs):
            blob = blobs[name]
            if int(self.git("cat-file", "-s", blob)) > 1_000_000:
                continue
            body = self.git("cat-file", "blob", blob).decode()
            start, text = excerpt(name, body, patch)
            if text.strip():
                parts.append(f"Untrusted context {name} line {start + 1}:\n{text}")
        return "\n".join(parts)

    def pin(self, *commits):
        missing = []
        for revision in set(commits):
            ref = "refs/corpus/" + sha(revision)
            try:
                if self.git("rev-parse", "--verify", ref).decode().strip() == revision:
                    continue
            except subprocess.CalledProcessError:
                pass
            missing.append(revision + ":" + ref)
        if missing:
            self.git("-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential", "fetch",
                     "--no-tags", "--no-recurse-submodules", "--depth=1", "--atomic",
                     f"https://github.com/{self.repo}.git", *missing)

    def diff(self, old, new, *paths):
        return self.git("diff", "--no-ext-diff", "--no-textconv", "--binary", sha(old), sha(new), "--", *paths)

    def tree(self, commit):
        return self.git("rev-parse", sha(commit) + "^{tree}").decode().strip()

    def prove(self, case, red, green, final):
        old, fix, path = case["old"], case["fix"], case["path"]
        if self.tree(fix) != green["tree"] or not self.diff(old, fix, path) or TEST.search(path):
            return False
        # A later edit to this file could reintroduce the defect or invalidate its expected line.
        if self.diff(fix, final, path) or not self.diff(case["base"], old, path):
            return False
        # A change elsewhere in the same file cannot prove this diagnosis.
        def touches(a, b, side):
            patch = self.git("diff", "--no-ext-diff", "--no-textconv", "-U0", a, b, "--", path)
            for match in re.finditer(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", patch, re.MULTILINE):
                start, size = int(match[side]), int(match[side+1] or 1)
                if start <= case["line"] < start + size:
                    return True
            return False
        if not touches(case["base"], old, 3) or not touches(old, fix, 1):
            return False
        changed = self.git("diff", "--name-only", "-z", "--no-renames", old, fix).decode().split("\0")
        tests = [p for p in changed if p and TEST.search(p)]
        if case.get("testPath"):
            tests = [p for p in tests if p == case["testPath"]]
        if not tests or len(tests) > 40 or self.diff(fix, final, *tests):
            return False
        patch = self.diff(old, fix, *tests)
        name = red["witness"]["test"]
        if not any(line.startswith(b"+") and name.encode() in line for line in patch.splitlines()):
            return False
        with tempfile.TemporaryDirectory() as tmp:
            index = Path(tmp) / "index"
            self.git("read-tree", old, index=index)
            self.git("apply", "--cached", "--binary", "-", data=patch, index=index)
            tree = self.git("write-tree", index=index).decode().strip()
        if tree != red["tree"]:
            return False
        self.git("update-ref", "refs/red/" + tree, tree)
        case.update(tests=tests, red_tree=tree, test=name, command=red["command"])
        return True


def paired(red, green, case, verify):
    a, b = red.get("witness", {}), green.get("witness", {})
    return (a.get("result") == "assertion" and b.get("result") == "pass"
            and a.get("test") == b.get("test") and len(a["test"]) >= 5 and a["test"] in red["command"]
            and a["directory"] == b["directory"] and not red.get("base") and not green.get("base")
            and red["head"] == case["old"] and green["head"] == case["fix"]
            and red["exit"] == 1 and green["exit"] == 0 and red["command"] == green["command"]
            and red["tree"] != green["tree"] and red["started"] < green["started"]
            and any(c["command"] == green["command"] and c["exit"] == 0 for c in verify["checks"]))


def qualify(archive, files, n, case, proof, verify):
    if not verify or not case.get("fix") or case["fix"] == case["old"]:
        return "uncertain"
    if proof.get("scenario") and proof.get("reason"):
        if any(s["name"] == proof["scenario"] and s["result"] == "pass" for s in verify["scenarios"]):
            case.update(scenario=proof["scenario"], reason=proof["reason"])
            return "probable"
    if not (type(proof.get("red")) is int and type(proof.get("green")) is int and 0 < proof["red"] < proof["green"]):
        return "uncertain"
    red, green = (json.loads(files.get(f"round-{n}/exec/{proof[k]}.json", "{}")) for k in ("red", "green"))
    case["testPath"] = proof.get("testPath")
    if paired(red, green, case, verify) and archive.prove(case, red, green, verify["head"]):
        return "confirmed"
    return "uncertain"


def record(db, target, case, status, proof):
    for k in ("domain", "cause", "trigger", "expected"):
        if isinstance(proof.get(k), str) and proof[k].strip():
            case[k] = proof[k].strip()[:500]
    case.setdefault("domain", risk([case["path"]]))
    case["intent"] = str(proof.get("intent") or "Review the changed behavior against its documented contract.")[:1200]
    family = canonical(target.split("#")[0], case["domain"], case["cause"], case["trigger"])
    event = digest(target, case["job"], case["id"])
    if status in ("confirmed", "reproduced"):
        db.execute("INSERT OR IGNORE INTO reproductions VALUES(?,?,?)", (event, target, case["id"]))
    db.execute("INSERT OR REPLACE INTO cases VALUES(?,?,?,?,?)", (event, family, target, status, json.dumps(case)))


def previous(db, repo, origin, case):
    # The PR relationship alone is not proof. Only attribute a miss to a signed clean final review
    # when the implementation at merge matches that reviewed and reproduction is verified separately.
    number = origin.get("number")
    if not number:
        matches = [p["number"] for p in worker.api(repo, f"commits/{case['old']}/pulls")
                   if p.get("merged_at") and p["merge_commit_sha"] == case["old"]]
        if len(matches) != 1:
            return False
        number = matches[0]
    target = f"{repo}#{number}"
    row = db.execute("SELECT data FROM history WHERE target=?", (target,)).fetchone()
    info = json.loads(row[0]) if row else {}
    pr = worker.api(repo, f"pulls/{int(number)}")
    if not pr["merged"] or pr["merge_commit_sha"] != case["old"]:
        return False
    case["origin"] = target
    parents = worker.api(repo, f"commits/{case['old']}")["parents"]
    if not parents:
        return False
    case["base"] = sha(parents[0]["sha"])
    case["prior"] = "unknown"
    if info.get("head") == pr["head"]["sha"] and case["path"] in info["files"]:
        case["prior"] = "inspect" if case["path"] in info["flagged"] else "not_reported"
        case.update(reviewers=info["reviewers"], model=info.get("model"), prior_head=info["head"])
    return True


def ingest(db, root, target, raw):
    snap = json.loads(raw)
    repo, files = snap["repo"], snap["files"]
    if f"{repo}#{snap['number']}" != target:
        raise ValueError("Wrong target")
    signed = {int(m[1]): receipt(s, target, int(m[1])) for path, s in files.items()
              if (m := re.fullmatch(r"round-(\d+)/receipt.json", path))}
    if not signed:
        return
    archive = Archive(root, repo)
    last = max(signed)
    end = signed[last]
    req = end["request"]
    delivery = json.loads(files.get(f"delivery-{last}.json", "{}"))
    verify = json.loads(files.get(f"verify-{last}.json", "{}"))
    all_rows = {n: list(findings(data)) for n, data in signed.items()}
    head = req["sha"]
    ready = (delivery.get("merged") and delivery.get("land") and delivery["job"] == end["job"]
             and delivery["sha"] == head == verify.get("head") and verify.get("mode") != "fast"
             and req["scope"] != "incremental" and not all_rows[last])
    if ready:
        pr = worker.api(repo, f"pulls/{snap['number']}")
        if (not pr["merged"] or pr["head"]["sha"] != head or
                delivery.get("mergeCommit", pr["merge_commit_sha"]) != pr["merge_commit_sha"]):
            raise ValueError("Unverified merge")
        archive.pin(head)
        ready = verify.get("tree") == archive.tree(head)
    if not ready:
        verify = None
    else:
        audit = end["report"]["audit"]
        info = dict(head=head, files=audit["files"],
                    review_seconds=sum(d.get("seconds", 0) for d in signed.values()),
                    queue_seconds=sum(d.get("queueSeconds", 0) for d in signed.values()),
                    flagged=sorted({r["path"] for rows in all_rows.values() for r in rows}),
                    reviewers=[p["role"] for p in audit.get("passes", [])], model=audit.get("model"))
        db.execute("INSERT OR REPLACE INTO history VALUES(?,?)", (target, json.dumps(info)))
    for n, data in signed.items():
        req = data["request"]
        rnd = json.loads(files.get(f"round-{n}.json", "{}"))
        fix = rnd.get("commit") if rnd.get("head") == req["sha"] else None
        for row in all_rows[n]:
            case = dict(row, old=req["sha"], base=req["mergeBase"], job=data["job"], fix=fix, round=n)
            archive.pin(case["old"], case["base"], *([fix] if fix else []))
            proof = next((p for p in rnd.get("regressions", []) if p["id"] == row["id"]), {})
            status = "uncertain"
            if row["title"] in rnd.get("corrected", []):
                status = qualify(archive, files, n, case, proof, verify)
                if not verify and fix and proof.get("green"):
                    execution = json.loads(files.get(f"round-{n}/exec/{proof['green']}.json", "{}"))
                    pending = dict(head=fix, checks=[execution], scenarios=[])
                    if qualify(archive, files, n, case, proof, pending) == "confirmed":
                        status = "reproduced"
            challenge = signed.get(n + 1)
            if verify and challenge and challenge["request"]["scope"] == "challenge":
                for d in challenge["report"]["review"].get("disputes", []):
                    if (d["id"] == row["id"] and d["verdict"] == "dismissed" and d["reason"].strip()
                            and challenge["request"]["sha"] == case["old"]
                            and any(r.get("id") == row["id"] for r in rnd.get("rejected", []))):
                        status = "dismissed"
                        case["reason"] = d["reason"]
            case["unresolved"] = bool(verify and status == "uncertain" and not proof and not rnd.get("rejected"))
            record(db, target, case, status, proof)
    # Round zero belongs to implement. It has no review receipt of its own.
    for n in (0, *signed):
        data = signed.get(n, end)
        for origin in json.loads(files.get(f"round-{n}/origins.json", "[]")):
            case = dict(id=canonical(origin["path"], origin["cause"], origin["trigger"]), old=sha(origin["old"]),
                        job=data["job"], fix=sha(origin["fix"]), path=origin["path"], line=origin["line"],
                        severity=origin["severity"], title=origin["cause"], roles=None, reviewers=[], round=n)
            status = "uncertain"
            if case["severity"] in BLOCKING and previous(db, repo, origin, case):
                archive.pin(case["old"], case["base"], case["fix"])
                status = qualify(archive, files, n, case, origin, verify)
                if case.get("prior_head"):
                    archive.pin(case["prior_head"])
                    if archive.diff(case["prior_head"], case["old"], case["path"]):
                        case["prior"] = "unknown"
                if status == "confirmed" and case["prior"] == "not_reported":
                    case.update(escaped=True, roles={})
            record(db, target, case, status, origin)


def collect(db, root):
    journal = worker.HOME / "journal.db"
    if not journal.exists():
        return
    source = sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True)
    try:
        # Never hold a journal read transaction while fetching commits.
        for target, rev in source.execute("SELECT target,revision FROM journals WHERE snapshot IS NOT NULL").fetchall():
            row = db.execute("SELECT * FROM checkpoints WHERE target=?", (target,)).fetchone()
            if row and row["rev"] == rev and (not row["error"] or row["retry"] > time.time()):
                continue
            rev, raw = source.execute("SELECT revision,snapshot FROM journals WHERE target=?", (target,)).fetchone()
            error = None
            try:
                with db:
                    ingest(db, root, target, raw)
            except Exception as exc:
                error = type(exc).__name__
                print("Deferred", target, error, flush=True)
            with db:
                db.execute("INSERT OR REPLACE INTO checkpoints VALUES(?,?,?,?)", (target, rev, error, time.time()+300))
    finally:
        source.close()
