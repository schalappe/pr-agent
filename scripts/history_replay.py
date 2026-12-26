"""Isolated retrospective unit-test replay. Never load a branch's task runner configuration."""

import argparse
import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
from pathlib import Path

from scripts.history_export import SHA

UNIT = re.compile(r"^frontend/src/.+\.test\.tsx?$")
UNSUPPORTED = re.compile(r"auth|credential|security|password|token|secret|permission|accesscontrol", re.IGNORECASE)


def git(repo, *args):
    return subprocess.check_output(["git", "-C", repo, *args], timeout=60, stderr=subprocess.DEVNULL,
                                   env=dict(os.environ, GIT_NO_LAZY_FETCH="1", GIT_LITERAL_PATHSPECS="1"))


def files(repo, sha, prefix):
    if not SHA.fullmatch(sha):
        raise ValueError("Invalid commit")
    raw = git(repo, "archive", sha, prefix)
    with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
        for member in archive:
            path = Path(member.name)
            if (not member.isfile() or path.is_absolute() or ".." in path.parts
                    or any(p.startswith(".") for p in path.parts) or member.size > 4_000_000):
                continue
            if path.suffix in (".tsx", ".ts", ".js", ".css", ".json", ".svg", ".java", ".properties"):
                yield path, archive.extractfile(member).read()


def sandbox(root, mounts, command, timeout=30):
    args = ["timeout", "-k", "2", str(timeout), "prlimit", "--as=17179869184", f"--cpu={timeout*3}", "--nofile=1024",
            "--nproc=512", "--fsize=33554432", "--", "bwrap", "--unshare-all", "--die-with-parent",
            "--new-session", "--cap-drop", "ALL", "--clearenv", "--setenv", "PATH", "/usr/bin:/bin",
            "--setenv", "HOME", "/tmp", "--setenv", "LANG", "C.UTF-8", "--setenv", "NO_COLOR", "1",
            "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
            "--symlink", "usr/bin", "/bin", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
            "--ro-bind", root, "/work"]
    for source, target in mounts:
        args.extend(["--ro-bind", str(source), target])
    with tempfile.TemporaryFile() as output:
        p = subprocess.run([*args, "--chdir", "/work", "--", *command], stdin=subprocess.DEVNULL,
                           stdout=output, stderr=subprocess.STDOUT, timeout=timeout+8)
        output.seek(0)
        return p.returncode, output.read(512_000).decode(errors="replace")


def source(repo, sha, path):
    if not SHA.fullmatch(sha) or ".." in Path(path).parts or Path(path).is_absolute():
        raise ValueError("Invalid path")
    return git(repo, "cat-file", "blob", f"{sha}:{path}")


def failures(code, log, names):
    if code != 1 or re.search(r"Cannot find module|SyntaxError|ReferenceError|TypeError|timed? out|connection refused",
                              log, re.IGNORECASE):
        return []
    matches = []
    for m in re.finditer(r"^\(fail\) (.+)$", log, re.MULTILINE):
        before = log[max(0, m.start()-2200):m.start()].rsplit("(fail)", 1)[-1]
        if "expect(" in before and ("Expected" in before or "Received" in before):
            matches.extend(name for name in names if name in m[1])
    return sorted(set(matches))


def check(repo, row, deps, bun, verbose=False):
    old, fix = row["old"], row["fix"]
    tests = [t for t in row["tests"] if UNIT.fullmatch(t) and not UNSUPPORTED.search(t)]
    paths = sorted({f["path"] for f in row["findings"] if f["touched"] and f["disposition"] == "corrected"
                   and f["path"].startswith("frontend/src/") and not UNSUPPORTED.search(f["path"])})
    if not tests or not paths:
        return
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "node_modules").mkdir()
        for path, data in files(repo, old, "frontend/src"):
            dest = root / path.relative_to("frontend")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        for test in tests:
            try:
                content = source(repo, fix, test)
            except subprocess.CalledProcessError:
                continue
            path = root / Path(test).relative_to("frontend")
            path.parent.mkdir(parents=True, exist_ok=True)
            before = path.read_bytes() if path.exists() else b""
            names = [name for name in re.findall(r"""(?:test|it)\(\s*["']([^"'\n]{8,300})["']""", content.decode())
                     if name.encode() not in before]
            if not names:
                continue
            path.write_bytes(content)
            def run(path=path):
                cmd = ["/bun", "test", "--no-install"]
                for preload in ("src/test/tenant-zone.ts", "src/test/toast-reset.ts"):
                    if (root / preload).is_file():
                        cmd.extend(["--preload", "./" + preload])
                cmd.append("./" + str(path.relative_to(root)))
                return sandbox(root, [(deps, "/work/node_modules"), (bun, "/bun")], cmd)
            code, log = run()
            found = failures(code, log, names)
            if verbose:
                print(test, code, len(found), log[:400], log[-240:], flush=True)
            if found:
                again = failures(*run(), names)
                found = sorted(set(found).intersection(again))
            if found:
                for production in paths:
                    target = root / Path(production).relative_to("frontend")
                    if not target.is_file():
                        continue
                    try:
                        changed = source(repo, fix, production)
                    except subprocess.CalledProcessError:
                        continue
                    original = target.read_bytes()
                    target.write_bytes(changed)
                    try:
                        for _ in range(2):
                            code, log = run()
                            if code or any("(pass) " + name not in log and " > " + name not in log for name in found):
                                break
                        else:
                            yield dict(old=old, fix=fix, path=production, test=test, names=found,
                                       blob=hashlib.sha256(content).hexdigest(), runner="bun", red=2, green=2)
                    finally:
                        target.write_bytes(original)
            if before:
                path.write_bytes(before)
            else:
                path.unlink()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--deps", type=Path, required=True)
    parser.add_argument("--bun", type=Path, required=True)
    parser.add_argument("--sample")
    args = parser.parse_args()
    os.umask(0o077)
    with args.out.open("x") as out:
        for row in json.loads(args.manifest.read_text())["rounds"]:
            if args.sample and not row["old"].startswith(args.sample):
                continue
            for result in check(args.repo, row, args.deps, args.bun, bool(args.sample)):
                print(json.dumps(result), file=out, flush=True)
                print(result["old"][:8], result["path"], len(result["names"]), flush=True)
