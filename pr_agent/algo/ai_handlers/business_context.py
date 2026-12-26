"""Small, revision-local excerpts for Fineract contracts and command lifecycles."""

import re
from pathlib import PurePosixPath


def counterparts(paths, files=()):
    """Match production counterparts by convention. Never select tests or follow imports from a patch."""
    wanted = []
    for path in paths:
        stem = PurePosixPath(path).stem
        if "/src/main/java/" in path and path.endswith(".java"):
            if stem.endswith("DataValidator"):
                wanted += ["JsonParserHelper.java", "JsonCommand.java", stem.removesuffix("DataValidator") + ".java",
                           "FromJsonHelper.java"]
            elif stem.endswith("Records"):
                entity = stem.removesuffix("Records")
                package = path.split("/domain/")[0].split("/")[-1]
                wanted += [package.capitalize() + entity + suffix + ".java"
                           for suffix in ("WriteService", "ReadService")]
            elif stem.endswith("Calculator") and "loan" in path.lower():
                wanted += ["RepaymentPeriod.java", "InterestPeriod.java"]
        if "/src/app/" in path and re.fullmatch(r"use[A-Z]\w*(Save|Submit|Editor|Creation)", stem):
            wanted += ["command.ts"]
            subject = re.sub(r"(Save|Submit|Editor|Creation)$", "", stem[3:])
            wanted += [p.rsplit("/", 1)[-1] for p in sorted(files)
                       if p.startswith(path.rpartition("/")[0] + "/") and p.endswith(subject + "Page.tsx")][:1]
        if len(wanted) >= 4:
            break
    return list(dict.fromkeys(wanted))


def related(paths, files):
    wanted = counterparts(paths, files)
    if not wanted:
        return []
    choices = {}
    for path in files:
        name = path.rsplit("/", 1)[-1]
        if name not in wanted or path in paths or any(part.startswith(".") for part in path.split("/")):
            continue
        if "/src/main/java/" in path or "/src/app/" in path:
            choices.setdefault(name, []).append(path)
    # Ambiguous class names are not reliable contract evidence.
    return [choices[name][0] for name in wanted if len(choices.get(name, [])) == 1][:4]


def excerpt(path, body, patch):
    """Prefer the implementation of the operation to file headers and imports."""
    lines = body.splitlines()
    name = path.rsplit("/", 1)[-1]
    terms = {
        "command.ts": ("function useCommand(",),
        "JsonParserHelper.java": ("String extractStringNamed(",),
        "FromJsonHelper.java": ("String extractStringNamed(",),
        "JsonCommand.java": ("boolean isChangeInStringParameterNamed(",),
        "RepaymentPeriod.java": ("Money getCalculatedDueInterest(",),
        "InterestPeriod.java": ("Money getCalculatedDueInterest(", "Money calculate"),
    }.get(name)
    if name.endswith("Page.tsx"):
        terms = tuple(re.findall(r"export function (use\w+)\(", patch)[:4])
    elif name.endswith(("WriteService.java", "ReadService.java")):
        terms = tuple(re.findall(r"\b(\w+Revision)\b", patch)[:4])
        # Prefer an actual transaction over field declarations.
        if terms:
            terms = tuple(" " + t + " =" for t in terms) + ("effectiveDate =",) + terms
    elif terms is None:
        terms = tuple(re.findall(r"\.parameter\((\w+ParamName)\)", patch)[:6])
    start = 0
    for term in terms:
        match = next((i for i, line in enumerate(lines) if term in line and not line.startswith("import ")), None)
        if match is not None:
            start = max(0, match - 5)
            break
    return start, "\n".join(lines[start:start + 42])[:2600]
