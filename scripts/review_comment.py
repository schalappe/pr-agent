"""GitHub presentation of a completed, signed worker review."""

from collections import Counter, defaultdict
from html import escape
from pathlib import PurePosixPath
from urllib.parse import quote

from pr_agent.algo.comment_identity import as_review_text


def _text(value):
    """Keep inline code while treating model prose and filenames as literal text."""
    parts = escape(" ".join(value.split()), quote=False).split("`")
    if len(parts) % 2 == 0:
        parts[-2:] = ["`".join(parts[-2:])]
    for i, part in enumerate(parts):
        if i % 2:
            parts[i] = f"<code>{part}</code>"
        else:
            for char in "\\`*_[]~":
                part = part.replace(char, f"&#{ord(char)};")
            parts[i] = part
    return "".join(parts)


def _details(title, body):
    return f"<details><summary>{title}</summary>\n\n{body}\n\n</details>"


def _link(root, path, line, label):
    url = f"{root}/{quote(path, safe='/')}#L{line}"
    return f'<a href="{url}">{_text(label)}</a>'


def _finding(item, title, compact):
    content = " ".join(item["issue_content"].split())
    evidence = [
        f"**Trigger**  \n{_text(item['trigger'])}",
        f"**What changed**  \n{_text(item['introduced_by'])}",
    ]
    if source := item.get("existing_code"):
        evidence.append(f"<pre><code>{escape(source)}</code></pre>")
    evidence.append(f"**Suggested fix**  \n{_text(item['fix'])}")
    if replacement := item.get("improved_code"):
        evidence.append(f"<pre><code>{escape(replacement)}</code></pre>")
    if compact:
        return _details(title, "\n\n".join([_text(content), *evidence]))

    # Never replace the diagnosis with a generated paraphrase.
    summary = content
    if len(content) > 200:
        first, _, rest = content.partition(". ")
        last = rest.rsplit(". ", 1)[-1]
        if rest and len(first) < 200:
            summary = first + "."
        elif last and len(last) <= 240:
            summary = last
        else:
            summary = content[:200].rsplit(" ", 1)[0] + "…"
        evidence.insert(0, _text(content))
    return "\n\n".join([f"#### {title}", _text(summary), _details("Evidence and suggested fix", "\n\n".join(evidence))])


def _findings(items, root, roles):
    if not items:
        return ["**PR-Agent** · No major or critical findings."]

    groups = defaultdict(list)
    for index, item in enumerate(items):
        groups[item["relevant_file"]].append((index, item))
    names = Counter(PurePosixPath(path).name for path in groups)
    levels = Counter(item["severity"] for item in items)
    counts = " · ".join(f"{levels[level]} {level}" for level in ("critical", "major") if levels[level])
    noun = "finding" if len(items) == 1 else "findings"
    files = "file" if len(groups) == 1 else "files"
    blocks = [f"### {counts} {noun} in {len(groups)} {files}"]
    for path, group in groups.items():
        name = PurePosixPath(path).name
        label = path if names[name] > 1 else name
        lines = {item["start_line"] for _, item in group}
        titles = Counter(item["issue_header"].casefold() for _, item in group)
        compact = len(groups) > 1 and len(group) == 1
        if not compact:
            first = group[0][1]["start_line"]
            location = f"{label}:{first}" if len(lines) == 1 else label
            blocks.append(f"<strong>{_link(root, path, first, location)}</strong>")
        for index, item in group:
            title = _text(item["issue_header"])
            if titles[item["issue_header"].casefold()] > 1 and index < len(roles):
                title += " · " + ", ".join(roles[index]).capitalize()
            if len(levels) > 1:
                title = f"{item['severity'].capitalize()} · {title}"
            if compact or len(lines) > 1:
                line = item["start_line"]
                location = f"{label}:{line}" if compact else f"L{line}"
                title = f"{_link(root, path, line, location)} · {title}"
            blocks.append(_finding(item, title, compact))
    return blocks


def _context(review, coverage):
    tickets = []
    labels = []
    checks = review.get("ticket_compliance_check") or []
    if isinstance(checks, dict):
        checks = [checks]
    for ticket in checks if isinstance(checks, list) else []:
        if not isinstance(ticket, dict):
            continue
        number = str(ticket.get("ticket_url") or "").rstrip("/").split("/")[-1]
        label = f"#{number}" if number.isdecimal() else "Ticket"
        sections = [f"**{label}**"]
        for key, title in (
            ("not_compliant_requirements", "Unmet requirements"),
            ("requires_further_human_verification", "Needs verification"),
            ("fully_compliant_requirements", "Met requirements"),
        ):
            if text := as_review_text(ticket.get(key) or ""):
                bullets = [f"- {_text(line.removeprefix('- '))}" for line in text.splitlines() if line.strip()]
                sections.append(f"**{title}**\n\n" + "\n".join(bullets))
        if len(sections) > 1:
            if ticket.get("not_compliant_requirements"):
                label += " partially met" if ticket.get("fully_compliant_requirements") else " unmet"
            elif ticket.get("requires_further_human_verification"):
                label += " needs verification"
            else:
                label += " met"
            labels.append(label)
            tickets.append("\n\n".join(sections))
    if tickets:
        title = ", ".join(labels) if len(labels) <= 3 else f"{len(labels)} tickets"
        yield _details(f"<strong>Ticket compliance</strong> · {title}", "\n\n".join(tickets))

    scope = []
    if coverage["total_chunks"] > 1:
        scope.append(f"{coverage['total_chunks']} chunks")
    tests = review.get("relevant_tests")
    if tests in ("Yes", "No"):
        scope.append("Tests included" if tests == "Yes" else "No relevant tests")
    summary = " · ".join(["Review scope", *scope])
    if effort := review.get("estimated_effort_to_review_[1-5]"):
        scope.append(f"Review effort {_text(str(effort))}/5")
    if security := review.get("security_concerns"):
        scope.append(f"**Security**  \n{_text(as_review_text(security))}")
    if scope:
        yield _details(summary, "\n\n".join(scope))


def review_comment(req, report, marker):
    repo = f"https://github.com/{req['repo']}"
    sha = req["sha"]
    audit = report["audit"]
    review = report["review"]
    items = review["key_issues_to_review"]
    blocks = _findings(items, f"{repo}/blob/{sha}", audit.get("issue_roles", []))
    blocks.extend(_context(review, report["coverage"]))

    passes = audit.get("passes", [])
    mode = audit.get("mode", req["mode"])
    roles = ", ".join(row["role"] for row in passes)
    meta = [
        f'<a href="{repo}/commit/{sha}"><code>{sha[:12]}</code></a>',
        f"{req['scope'].capitalize()} review", mode.capitalize(), roles.capitalize(),
    ]
    if req.get("policy") == 4:
        meta.extend(["V3", audit["model"], audit["effort"]])
    if items:
        meta.insert(0, "PR-Agent")
    footer = "<sub>" + " · ".join(filter(None, meta)) + "</sub>"
    message = "\n\n".join([*blocks, footer, marker])
    if len(message.encode()) > 64000:
        return f"{blocks[0]}\n\nFull report in the signed receipt.\n\n{footer}\n\n{marker}"
    return message
