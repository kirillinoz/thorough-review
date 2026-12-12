#!/usr/bin/env python3
"""Post chosen findings of a finished review to its pull request, as one GitHub review.

Usage:
  post.py <run_dir> F2 F5 [--dry-run]     these findings (F-numbers from the matrix)
  post.py <run_dir> --all [--dry-run]     every draft not posted yet

The comments are built from review.json in the one PR format (render.py's comment_body): no
reviewer names and no F-numbers, and the review summary counts only the findings in this post.
--dry-run prints exactly what would be posted and posts nothing. A real post records the review
link on each row in review.json, so a finding is never posted twice.

Refuses while the review is still running, for a review without a pull request, for refuted
findings, and for a review.json that would not render.
"""

from __future__ import annotations

import argparse
import datetime
import json
import re
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import ACTIVE_MARKER, emit, read_json, sh, write_json  # noqa: E402
from render import (  # noqa: E402
    anchor_label,
    parse_diff,
    postable,
    review_payload,
    sort_rows,
    validate,
    worker_findings,
)


def fail(message, **extra):
    emit({"status": "error", "message": message, **extra})
    sys.exit(1)


def normalize(raw):
    match = re.fullmatch(r"[Ff]?(\d+)", raw.strip().rstrip(","))
    return f"F{match.group(1)}" if match else None


def select(rows, wanted, take_all):
    """(rows to post, notes about what was left out). Exits on a request it cannot honour."""
    notes = []
    if take_all:
        chosen = [r for r in postable(rows) if not r.get("posted")]
        notes += [f"{r['id']} was posted already" for r in postable(rows) if r.get("posted")]
        return chosen, notes
    by_id = {r["id"]: r for r in rows}
    ids, problems = [], []
    for raw in wanted:
        rid = normalize(raw)
        if not rid or rid not in by_id:
            problems.append(f"{raw!r} is not a finding of this review (rows: {', '.join(by_id)})")
        elif by_id[rid]["reproduced"] == "refuted":
            problems.append(f"{rid} was refuted, so it is not a bug: "
                            f"{by_id[rid].get('evidence', '').strip()}")  # fmt: skip
        elif by_id[rid].get("posted"):
            notes.append(f"{rid} was posted already: {by_id[rid]['posted'].get('url')}")
        elif rid not in ids:
            ids.append(rid)
    if problems:
        fail("Nothing was posted.", problems=problems)
    return sort_rows([by_id[i] for i in ids]), notes


def mentions(rows, entries):
    """Finding numbers of this review that the text about to be posted contains."""
    ids = {r["id"] for r in rows}
    found = []
    for finding, _, body in entries:
        named = sorted({m for m in re.findall(r"(?<![A-Za-z0-9_])F\d+(?![A-Za-z0-9_])", body)
                        if m in ids}, key=lambda i: int(i[1:]))  # fmt: skip
        if named:
            found.append(f"the text of {finding['id']} mentions {', '.join(named)}")
    return found


def preview(payload, entries):
    """Exactly what gets posted, hidden statistics markers included."""
    out = ["## Review summary", "", payload["body"]]
    inline = iter(payload["comments"])
    for finding, anchor, _ in entries:
        if anchor["kind"] == "general":
            continue  # already part of the summary
        out += ["", f"## {finding['id']} → {anchor_label(finding, anchor)}", "", next(inline)["body"]]
    return "\n".join(out)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("run_dir")
    parser.add_argument("findings", nargs="*")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--keep-mentions", action="store_true",
                        help="post even though the text contains something like F2 that is not "
                             "a finding number here (a key name, say)")  # fmt: skip
    args = parser.parse_args()

    run_dir = Path(args.run_dir).resolve()
    context = read_json(run_dir / "context.json")
    pr, repo = context.get("pr"), context.get("repo")
    if not pr or not repo:
        fail("This review has no pull request on GitHub, so there is nowhere to post.")
    marker = run_dir.parent / ACTIVE_MARKER
    if marker.exists() and marker.read_text().strip() == run_dir.name:
        fail("This review is still running. Finish it (render.py --final) before posting.")
    if args.all == bool(args.findings):
        fail("Name the findings to post (post.py <run_dir> F2 F5) or pass --all, not both.")

    review_path = run_dir / "review.json"
    review = read_json(review_path)
    found = worker_findings(run_dir, context["workers"], review.get("reviewers") or {})
    errors = validate(review, context["workers"], found, draft=False)
    if errors:
        fail("review.json does not render; fix it first.", problems=errors)

    rows = review["findings"]
    chosen, notes = select(rows, args.findings, args.all)
    if not chosen:
        emit({"status": "nothing", "message": "Nothing left to post.", "notes": notes})
        return
    files = parse_diff((run_dir / "diff.patch").read_text())
    payload, entries = review_payload(context, review, chosen, files)
    ids = [f["id"] for f in chosen]
    leaks = mentions(rows, entries)
    if leaks and not args.keep_mentions:
        fail("The PR author never sees the review's F-numbers, but " + "; ".join(leaks) + ". "
             "Reword those rows in review.json (name the function or the behavior instead), "
             "then post again. Nothing was posted.")  # fmt: skip

    if args.dry_run:
        print(f"Would post {len(ids)} finding(s) to {pr['url']} ({', '.join(ids)}). Nothing posted.")
        for note in notes:
            print(f"Note: {note}")
        print()
        print(preview(payload, entries))
        return

    gh = shutil.which("gh")
    if not gh:
        fail("The gh CLI is not on PATH.")
    code, out, _ = sh([gh, "pr", "view", str(pr["number"]), "--repo", repo, "--json",
                       "headRefOid,state"], timeout=60)  # fmt: skip
    if code == 0:
        live = json.loads(out)
        if live.get("headRefOid") and live["headRefOid"] != context["head"]:
            notes.append("The PR has new commits since the review. The comments are posted on "
                         "the reviewed commit; GitHub marks those whose lines changed since as "
                         "outdated.")  # fmt: skip
        if live.get("state") and live["state"] != "OPEN":
            notes.append(f"The PR is {live['state'].lower()}.")

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    payload_file = run_dir / f"post-{stamp}.json"
    write_json(payload_file, payload)
    code, out, err = sh([gh, "api", f"repos/{repo}/pulls/{pr['number']}/reviews", "--method",
                         "POST", "--input", str(payload_file)], timeout=120)  # fmt: skip
    if code != 0:
        fail("GitHub refused the review; nothing was posted.",
             details=(err or out).strip()[-1500:], payload=str(payload_file))  # fmt: skip
    try:
        answer = json.loads(out)
    except json.JSONDecodeError:
        answer = {}
    url = answer.get("html_url") or pr["url"]
    when = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    for row in rows:
        if row["id"] in ids:
            row["posted"] = {"review_id": answer.get("id"), "url": url, "at": when}
    write_json(review_path, review)
    emit({"status": "posted", "url": url, "posted": ids, "notes": notes,
          "payload": str(payload_file)})  # fmt: skip


if __name__ == "__main__":
    main()
