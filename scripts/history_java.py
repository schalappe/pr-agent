"""Run selected plain JUnit tests with an offline, read-only dependency snapshot in a private namespace."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from scripts.history_export import SHA
from scripts.history_replay import UNSUPPORTED, files, sandbox, source

LAUNCH = """
import org.junit.platform.launcher.core.*;
import org.junit.platform.launcher.listeners.*;
import org.junit.platform.engine.discovery.*;
import org.junit.platform.launcher.*;
import org.junit.platform.launcher.core.LauncherDiscoveryRequestBuilder;
import org.junit.platform.engine.TestExecutionResult;
import org.junit.platform.engine.support.descriptor.MethodSource;
class Probe {
 public static void main(String[] args) {
    var request = LauncherDiscoveryRequestBuilder.request().selectors(DiscoverySelectors.selectClass(args[0]))
      .filters(EngineFilter.includeEngines("junit-jupiter")).build();
    var launcher = LauncherFactory.create();
    launcher.registerTestExecutionListeners(new TestExecutionListener() {
      public void executionFinished(TestIdentifier id, TestExecutionResult r) {
       if (id.isTest() && id.getSource().orElse(null) instanceof MethodSource src) {
        String outcome = r.getStatus().toString();
        if (r.getThrowable().orElse(null) instanceof AssertionError) outcome = "ASSERTION";
        System.out.println("PROBE " + src.getMethodName() + " " + outcome);
       }
       if (r.getStatus() == TestExecutionResult.Status.FAILED)
        System.out.println("ERROR " + r.getThrowable().orElseThrow().getClass().getName());
      }
    });
    launcher.execute(request);
 }
}
"""
COMPILE = """
set -eu
export PATH=/usr/lib/jvm/temurin-25-jdk-amd64/bin:$PATH
mkdir /tmp/classes
export CLASSPATH=/tmp/classes:$(cat classpath)
javac -J-Xmx2560m -J-XX:ActiveProcessorCount=2 -J-XX:ReservedCodeCacheSize=64m -parameters \\
    -processorpath "$(cat processor)" -d /tmp/classes *.java @extra
exec java -Xmx768m -XX:ActiveProcessorCount=2 -XX:ReservedCodeCacheSize=64m -Xshare:off Probe "$1"
"""


def dependencies(backend, cache):
    mounts = [(cache, "/deps")]
    cp = []
    for path in sorted(backend.glob("*/build/classes/java/main")):
        cp.append("/classes/" + path.parents[3].name)
        mounts.append((path, cp[-1]))
    jars = {}
    for jar in sorted(cache.glob("*/*/*/*/*.jar")):
        if jar.name.endswith(("-sources.jar", "-javadoc.jar")):
            continue
        key = jar.relative_to(cache).parts[:2]
        if key[0].startswith("org.junit") and "6.1.3" not in jar.parts:
            continue
        jars[key] = "/deps/" + str(jar.relative_to(cache))
    ordered = sorted(jars, key=lambda key: not key[0].startswith("org.junit"))
    return mounts, ":".join([*cp, *(jars[k] for k in ordered)]), jars["org.projectlombok", "lombok"]


def run_test(repo, row, paths, test, deps, debug):
    old, fix = row["old"], row["fix"]
    if not all(re.fullmatch(r"[a-zA-Z_$][\w$]*\.java", Path(p).name) for p in (test, *paths)):
        return
    blob = source(repo, fix, test)
    try:
        prior = source(repo, old, test)
    except subprocess.CalledProcessError:
        prior = b""
    names = {m for m in re.findall(r"\bvoid\s+(\w+)\(", blob.decode()) if m.encode() not in prior}
    names -= {"setUp", "tearDown"}
    if not names or b"@SpringBootTest" in blob or b"Testcontainers" in blob:
        return
    mounts, cp, processor = deps
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "Probe.java").write_text(LAUNCH)
        (root / "classpath").write_text(cp)
        (root / "processor").write_text(processor)
        (root / Path(test).name).write_bytes(blob)
        extra = []
        if debug:
            for module in row.get("modules", []):
                for item, data in files(repo, old, f"backend/{module}/src/main/java"):
                    if item.suffix == ".java" and str(item) not in paths and re.fullmatch(r"[\w./-]+", str(item)):
                        dest = root / item
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_bytes(data)
                        extra.append(str(item))
        (root / "extra").write_text("\n".join(extra))
        cls = test.split("/src/test/java/")[1][:-5].replace("/", ".")

        def one(sha):
            for path in paths:
                (root / Path(path).name).write_bytes(source(repo, sha, path))
            code, log = sandbox(root, mounts, ["/bin/sh", "-c", COMPILE, "unit", cls], timeout=100)
            if debug:
                print(sha[:8], code, log[:2800], log[-240:], flush=True)
            out = {m: [] for m in names}
            if code:
                return {}
            for name, result in re.findall(r"^PROBE (\w+) (\w+)$", log, re.MULTILINE):
                if name in out:
                    out[name].append(result)
            return out
        red = one(old)
        failed = sorted(m for m in red if "ASSERTION" in red[m] and set(red[m]) <= {"ASSERTION", "SUCCESSFUL"})
        if not failed:
            return
        green = one(fix)
        good = [m for m in failed if green.get(m) == ["SUCCESSFUL"] * len(red[m])]
        if not good:
            return
        repeated = one(old)
        passing = one(fix)
        good = [m for m in good if repeated.get(m) == red[m] and passing.get(m) == green[m]]
        if good:
            return dict(old=old, fix=fix, path=paths[0], files=paths, test=test, names=good,
                        blob=hashlib.sha256(blob).hexdigest(), runner="junit", red=2, green=2)


def jobs(repo, rows):
    for row in rows:
        paths = {f["path"] for f in row["findings"] if f["disposition"] == "corrected" and f["touched"]
                 and "/src/main/java/" in f["path"] and not UNSUPPORTED.search(f["path"])}
        if not paths:
            continue
        for test in row["tests"]:
            if ("/src/test/java/" not in test or not test.endswith("Test.java") or "Postgres" in test
                    or UNSUPPORTED.search(test)):
                continue
            for path in sorted(paths):
                if (test.split("/src/")[0] == path.split("/src/")[0]
                        and (len(paths) == 1 or Path(path).stem in Path(test).stem)):
                    yield row, [path], test


def reference(rows, branch):
    """Select a private multi-file case without embedding repository identifiers."""
    matching = [row for row in rows if row["branch"] == branch]
    if len(matching) != 1:
        raise ValueError("Expected one reference round")
    row = matching[0]
    if not all(SHA.fullmatch(row[k]) for k in ("old", "fix", "base")):
        raise ValueError("Expected full reference revisions")
    if any(not re.fullmatch(r"[a-zA-Z0-9_-]+", m) for m in row.get("modules", [])):
        raise ValueError("Invalid reference module")
    paths = row["files"]
    test, = row["tests"]
    if (not paths or paths[0] not in {f["path"] for f in row["findings"]}
            or "/src/test/java/" not in test or any("/src/main/java/" not in p for p in paths)
            or any(UNSUPPORTED.search(p) or ".." in Path(p).parts or p.startswith(("/", "-"))
                   or not re.fullmatch(r"[\w./$-]+\.java", p) for p in [test, *paths])):
        raise ValueError("Invalid reference files")
    return row, paths, test


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--backend", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--reference", metavar="BRANCH")
    parser.add_argument("--jobs", type=int, default=2)
    args = parser.parse_args()
    os.umask(0o077)
    deps = dependencies(args.backend, args.cache)
    rows = json.loads(args.manifest.read_text())["rounds"]
    queue = [reference(rows, args.reference)] if args.reference else list(jobs(args.repo, rows))

    def probe(job):
        try:
            return run_test(args.repo, *job, deps, bool(args.reference))
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            return None

    print(len(queue), "unit selections")
    with args.out.open("x") as out, ThreadPoolExecutor(max_workers=args.jobs) as pool:
        for result in pool.map(probe, queue):
            if result:
                print(json.dumps(result), file=out, flush=True)
                print(result["old"][:8], len(result["names"]), flush=True)
