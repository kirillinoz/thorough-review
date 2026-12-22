#!/usr/bin/env python3
"""Post chosen findings of a finished review to its pull request, as one GitHub review.

Usage:
  post.py <run_dir> F2 F5 [--dry-run]     these findings (F-numbers from the matrix)
  post.py <run_dir> --all [--dry-run]     every draft not posted yet
  post.py <run_dir> --draft <file> [--dry-run]   a review put together in the viewer app

The comments are built from review.json in the one PR format (render.py's comment_body): no
reviewer names and no F-numbers, and the review summary counts only the findings in this post.
--dry-run prints exactly what would be posted and posts nothing. A real post records the review
link on each row in review.json, so a finding is never posted twice.

Refuses while the review is still running, for a review without a pull request, for refuted
findings, and for a review.json that would not render.

A draft file is what the user chose and wrote themselves in the Reven app:
  {"event": "COMMENT" | "APPROVE" | "REQUEST_CHANGES", "summary": "...",
   "findings": [{"id": "F2", "body": null | "reworded text"}],
   "comments": [{"id": 1, "path": "src/a.ts", "side": "RIGHT" | "LEFT", "start_line": 3,
                 "line": 5, "body": "..."}, {"id": 2, "body": "about the whole change"}]}
With --draft every answer is JSON, and --dry-run returns the review as it would be posted.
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
    MARKER,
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


def send_draft(run_dir, context, review, chosen, draft, notes, dry_run):
    files = parse_diff((run_dir / "diff.patch").read_text())
    payload, entries = draft_payload(context, review, chosen, files, draft)
    # The app shows this next to the preview, so the user decides.
    notes += [f"The PR author does not know the review's numbers, but {leak}."
              for leak in mentions(review["findings"], entries)]  # fmt: skip
    if payload["event"] != "APPROVE" and not visible(payload["body"]) and not payload["comments"]:
        emit({"status": "nothing", "message": "Nothing left to post.", "notes": notes})
    elif dry_run:
        emit(draft_preview(payload, entries, draft, context["pr"]["url"], notes))
    else:
        send(run_dir, context, review, payload, [f["id"] for f in chosen], notes)


def send(run_dir, context, review, payload, ids, notes):
    """Posts the review, records the link on the posted rows, and prints the answer."""
    pr, repo = context["pr"], context["repo"]
    review_path = run_dir / "review.json"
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
    for row in review["findings"]:
        if row["id"] in ids:
            row["posted"] = {"review_id": answer.get("id"), "url": url, "at": when}
    if ids:
        write_json(review_path, review)
    emit({"status": "posted", "url": url, "posted": ids, "notes": notes,
          "payload": str(payload_file)})  # fmt: skip


EVENTS = ("COMMENT", "APPROVE", "REQUEST_CHANGES")


def own_comment(comment, files):
    """(comment for GitHub, None) for a comment on lines of the diff, or (None, what is wrong)."""
    path, line, side = comment["path"], comment.get("line"), comment.get("side") or "RIGHT"
    start = comment.get("start_line") or line
    lines = "right" if side == "RIGHT" else "left"
    for hunk in files.get(path) or []:
        # GitHub takes a range only when all of it is in one hunk.
        if start in hunk[lines] and line in hunk[lines] and start <= line:
            pinned = {"path": path, "line": line, "side": side, "body": comment["body"].strip()}
            if start < line:
                pinned.update(start_line=start, start_side=side)
            return pinned, None
    span = f"{start}-{line}" if start != line else f"{line}"
    return None, f"The comment on {path}:{span} is not on lines of the diff."


def draft_payload(context, review, chosen, files, draft):
    """The review of a draft file: (payload, entries), like review_payload."""
    bodies = {f["id"]: f["body"].strip() for f in draft["findings"] if (f.get("body") or "").strip()}
    payload, entries = review_payload(context, review, chosen, files, bodies)
    general, problems = [], []
    for comment in draft["comments"]:
        if not comment["body"].strip():
            problems.append("A comment is empty.")
        elif not comment.get("path"):
            general.append(comment["body"].strip())
        else:
            pinned, problem = own_comment(comment, files)
            if problem:
                problems.append(problem)
            else:
                payload["comments"].append(pinned)
    if problems:
        fail("Nothing was posted.", problems=problems)
    # The user's own words come first, then what the review found.
    summary = [(draft.get("summary") or "").strip(), *general, payload["body"]]
    payload["body"] = "\n\n".join(part for part in summary if part)
    payload["event"] = draft.get("event") or "COMMENT"
    if payload["event"] not in EVENTS:
        fail(f"Unknown event {payload['event']!r}.")
    return payload, entries


def visible(text):
    return re.sub(rf"\n*<!-- {MARKER}:.*?-->", "", text, flags=re.S).strip()


def draft_preview(payload, entries, draft, url, notes):
    """The review as the PR's readers will see it, comment by comment."""
    sources = [f["id"] for f, anchor, _ in entries if anchor["kind"] != "general"]
    sources += [c["id"] for c in draft["comments"] if c.get("path")]
    comments = [{**comment, "body": visible(comment["body"]), "source": source}
                for comment, source in zip(payload["comments"], sources)]  # fmt: skip
    return {"status": "preview", "url": url, "event": payload["event"],
            "body": visible(payload["body"]), "comments": comments, "notes": notes,
            "bodies": {f["id"]: body for f, _, body in entries}}  # fmt: skip


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("run_dir")
    parser.add_argument("findings", nargs="*")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--draft", help="post what this file of the viewer app describes")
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
    draft = read_json(args.draft) if args.draft else None
    if draft:
        args.findings = [f["id"] for f in draft["findings"]]
    elif args.all == bool(args.findings):
        fail("Name the findings to post (post.py <run_dir> F2 F5) or pass --all, not both.")

    review_path = run_dir / "review.json"
    if draft and not args.findings:
        # The user's own comments can go out whatever became of the agents' review.
        review = read_json(review_path) if review_path.exists() else {}
        review = {"reviewers": {}, "findings": [], **review}
        send_draft(run_dir, context, review, [], draft, [], args.dry_run)
        return
    review = read_json(review_path)
    found = worker_findings(run_dir, context["workers"], review.get("reviewers") or {})
    errors = validate(review, context["workers"], found, draft=False)
    if errors:
        fail("review.json does not render; fix it first.", problems=errors)

    rows = review["findings"]
    chosen, notes = select(rows, args.findings, args.all)
    if draft:
        send_draft(run_dir, context, review, chosen, draft, notes, args.dry_run)
        return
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

    send(run_dir, context, review, payload, ids, notes)


if __name__ == "__main__":
    main()
