#!/usr/bin/env python3
"""Statistics over thorough reviews: what each reviewer and model found, how severe, how much of
it reproduced, how much was refuted (false alarms), what only it found, and how many of the
confirmed bugs it caught.

Usage:
  stats.py --repo owner/name [--author login] [--since YYYY-MM-DD] [--json]
  stats.py --local <run folder or workspace> [...] [--json]

--repo reads the hidden `thorough-review:run` markers that post.py puts in every review it posts
(GitHub, read only), so it works long after the sessions and run folders are gone. A run's marker
holds the whole matrix, posted or not, without any finding text. --local reads run folders still
on disk (`.thorough-review/<run>/`), for reviews that were never posted. Both can be combined.
"""

from __future__ import annotations

import argparse
import datetime
import json
import re
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import read_json, sh  # noqa: E402
from render import SEVERITIES, run_marker  # noqa: E402

RUN_MARKER = re.compile(r"<!-- thorough-review:run (\{[^\n]*?\}) -->")
LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def fail(message):
    print(f"stats.py: {message}", file=sys.stderr)
    sys.exit(1)


# --- sources -----------------------------------------------------------------------------------


def gh_json(gh, args):
    code, out, err = sh([gh, "api", *args], timeout=120)
    if code != 0:
        raise RuntimeError((err or out).strip()[-300:])
    return json.loads(out or "null")


def runs_from_github(gh, repo, author, since):
    """Run markers from the author's reviews on PRs updated since `since`."""
    numbers, page = [], 1
    while True:
        pulls = gh_json(gh, ["-X", "GET", f"repos/{repo}/pulls", "-f", "state=all", "-f",
                             "sort=updated", "-f", "direction=desc", "-f", "per_page=100", "-f",
                             f"page={page}"])  # fmt: skip
        if not pulls:
            break
        for pull in pulls:
            if pull["updated_at"][:10] >= since:
                numbers.append(pull["number"])
        if pulls[-1]["updated_at"][:10] < since or len(pulls) < 100:
            break
        page += 1

    def reviews(number):
        bodies = gh_json(gh, ["-X", "GET", f"repos/{repo}/pulls/{number}/reviews", "-f",
                              "per_page=100", "--jq",
                              f'[.[] | select(.user.login == "{author}") | .body]'])  # fmt: skip
        found = []
        for body in bodies or []:
            for match in RUN_MARKER.finditer(body or ""):
                try:
                    found.append(json.loads(match.group(1)))
                except ValueError:
                    continue
        return found

    with ThreadPoolExecutor(max_workers=8) as pool:
        batches = list(pool.map(reviews, numbers))
    return [run for batch in batches for run in batch], len(numbers)


def runs_from_disk(paths):
    runs = []
    for raw in paths:
        path = Path(raw).expanduser().resolve()
        candidates = [path] if (path / "review.json").exists() else \
            sorted(p.parent for p in path.glob(".thorough-review/*/review.json"))  # fmt: skip
        for run_dir in candidates:
            try:
                context = read_json(run_dir / "context.json")
                review = read_json(run_dir / "review.json")
                runs.append(run_marker(context, review, set()))
            except (OSError, ValueError, KeyError):
                print(f"stats.py: skipped {run_dir} (incomplete run)", file=sys.stderr)
    return runs


def merge_runs(runs):
    """One entry per run: a run posted in several reviews appears in each of their markers."""
    merged = {}
    for run in runs:
        key = run.get("run") or f"{run.get('pr')}@{run.get('head')}"
        if key not in merged:
            merged[key] = json.loads(json.dumps(run))
            continue
        posted = {r["f"] for r in run.get("rows", []) if r.get("posted")}
        for row in merged[key]["rows"]:
            row["posted"] = row.get("posted") or row["f"] in posted
    return list(merged.values())


# --- statistics --------------------------------------------------------------------------------


def summarize(runs):
    groups = {}
    for run in runs:
        rows = run.get("rows", [])
        confirmed = sum(1 for r in rows if r.get("rep") == "yes")
        for key, info in (run.get("reviewers") or {}).items():
            model = info.get("model", "?") + (f" ({info['effort']})" if info.get("effort") else "")
            group = groups.setdefault((key, model), {
                "reviewer": key, "model": model, "runs": 0, "failed": 0, "found": 0,
                **{s: 0 for s in SEVERITIES}, "reproduced": 0, "refuted": 0, "unconfirmed": 0,
                "only": 0, "posted": 0, "caught": 0, "confirmed": 0,
            })  # fmt: skip
            if not str(info.get("state", "ok")).startswith("ok"):
                group["failed"] += 1
                continue
            group["runs"] += 1
            group["confirmed"] += confirmed
            for row in rows:
                if key not in (row.get("by") or []):
                    continue
                group["found"] += 1
                if row.get("sev") in SEVERITIES:
                    group[row["sev"]] += 1
                verdict = row.get("rep")
                if verdict == "yes":
                    group["reproduced"] += 1
                    group["caught"] += 1
                elif verdict == "refuted":
                    group["refuted"] += 1
                else:
                    group["unconfirmed"] += 1
                group["only"] += len(row.get("by") or []) == 1
                group["posted"] += bool(row.get("posted"))
    return sorted(groups.values(), key=lambda g: (-g["caught"], g["reviewer"], g["model"]))


def percent(part, whole):
    return f"{round(100 * part / whole)}%" if whole else "—"


def table(groups, runs):
    head = ["Reviewer", "Model", "Runs", "Found", "Critical", "High", "Medium", "Low",
            "Reproduced", "Refuted", "Only it", "Caught of confirmed"]  # fmt: skip
    out = ["| " + " | ".join(head) + " |", "|" + "|".join(["---"] * len(head)) + "|"]
    for g in groups:
        runs_cell = f"{g['runs']}" + (f" (+{g['failed']} failed)" if g["failed"] else "")
        out.append("| " + " | ".join([
            g["reviewer"], f"`{g['model']}`", runs_cell, str(g["found"]),
            *(str(g[s]) for s in SEVERITIES),
            f"{g['reproduced']} ({percent(g['reproduced'], g['found'])})",
            f"{g['refuted']} ({percent(g['refuted'], g['found'])})", str(g["only"]),
            f"{g['caught']} of {g['confirmed']} ({percent(g['caught'], g['confirmed'])})",
        ]) + " |")  # fmt: skip
    rows = [r for run in runs for r in run.get("rows", [])]
    nobody = sum(1 for r in rows if not r.get("by"))
    prs = len({run.get("pr") for run in runs if run.get("pr")})
    out += ["", f"{len(runs)} runs on {prs} PRs · {len(rows)} findings · "
                f"{sum(1 for r in rows if r.get('rep') == 'yes')} reproduced · "
                f"{sum(1 for r in rows if r.get('rep') == 'refuted')} refuted · "
                f"{sum(1 for r in rows if r.get('posted'))} posted · "
                f"{nobody} found only while reproducing"]  # fmt: skip
    out += ["", "Found: findings the reviewer reported (merged rows). Reproduced and Refuted: "
                "share of those. Only it: no other reviewer reported it. Caught of confirmed: "
                "reproduced bugs it reported, out of all reproduced bugs in the runs it took part in."]  # fmt: skip
    return "\n".join(out)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo")
    parser.add_argument("--author")
    parser.add_argument("--since", default=(datetime.date.today() - datetime.timedelta(days=365)).isoformat())
    parser.add_argument("--local", nargs="*", default=[])
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if not args.repo and not args.local:
        fail("pass --repo owner/name, --local <path>, or both")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.since):
        fail("--since takes YYYY-MM-DD")

    runs, scanned = [], 0
    if args.repo:
        if not REPO.match(args.repo):
            fail(f"not a repository name: {args.repo!r}")
        gh = shutil.which("gh") or fail("the gh CLI is not on PATH")
        author = args.author or gh_json(gh, ["user", "--jq", "{login: .login}"])["login"]
        if not LOGIN.match(author):
            fail(f"not a GitHub login: {author!r}")
        try:
            found, scanned = runs_from_github(gh, args.repo, author, args.since)
        except RuntimeError as error:
            fail(f"GitHub: {error}")
        runs += found
    runs += runs_from_disk(args.local)
    runs = merge_runs(runs)
    groups = summarize(runs)
    if args.json:
        print(json.dumps({"runs": runs, "reviewers": groups}, indent=2, ensure_ascii=False))
        return
    if not runs:
        where = f"in {scanned} PRs of {args.repo} updated since {args.since}" if args.repo else "there"
        print(f"No thorough-review markers found {where}. Only reviews posted with post.py carry them.")
        return
    print(table(groups, runs))


if __name__ == "__main__":
    main()
