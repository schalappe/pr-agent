"""Broker bounded source reads for Codex without exposing a shell or Git credentials."""

import base64
import json
import re
import subprocess
from pathlib import PurePosixPath


def github(path):
    raw = subprocess.check_output(["gh", "api", path], timeout=60, text=True)
    return json.loads(raw)


class Sources:
    def __init__(self, repo, revision):
        self.prefix = f"repos/{repo}/git"
        tree = github(f"{self.prefix}/trees/{revision}?recursive=1")
        if tree["truncated"]:
            raise ValueError("Incomplete source tree")
        self.files = {
            entry["path"]: entry
            for entry in tree["tree"]
            if entry["mode"] in ("100644", "100755") and entry["type"] == "blob"
        }

    def read(self, path):
        entry = self.files[path]
        if entry["size"] > 1_000_000:
            raise ValueError("Source too large")
        blob = github(f"{self.prefix}/blobs/{entry['sha']}")
        return base64.b64decode(blob["content"]).decode()

    def candidates(self, name):
        if not isinstance(name, str) or not name or len(name) > 400:
            return []
        allowed = {
            ".java",
            ".kt",
            ".ts",
            ".tsx",
            ".js",
            ".jsx",
            ".py",
            ".sql",
            ".go",
            ".rs",
            ".md",
            ".cs",
            ".rb",
            ".php",
            ".c",
            ".cpp",
            ".h",
            ".swift",
            ".vue",
            ".scala",
            ".sh",
            ".gradle",
            ".xml",
            ".yaml",
            ".yml",
            ".toml",
            ".css",
            ".scss",
            ".html",
            ".svg",
        }
        return [
            path
            for path, entry in self.files.items()
            if (path == name or path.endswith("/" + name) or PurePosixPath(path).stem == name)
            and PurePosixPath(path).suffix in allowed
            and not any(p.startswith(".") for p in path.split("/"))
            and entry["size"] <= 1_000_000
        ][:2]

    def excerpts(self, requests, opened):
        if not isinstance(requests, list):
            raise ValueError("Invalid source request")
        parts = []
        for request in requests[:6]:
            if not isinstance(request, dict):
                continue
            for path in self.candidates(request.get("file")):
                if len(parts) == 6:
                    break
                lines = self.read(path).splitlines()
                term = str(request.get("near", ""))[:100]
                center = next((i for i, line in enumerate(lines) if term and term in line), 0)
                start = max(0, center - 30)
                parts.append(f"{path} (line {start + 1}):\n" + "\n".join(lines[start : start + 100])[:7000])
                opened.add(path)
        return "\n\n".join(parts)


def prompt_paths(prompt):
    return {match[1] for match in re.finditer(r"^## File: '([^\n]*)'\s*$", prompt, re.MULTILINE)}
