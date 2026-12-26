#!/usr/bin/env python3
"""Phases 2-5 of /thorough-review: status, matrix checks, and the report and comment drafts.

Usage:
  render.py <run_dir> --status    where the review stands and what is left to do (JSON)
  render.py <run_dir> --draft     the matrix so far (pending reviewers and verdicts allowed)
  render.py <run_dir>             full report.md + comments.json; prints the report
  render.py <run_dir> --final     the same, then ends the review (lifts the local-only guard)
  render.py <run_dir> --anchor <file>:<line>[-<end_line>]   where a comment on that line can pin

It refuses to render (exit 1, reasons listed) while review.json is incomplete: a worker finding
that no matrix row accounts for, an unknown status, a reproduction verdict without evidence.
Nothing is ever posted: comments.json is a payload the user may post themselves.
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    ACTIVE_MARKER, RUNS_DIRNAME, SKILL_DIR, git_out, read_json, write_json,
)  # fmt: skip

SEVERITIES = ["critical", "high", "medium", "low"]
# What the change has to do with a bug, and how much its fix takes. The Reven app and "Which findings
# to recommend" in SKILL.md go by these.
CAUSES = {
    "introduced": "this change brought it in",
    "exposed": "older code, but this change makes it happen",
    "older": "it happens in the same way without this change",
}
FIX_SIZES = ["small", "large"]
VERDICTS = {
    "yes": "✅ yes",
    "no": "❌ no",
    "refuted": "🚫 refuted",
    "not-attempted": "⏭ not attempted",
    "pending": "⏳ pending",
}
TOTAL_LABELS = {
    "yes": "reproduced",
    "no": "not reproduced",
    "refuted": "refuted",
    "not-attempted": "not attempted",
    "pending": "reproduction pending",
}
# What the PR author reads. Reviewer names and the review's F-numbers never reach the PR: they
# mean nothing to the author, and F-numbers would point at findings that were not posted.
PUBLIC_VERDICT = {
    "yes": "Reproduced locally ✅",
    "no": "Not reproduced locally (unconfirmed)",
    "not-attempted": "Not tested locally (unconfirmed)",
}
PUBLIC_CELL = {"yes": "✅ yes", "no": "❌ no", "not-attempted": "⏭ not tested"}
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
LANGUAGES = {
    "ts": "ts", "tsx": "tsx", "js": "js", "jsx": "jsx", "mjs": "js", "cjs": "js", "py": "python",
    "go": "go", "rs": "rust", "rb": "ruby", "java": "java", "kt": "kotlin", "swift": "swift",
    "sql": "sql", "sh": "bash", "yml": "yaml", "yaml": "yaml", "json": "json", "css": "css",
    "html": "html", "vue": "vue", "svelte": "svelte", "php": "php", "cs": "csharp", "tf": "hcl",
}  # fmt: skip


# --- diff and anchors --------------------------------------------------------------------------


def _diff_path(raw):
    path = raw.split("\t")[0].strip()
    if path.startswith('"') and path.endswith('"'):
        path = path[1:-1]
    if path == "/dev/null":
        return None
    return path[2:] if path[:2] in ("a/", "b/") else path


def parse_diff(text):
    """{path: [hunk]}, a hunk being {'right': [new line numbers], 'added': {those added},
    'left': [old line numbers]}.

    Line counts from each hunk header decide where a hunk ends, so a removed line that itself
    starts with "-- " (a SQL comment) is not mistaken for a file header.
    """
    files, hunks, hunk = {}, None, None
    old_path = None
    old_left = new_left = old_line = new_line = 0
    for raw in text.splitlines():
        if hunk is not None and (old_left > 0 or new_left > 0):
            if raw.startswith("\\"):
                continue
            if raw.startswith("+"):
                hunk["right"].append(new_line)
                hunk["added"].add(new_line)
                new_line += 1
                new_left -= 1
            elif raw.startswith("-"):
                hunk["left"].append(old_line)
                old_line += 1
                old_left -= 1
            else:
                hunk["right"].append(new_line)
                hunk["left"].append(old_line)
                new_line += 1
                old_line += 1
                new_left -= 1
                old_left -= 1
            continue
        if raw.startswith("diff --git "):
            hunks = hunk = None
        elif raw.startswith("--- "):
            old_path = _diff_path(raw[4:])
        elif raw.startswith("+++ "):
            path = _diff_path(raw[4:]) or old_path
            hunks = files.setdefault(path, []) if path else None
            hunk = None
        elif raw.startswith("@@") and hunks is not None:
            match = HUNK.match(raw)
            if not match:
                continue
            old_line = int(match.group(1))
            old_left = int(match.group(2) or 1)
            new_line = int(match.group(3))
            new_left = int(match.group(4) or 1)
            hunk = {"right": [], "added": set(), "left": []}
            hunks.append(hunk)
    return files


def resolve_anchor(files, path, line, end_line=None):
    """Where a review comment for path:line can pin.

    inline   the line is inside the diff; `exact` when the whole line..end_line range is in one
             hunk (only then may a ```suggestion block replace it)
    nearest  the file is in the diff but the line is not; pinned to the closest diff line
    general  the file is not in the diff (or has no head side): goes in the review body
    """
    hunks = files.get(path) if path else None
    if not hunks or not line or not any(h["right"] for h in hunks):
        return {"kind": "general"}
    end = end_line if end_line and end_line >= line else line
    for hunk in hunks:
        if line in hunk["right"]:
            if all(n in hunk["right"] for n in range(line, end + 1)):
                anchor = {"kind": "inline", "line": end, "exact": True}
                if end > line:
                    anchor["start_line"] = line
                return anchor
            return {"kind": "inline", "line": line, "exact": False}
    candidates = [(abs(n - line), n not in h["added"], n) for h in hunks for n in h["right"]]
    distance, _, nearest = min(candidates)
    return {"kind": "nearest", "line": nearest, "distance": distance, "exact": False}


# --- validation --------------------------------------------------------------------------------


def worker_findings(run_dir, workers, reviewers):
    """Per reviewer: its declared state in review.json and what its findings file holds.

    `state` is "ok" (its findings are merged), "pending" (still running, or arrived and not yet
    merged) or "failed: <reason>". `ids` are the finding ids every row set must account for:
    none while the reviewer is pending. `report` says what is on disk. `severity` maps each
    finding id to the severity the reviewer gave it.
    """
    state = {}
    for worker in workers:
        key = worker["key"]
        declared = str(reviewers.get(key, "ok"))
        path = run_dir / f"findings-{key}.json"
        on_disk, severity, problem, report = set(), {}, None, "not yet"
        if path.exists():
            try:
                entries = read_json(path).get("findings", [])
                on_disk = {str(f["id"]) for f in entries}
                severity = {str(f["id"]): str(f.get("severity") or "").strip().lower()
                            for f in entries}  # fmt: skip
                report = "arrived"
            except (ValueError, KeyError, TypeError, AttributeError) as error:
                problem, report = f"findings-{key}.json is unreadable ({error})", "unreadable"
        elif declared == "ok":
            problem = f"findings-{key}.json is missing"
        if declared == "pending":
            problem = None
        ids = set() if declared == "pending" else on_disk
        state[key] = {"ids": ids, "on_disk": on_disk, "severity": severity, "state": declared,
                      "problem": problem, "report": report}  # fmt: skip
    return state


def ratings(finding, workers, found):
    """[(worker, its ids, the highest severity it gave them)] for the reviewers that reported it."""
    out = []
    for worker in workers:
        ids = (finding.get("found_by") or {}).get(worker["key"]) or []
        given = [found[worker["key"]]["severity"].get(i) for i in ids]
        given = [s for s in given if s in SEVERITIES]
        if ids:
            out.append((worker, ids, min(given, key=SEVERITIES.index) if given else None))
    return out


def rated_severity(finding, workers, found):
    """The highest severity any reviewer gave the row (None when no reviewer rated it): what the
    row's own severity is compared with to tell whether it was raised or lowered."""
    given = [s for _, _, s in ratings(finding, workers, found) if s]
    return min(given, key=SEVERITIES.index) if given else None


def severity_shift(finding, workers, found):
    """"↑" when the row is more severe than its reviewers rated it, "↓" when less, else ""."""
    rated, own = rated_severity(finding, workers, found), finding.get("severity")
    if not rated or own not in SEVERITIES or own == rated:
        return ""
    return "↑" if SEVERITIES.index(own) < SEVERITIES.index(rated) else "↓"


def validate(review, workers, found, draft):
    errors = []
    for worker in workers:
        declared = found[worker["key"]]["state"]
        if declared not in ("ok", "pending") and not declared.startswith("failed"):
            errors.append(f"reviewers.{worker['key']} must be \"ok\", \"pending\" or "
                          f"\"failed: <reason>\", not {declared!r}")  # fmt: skip
        elif declared == "pending" and not draft:
            errors.append(f"reviewers.{worker['key']} is still pending: merge its findings "
                          "(or record it as failed) before the final report")  # fmt: skip
    findings = review.get("findings")
    if not isinstance(findings, list):
        return ["review.json needs a `findings` list (empty when nothing was found)."]
    seen_ids, mapped = set(), {w["key"]: {} for w in workers}
    for index, finding in enumerate(findings):
        fid = str(finding.get("id") or f"#{index + 1}")
        if not re.fullmatch(r"F\d+", fid):
            errors.append(f"{fid}: id must look like F1, F2, …")
        if fid in seen_ids:
            errors.append(f"{fid}: duplicate id")
        seen_ids.add(fid)
        for field in ("title", "problem", "fix"):
            if not str(finding.get(field) or "").strip():
                errors.append(f"{fid}: `{field}` is empty")
        if finding.get("severity") not in SEVERITIES:
            errors.append(f"{fid}: severity must be one of {', '.join(SEVERITIES)}")
        if finding.get("file") and not isinstance(finding.get("line"), int):
            errors.append(f"{fid}: `line` must be a number when `file` is set")
        verdict = finding.get("reproduced", "pending")
        if verdict not in VERDICTS:
            errors.append(f"{fid}: reproduced must be one of {', '.join(VERDICTS)}")
        elif verdict == "pending" and not draft:
            errors.append(f"{fid}: reproduction is still pending (use --draft for the matrix only)")
        elif verdict != "pending" and not str(finding.get("evidence") or "").strip():
            errors.append(f"{fid}: `evidence` is empty: say what was run and seen, or why not")
        found_by = finding.get("found_by") or {}
        for key in found_by:
            if key not in mapped:
                errors.append(f"{fid}: unknown reviewer {key!r} in found_by")
        for worker in workers:
            for source in found_by.get(worker["key"]) or []:
                if source not in found[worker["key"]]["ids"]:
                    errors.append(f"{fid}: {source} is not in findings-{worker['key']}.json")
                elif source in mapped[worker["key"]]:
                    errors.append(f"{source} is listed in both {mapped[worker['key']][source]} and {fid}")
                mapped[worker["key"]][source] = fid
    for worker in workers:
        key = worker["key"]
        if found[key]["problem"]:
            errors.append(f"{found[key]['problem']}: set reviewers.{key} to \"failed: <reason>\" "
                          "in review.json if that worker did not deliver.")  # fmt: skip
        missing = sorted(found[key]["ids"] - set(mapped[key]), key=_natural)
        if missing:
            errors.append(
                f"{worker['label']} findings not in the matrix: {', '.join(missing)}. Every worker "
                "finding belongs to exactly one row (a refuted one keeps its row)."
            )
    return errors


def severity_errors(review, workers, found):
    """The final report explains each severity: why this level, and why it differs from the
    reviewers' rating when it does. For the user deciding what to post; never posted, so post.py
    does not ask for it."""
    errors = []
    for finding in review["findings"]:
        if finding.get("reproduced") == "refuted" or finding.get("severity") not in SEVERITIES:
            continue
        fid = finding.get("id")
        if not str(finding.get("severity_reason") or "").strip():
            errors.append(f"{fid}: `severity_reason` is empty: why {finding['severity']}? Who hits "
                          "it, how often, and what breaks")  # fmt: skip
        rated = rated_severity(finding, workers, found)
        if rated and rated != finding["severity"] and \
                not str(finding.get("severity_change") or "").strip():  # fmt: skip
            errors.append(f"{fid}: the reviewers rated it {rated} and the row says "
                          f"{finding['severity']}: say why in `severity_change`")  # fmt: skip
    return errors


def cause_errors(review):
    """The final report says what the change has to do with each bug and how much its fix takes. For
    the user deciding what to post; never posted, so post.py does not ask for it."""
    errors = []
    for finding in review["findings"]:
        if finding.get("reproduced") == "refuted":
            continue
        fid = finding.get("id")
        if finding.get("cause") not in CAUSES:
            errors.append(f"{fid}: `cause` must be one of {', '.join(CAUSES)}")
        elif not str(finding.get("cause_reason") or "").strip():
            errors.append(f"{fid}: `cause_reason` is empty: what shows that it is "
                          f"{finding['cause']}?")  # fmt: skip
        if finding.get("fix_size") not in FIX_SIZES:
            errors.append(f"{fid}: `fix_size` must be one of {', '.join(FIX_SIZES)}")
        if finding.get("broken_by_fix", False) not in (True, False):
            errors.append(f"{fid}: `broken_by_fix` must be true or false")
    return errors


def _natural(text):
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", text)]


# --- rendering ---------------------------------------------------------------------------------


def cell(text):
    return str(text).replace("|", "\\|").replace("\n", " ").strip()


def line_span(finding):
    end = finding.get("end_line")
    return f"{finding['line']}-{end}" if end and end > finding["line"] else f"{finding['line']}"


def location(finding):
    if not finding.get("file"):
        return "—"
    return f"`{finding['file']}:{line_span(finding)}`"


def short_paths(findings):
    """{path: the shortest trailing part of it that no other finding's file shares}."""
    paths = sorted({f["file"] for f in findings if f.get("file")})
    short = {}
    for path in paths:
        parts = path.split("/")
        for depth in range(1, len(parts) + 1):
            suffix = "/".join(parts[-depth:])
            if sum(1 for p in paths if p == suffix or p.endswith("/" + suffix)) == 1:
                short[path] = suffix
                break
    return short


def html_text(text):
    """Text for an HTML table cell: escaped, on one line, with `code` spans kept as code."""
    parts = re.split(r"`([^`\n]+)`", " ".join(str(text).split()))
    return "".join(
        f"<code>{html.escape(part)}</code>" if index % 2 else html.escape(part)
        for index, part in enumerate(parts)
    )


def public_table(findings, context):
    """The posted findings as an HTML table for the review body on GitHub.

    GitHub lets comment text break between any two letters, so a markdown table wider than the
    comment shrinks every column and even short cells wrap ("Sev erit y"). `nowrap` keeps the
    short columns whole and leaves all the wrapping to the Finding column. Those cells hold no
    <code>: GitHub's code style turns wrapping back on.
    """
    short = short_paths(findings)
    repo, head = context.get("repo"), context.get("head")

    def where(finding):
        if not finding.get("file"):
            return ""
        label = f"<code>{html.escape(short[finding['file']])}:{line_span(finding)}</code>"
        if repo and head:
            end = finding.get("end_line")
            lines = f"L{finding['line']}" + (f"-L{end}" if end and end > finding["line"] else "")
            url = f"https://github.com/{repo}/blob/{head}/{quote(finding['file'])}#{lines}"
            title = html.escape(finding["file"])
            label = f'<a href="{html.escape(url)}" title="{title}">{label}</a>'
        return f"<br>{label}"

    def row(cells, tag):
        return "<tr>" + "".join(
            f"<{tag}>{text}</{tag}>" if wraps else f"<{tag} nowrap>{text}</{tag}>"
            for text, wraps in cells
        ) + "</tr>"  # fmt: skip

    rows = ["<table>", row([("Finding", True), ("Severity", False), ("Reproduced", False)], "th")]
    for finding in findings:
        rows.append(row([(html_text(finding["title"]) + where(finding), True),
                         (finding["severity"], False),
                         (PUBLIC_CELL[finding["reproduced"]], False)], "td"))  # fmt: skip
    rows.append("</table>")
    return "\n".join(rows)


def analysis_cell(finding, key, found):
    if found[key]["state"] == "pending":
        return "⏳ running"
    if found[key]["state"] != "ok":
        return "⚠️ failed"
    ids = (finding.get("found_by") or {}).get(key) or []
    return "✅ " + ", ".join(ids) if ids else "—"


def matrix_table(findings, workers, found):
    head = ["ID", "Finding", "Severity", "Location"]
    head += [f"{w['label']} analysis" for w in workers] + ["Reproduced"]
    rows = ["| " + " | ".join(head) + " |", "|" + "|".join(["---"] * len(head)) + "|"]
    for finding in findings:
        shift = severity_shift(finding, workers, found)
        severity = f"{finding['severity']} {shift}" if shift else finding["severity"]
        row = [finding["id"], cell(finding["title"]), severity, location(finding)]
        row += [analysis_cell(finding, w["key"], found) for w in workers]
        row.append(VERDICTS[finding.get("reproduced", "pending")])
        rows.append("| " + " | ".join(row) + " |")
    return "\n".join(rows)


def totals_line(findings, workers):
    """"7 findings · all 3 4 · 2 of 3 1 · Claude only 1 · Codex only 0 · … · reproduced 7"."""
    keys = [w["key"] for w in workers]
    found = [sum(1 for k in keys if (f.get("found_by") or {}).get(k)) for f in findings]
    parts = [f"{len(findings)} findings"]
    if len(keys) >= 2:
        parts.append(f"{'both' if len(keys) == 2 else f'all {len(keys)}'} {found.count(len(keys))}")
        for shared in range(len(keys) - 1, 1, -1):
            parts.append(f"{shared} of {len(keys)} {found.count(shared)}")
        for worker in workers:
            alone = sum(1 for f, n in zip(findings, found)
                        if n == 1 and (f.get("found_by") or {}).get(worker["key"]))  # fmt: skip
            parts.append(f"{worker['label']} only {alone}")
        if found.count(0):
            parts.append(f"found during reproduction {found.count(0)}")
    counts = {v: sum(1 for f in findings if f.get("reproduced", "pending") == v) for v in VERDICTS}
    parts += [f"{label} {counts[v]}" for v, label in TOTAL_LABELS.items() if counts[v]]
    return " · ".join(parts)


def comment_body(finding, anchor):
    """One finding as the PR author reads it: no reviewer names, no review numbering."""
    # GitHub turns each newline in a comment into a line break, but only a blank line starts a
    # new paragraph with space above it: the title and its facts stay together, every section
    # after them is its own paragraph.
    header = [
        f"**{finding['title'].strip()}**",
        f"Severity: {finding['severity']} · {PUBLIC_VERDICT[finding['reproduced']]}",
    ]
    sections = ["\n".join(header)]
    if finding.get("file") and anchor["kind"] != "inline":
        where = "pinned to the nearest changed line" if anchor["kind"] == "nearest" else \
            "not part of this diff"  # fmt: skip
        sections.append(f"**Location:** {location(finding)} ({where})")
    sections.append(f"**Problem:** {finding['problem'].strip()}")
    if str(finding.get("repro") or "").strip():
        sections.append(f"**Repro:** {finding['repro'].strip()}")
    sections.append(f"**Suggested fix:** {finding['fix'].strip()}")
    suggestion = str(finding.get("suggestion") or "").strip("\n")
    if suggestion.strip():
        if anchor.get("exact"):
            fence = "suggestion"
        else:
            extension = (finding.get("file") or "").rsplit(".", 1)[-1].lower()
            fence = LANGUAGES.get(extension, "")
        sections.append(f"```{fence}\n{suggestion}\n```")
    return "\n\n".join(sections)


def public_summary(findings, context, any_inline):
    """The review body: counts and lists only the findings being posted, in this review."""
    total = len(findings)
    shown = sum(1 for f in findings if f["reproduced"] == "yes")
    issues = f"{total} issue" + ("" if total == 1 else "s")
    if shown == total:
        state = "reproduced locally" if total == 1 else "all reproduced locally"
    elif shown == 0:
        state = "not reproduced locally (unconfirmed)"
    else:
        state = f"{shown} of {total} reproduced locally"
    line = f"**Review:** {issues}, {state}."
    if total == 1:
        return line + (" Details inline." if any_inline else "")
    return line + "\n\n" + public_table(findings, context)


# --- hidden statistics markers -----------------------------------------------------------------
#
# Every posted comment ends with an HTML comment GitHub does not render, holding who found the
# finding, so stats.py can count per reviewer and model long after the session is gone. Hidden is
# not private: the raw text shows up through the API and in a quote reply, so markers hold
# reviewer keys, models, severities and verdicts, never the text of findings that were not posted.

MARKER = "thorough-review"


def hidden(kind, data):
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    text = text.replace("--", "-\\u002d")  # "--" may not occur inside an HTML comment
    return f"<!-- {MARKER}:{kind} {text} -->"


def finding_marker(finding, context):
    keys = [w["key"] for w in context["workers"]]
    return {"v": 1, "run": context.get("run_id"), "f": finding["id"], "sev": finding["severity"],
            "rep": finding.get("reproduced"),
            "by": [k for k in keys if (finding.get("found_by") or {}).get(k)]}  # fmt: skip


def run_marker(context, review, posting):
    """The whole matrix without its text: every row, posted or not, and each reviewer's model."""
    declared = review.get("reviewers") or {}
    reviewers = {}
    for worker in context["workers"]:
        entry = {"model": worker["model"], "state": str(declared.get(worker["key"], "ok"))}
        if worker.get("effort"):
            entry["effort"] = worker["effort"]
        reviewers[worker["key"]] = entry
    rows = []
    for finding in sort_rows(review["findings"]):
        row = finding_marker(finding, context)
        del row["v"], row["run"]
        row["posted"] = bool(finding.get("posted")) or finding["id"] in posting
        rows.append(row)
    return {"v": 1, "run": context.get("run_id"), "pr": (context.get("pr") or {}).get("number"),
            "head": context["head"], "reviewers": reviewers, "rows": rows}  # fmt: skip


def review_payload(context, review, findings, files, bodies=None):
    """The GitHub review for these findings: (payload, [(finding, anchor, visible body)]).

    The bodies in the payload are the visible ones plus a hidden statistics marker each.
    `bodies` replaces the visible text of some findings, by id.
    """
    inline, general, entries = [], [], []
    for finding in findings:
        anchor = resolve_anchor(files, finding.get("file"), finding.get("line"),
                                finding.get("end_line"))  # fmt: skip
        body = (bodies or {}).get(finding["id"]) or comment_body(finding, anchor)
        entries.append((finding, anchor, body))
        posted = body + "\n\n" + hidden("finding", finding_marker(finding, context))
        if anchor["kind"] == "general":
            general.append(posted)
            continue
        comment = {"path": finding["file"], "line": anchor["line"], "side": "RIGHT", "body": posted}
        if anchor.get("start_line"):
            comment["start_line"] = anchor["start_line"]
            comment["start_side"] = "RIGHT"
        inline.append(comment)
    summary = [public_summary(findings, context, bool(inline))] if findings else []
    for body in general:
        summary += ["---", body]
    summary.append(hidden("run", run_marker(context, review, {f["id"] for f in findings})))
    payload = {"commit_id": context["head"], "event": "COMMENT", "body": "\n\n".join(summary),
               "comments": inline}  # fmt: skip
    return payload, entries


def sort_rows(rows):
    order = {severity: index for index, severity in enumerate(SEVERITIES)}
    return sorted(rows, key=lambda f: (order.get(f["severity"], 9), _natural(f["id"])))


def postable(findings):
    """Rows that get a draft: not refuted, not switched off with `comment: false`."""
    return [f for f in findings if f["reproduced"] != "refuted" and f.get("comment", True)]


def anchor_label(finding, anchor):
    if anchor["kind"] == "general":
        return "general comment (review body): the file is not in the diff"
    span = f"lines {anchor['start_line']}-{anchor['line']}" if anchor.get("start_line") else \
        f"line {anchor['line']}"  # fmt: skip
    label = f"inline on `{finding['file']}`, {span} (RIGHT side)"
    if anchor["kind"] == "nearest":
        label += f"; nearest changed line, {anchor['distance']} lines from the actual location"
    return label


def build(run_dir, context, review, found, draft):
    workers = context["workers"]
    findings = sort_rows(review["findings"])
    files = parse_diff((run_dir / "diff.patch").read_text())
    pr = context.get("pr")

    title = f"PR #{pr['number']}: {pr['title']}" if pr else f"branch `{context['branch']}`"
    out = [f"# Thorough review of {title}", ""]
    if pr:
        out.append(pr["url"])
    stats = context["diff"]
    out.append(
        f"Base `{context['base_ref']}` ({context['merge_base'][:10]}) → head "
        f"`{context['branch']}` ({context['head'][:10]}) · {stats['files']} files, "
        f"+{stats['additions']} −{stats['deletions']}"
    )
    who = [f"{w['label']} analysis: `{w['model']}`" + (f" ({w['effort']})" if w.get("effort") else "")
           + ("" if found[w["key"]]["state"] == "ok" else f" — {found[w['key']]['state']}")
           for w in workers]  # fmt: skip
    helpers = sorted({str(f["reproduced_by"]) for f in findings if f.get("reproduced_by")})
    by = "main agent" + (f" and repro workers {', '.join(helpers)}" if helpers else "")
    out.append(" · ".join(who) + f" · Reproduction: {by}, on this machine only")
    for warning in context.get("warnings") or []:
        out.append(f"> ⚠️ {warning}")
    for note in review.get("notes") or []:
        out.append(f"> Note: {note}")

    out += ["", "## Matrix", ""]
    if findings:
        out += [matrix_table(findings, workers, found), "", totals_line(findings, workers)]
        if any(severity_shift(f, workers, found) for f in findings):
            out += ["", "↑ / ↓: rated more / less severe than the reviewers did" +
                    ("." if draft else ", see the finding for why.")]  # fmt: skip
    else:
        out.append("No findings: neither reviewer reported a bug.")
    payload = None
    if draft:
        return "\n".join(out) + "\n", payload

    out += ["", "## Findings"]
    for finding in findings:
        verdict = VERDICTS[finding["reproduced"]]
        out += ["", f"### {finding['id']} · {finding['title'].strip()} ({finding['severity']})", ""]
        out.append(f"- **Location:** {location(finding)}")
        sources = [f"{w['label']} ({', '.join(ids)}, rated {rated or 'without a severity'})"
                   for w, ids, rated in ratings(finding, workers, found)]  # fmt: skip
        out.append(f"- **Found by:** {', '.join(sources) or 'main agent, during reproduction'}")
        if str(finding.get("severity_reason") or "").strip():
            out.append(f"- **Why {finding['severity']}:** {finding['severity_reason'].strip()}")
        shift = severity_shift(finding, workers, found)
        if shift and str(finding.get("severity_change") or "").strip():
            word = "Raised" if shift == "↑" else "Lowered"
            rated = rated_severity(finding, workers, found)
            out.append(f"- **{word} from {rated}:** {finding['severity_change'].strip()}")
        if finding.get("cause") in CAUSES:
            fixed = "; it comes from the fix of an earlier finding" if finding.get("broken_by_fix") else ""
            reason = str(finding.get("cause_reason") or "").strip()
            out.append(f"- **Cause:** {CAUSES[finding['cause']]}{fixed}" +
                       (f" — {reason}" if reason else ""))  # fmt: skip
        helper = f" (repro worker {finding['reproduced_by']})" if finding.get("reproduced_by") else ""
        out.append(f"- **Reproduced:** {verdict}{helper} — {finding['evidence'].strip()}")
        out.append(f"- **Problem:** {finding['problem'].strip()}")
        if str(finding.get("repro") or "").strip():
            out.append(f"- **Repro:** {finding['repro'].strip()}")
        size = f" ({finding['fix_size']})" if finding.get("fix_size") in FIX_SIZES else ""
        out.append(f"- **Suggested fix{size}:** {finding['fix'].strip()}")

    commented = postable(findings)
    skipped = [f for f in findings if f not in commented]
    out += ["", "## Draft PR comments (not posted)", "",
            "Written for the PR author: no reviewer names and no F-numbers (those are only in "
            "the matrix above), and the summary counts only what gets posted."]  # fmt: skip
    if not commented:
        out += ["", "None: no finding is worth a comment."]
    else:
        payload, entries = review_payload(context, review, commented, files)
        if pr:
            out += ["", "### Review summary, if all of them are posted", "", "````markdown",
                    payload["body"], "````"]  # fmt: skip
        for finding, anchor, body in entries:
            posted = finding.get("posted") or {}
            mark = f" · posted: {posted['url']}" if posted.get("url") else ""
            out += ["", f"### {finding['id']} → {anchor_label(finding, anchor)}{mark}", "",
                    "````markdown", body, "````"]  # fmt: skip
        if not pr:
            payload = None
    for finding in skipped:
        reason = "refuted" if finding["reproduced"] == "refuted" else \
            (finding.get("comment_skip_reason") or "comment: false")  # fmt: skip
        out.append(f"\nNo comment for {finding['id']} ({reason}).")

    if payload and context.get("repo"):
        post = SKILL_DIR / "scripts" / "post.py"
        out += [
            "", "## Posting", "",
            "Nothing has been posted. Say which findings to post (\"post F2 and F5\", \"post all\"); "
            "the agent runs:", "",
            "```sh",
            f"python3 {post} {run_dir} F2 F5      # or --all; add --dry-run to preview",
            "```",
        ]  # fmt: skip
    out += ["", f"Run files: `{run_dir}`"]
    return "\n".join(out) + "\n", payload


# --- entry -------------------------------------------------------------------------------------


def finish(run_dir, context):
    """End the review: report leftovers in the working tree and lift the local-only guard."""
    notes = []
    before = set((run_dir / "status-before.txt").read_text().splitlines())
    now = git_out(context["repo_root"], "status", "--porcelain") or ""
    extra = sorted(line for line in now.splitlines()
                   if line not in before and RUNS_DIRNAME not in line)  # fmt: skip
    if extra:
        notes.append("Working tree differs from before the review; remove what reproduction left "
                     "behind (never git clean/checkout/stash): " + "; ".join(extra[:12]))  # fmt: skip
    marker = run_dir.parent / ACTIVE_MARKER
    if marker.exists() and marker.read_text().strip() == run_dir.name:
        marker.unlink()
    return notes


def status(run_dir, context):
    """Where the review stands, from the files alone: what to do next."""
    review_path = run_dir / "review.json"
    try:
        review = read_json(review_path) if review_path.exists() else {}
    except ValueError as error:
        return {"review": f"review.json is not valid JSON: {error}"}
    rows = review.get("findings") or []
    declared = review.get("reviewers") or {w["key"]: "pending" for w in context["workers"]}
    found = worker_findings(run_dir, context["workers"], declared)
    reviewers, todo = {}, []
    for worker in context["workers"]:
        key, info = worker["key"], found[worker["key"]]
        mapped = {i for row in rows for i in ((row.get("found_by") or {}).get(key) or [])}
        unmerged = sorted(info["on_disk"] - mapped, key=_natural)
        reviewers[key] = {"state": info["state"], "report": info["report"],
                          "findings": len(info["on_disk"]), "unmerged": unmerged}  # fmt: skip
        if info["report"] == "arrived" and unmerged:
            todo.append(f"merge {', '.join(unmerged)} from findings-{key}.json into rows, then "
                        f"set reviewers.{key} to \"ok\"")  # fmt: skip
        elif info["report"] == "arrived" and info["state"] == "pending":
            todo.append(f"set reviewers.{key} to \"ok\" (all its findings are in rows)")
    verdicts = {}
    for row in rows:
        verdicts.setdefault(row.get("reproduced", "pending"), []).append(row.get("id"))
    pending = verdicts.get("pending", [])
    services = [r.get("id") for r in rows
                if r.get("reproduced", "pending") == "pending" and r.get("needs_services")]  # fmt: skip
    result = {
        "reviewers": reviewers,
        "rows": {verdict: ids for verdict, ids in verdicts.items()},
        "pending_rows": len(pending),
        "needs_services": services,
        "setup_notes": (run_dir / "setup.md").exists(),
        "todo": todo,
    }  # fmt: skip
    plan_path = run_dir / "repro-workers.json"
    if plan_path.exists():
        plan = read_json(plan_path)
        result["repro_workers"] = {g["name"]: g.get("state") for g in plan.get("groups", [])}
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("run_dir")
    parser.add_argument("--draft", action="store_true")
    parser.add_argument("--final", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--anchor")
    args = parser.parse_args()

    run_dir = Path(args.run_dir).resolve()
    context = read_json(run_dir / "context.json")

    if args.status:
        print(json.dumps(status(run_dir, context), indent=2, ensure_ascii=False))
        return

    if args.anchor:
        match = re.fullmatch(r"(.+):(\d+)(?:-(\d+))?", args.anchor)
        if not match:
            sys.exit("--anchor takes <file>:<line> or <file>:<line>-<end_line>")
        files = parse_diff((run_dir / "diff.patch").read_text())
        end = int(match.group(3)) if match.group(3) else None
        anchor = resolve_anchor(files, match.group(1), int(match.group(2)), end)
        print(anchor)
        return

    review_path = run_dir / "review.json"
    if not review_path.exists():
        sys.exit(f"{review_path} does not exist yet: write it first (see SKILL.md, Phases 2 and 3).")
    try:
        review = read_json(review_path)
    except ValueError as error:
        sys.exit(f"review.json is not valid JSON: {error}")

    found = worker_findings(run_dir, context["workers"], review.get("reviewers") or {})
    errors = validate(review, context["workers"], found, args.draft)
    if not errors and not args.draft:
        errors = severity_errors(review, context["workers"], found) + cause_errors(review)
    if errors:
        print("review.json is not ready:\n- " + "\n- ".join(errors), file=sys.stderr)
        sys.exit(1)

    report, payload = build(run_dir, context, review, found, args.draft)
    if args.draft:
        print(report)
        return
    (run_dir / "report.md").write_text(report)
    if payload:
        write_json(run_dir / "comments.json", payload)
    print(report)
    if args.final:
        for note in finish(run_dir, context):
            print(f"\n⚠️ {note}", file=sys.stderr)


if __name__ == "__main__":
    main()
