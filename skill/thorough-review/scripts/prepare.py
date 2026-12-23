#!/usr/bin/env python3
"""Phase 0 of /thorough-review: resolve what is under review and create the run directory.

Usage: prepare.py [<pr-number> | #<n> | <pr-url>] [--base <ref>] [--local-head] [--command <name>]
                  [--reviewers <key>,…] [--known <file>]

--local-head reviews what is checked out, also when the PR has newer commits. --command is the
slash command the user typed, for a review that continues in another workspace. --reviewers takes only
these from config.json, whatever projects.json says about the project.

Prints one JSON object. `status` is one of:
  ready      the change is checked out here; `run_dir` holds diff.patch, files.txt, context.json
  elsewhere  the PR is checked out in another Orca workspace; run `handoff` and stop
  missing    the PR is checked out nowhere; run `handoff` (fetch, then create a workspace) and stop
  behind     the PR has newer commits; run `update`, then this script again
  unguarded  the local-only guard does not run in this agent; nothing was created
  empty      nothing differs from the base
  error      see `message`

Reads from GitHub (gh pr view) and fetches the base ref; never writes to a remote.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shlex
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    ACTIVE_MARKER,
    NO_GUARD,
    RUNS_DIRNAME,
    effort_flags,
    emit,
    git,
    git_out,
    guard_ran,
    load_config,
    named_reviewers,
    orca_cli,
    project_name,
    saved_reviewers,
    sh,
    start_prompt,
    write_json,
)
from viewer import show  # noqa: E402

PR_FIELDS = (
    "number,title,url,body,author,baseRefName,baseRefOid,headRefName,headRefOid,"
    "isCrossRepository,isDraft,state"
)
PR_URL = re.compile(r"^https?://[^/\s]+/([^/\s]+)/([^/\s]+)/pull/(\d+)(?:[/?#].*)?$")


def fail(message, **extra):
    emit({"status": "error", "message": message, **extra})
    sys.exit(1)


def parse_target(raw):
    """-> (pr_number | None, 'owner/repo' | None)."""
    if not raw:
        return None, None
    text = raw.strip()
    if re.fullmatch(r"#?\d+", text):
        return int(text.lstrip("#")), None
    match = PR_URL.match(text)
    if match:
        return int(match.group(3)), f"{match.group(1)}/{match.group(2)}"
    fail(f"Cannot read {raw!r} as a PR number or pull request URL.")


def gh_pr(root, number):
    """PR metadata, or (None, reason). Without a number gh infers the PR from the branch."""
    args = ["gh", "pr", "view"] + ([str(number)] if number else []) + ["--json", PR_FIELDS]
    code, out, err = sh(args, cwd=root, timeout=60)
    if code != 0:
        return None, (err.strip().splitlines() or ["gh pr view failed"])[-1]
    try:
        return json.loads(out), None
    except json.JSONDecodeError:
        return None, "gh pr view returned unreadable JSON"


def orca_json(root, *args):
    cli = orca_cli()
    if not cli:
        return None
    code, out, _ = sh([cli, *args, "--json"], cwd=root, timeout=30)
    if code != 0:
        return None
    try:
        return json.loads(out).get("result")
    except json.JSONDecodeError:
        return None


def pick_remote(root, repo_slug):
    """The remote that points at the PR's repository, else origin, else the first one."""
    remotes = (git_out(root, "remote") or "").split()
    if not remotes:
        return None
    if repo_slug:
        needle = repo_slug.lower()
        for remote in remotes:
            url = (git_out(root, "remote", "get-url", remote) or "").lower()
            if url.rstrip("/").removesuffix(".git").endswith(needle):
                return remote
    return "origin" if "origin" in remotes else remotes[0]


def head_relation(root, head, pr_head):
    if git(root, "cat-file", "-e", f"{pr_head}^{{commit}}")[0] != 0:
        return "unknown (the PR head commit is not fetched here)"
    if git(root, "merge-base", "--is-ancestor", head, pr_head)[0] == 0:
        return "behind (the PR has newer commits)"
    if git(root, "merge-base", "--is-ancestor", pr_head, head)[0] == 0:
        return "ahead (local commits are not in the PR)"
    return "diverged"


def launch_flags(config, command, arguments):
    main = config["main"]
    return [
        "--agent", main["agent"], "--model", main["model"], *effort_flags(main),
        "--prompt", start_prompt(main["agent"], command, arguments),
    ]  # fmt: skip


def handoff_elsewhere(config, command, arguments, path):
    cli = orca_cli() or "orca"
    argv = [cli, "agent", "launch", "--worktree", f"path:{path}"]
    argv += launch_flags(config, command, arguments) + ["--focus", "--json"]
    return [shlex.join(argv)]


def handoff_missing(config, command, arguments, number, remote):
    # `orca worktree create --pr` only links the PR to the workspace; it does not check the PR
    # out. So the head is fetched to a ref of its own (this also works for PRs from forks) and
    # the workspace starts from that ref.
    cli = orca_cli() or "orca"
    ref = f"refs/remotes/{remote}/pr/{number}"
    fetch = ["git", "fetch", remote, f"+refs/pull/{number}/head:{ref}"]
    create = [cli, "worktree", "create", "--name", f"pr-{number}-review"]
    create += ["--base-branch", f"{remote}/pr/{number}", "--pr", str(number), "--no-parent"]
    create += launch_flags(config, command, arguments) + ["--activate", "--json"]
    return [shlex.join(fetch), shlex.join(create)]


def find_other_workspace(root, repo_id, pr, here):
    listing = orca_json(root, "worktree", "list")
    for tree in (listing or {}).get("worktrees", []):
        if tree.get("path") == here or tree.get("isArchived"):
            continue
        if repo_id and tree.get("repoId") != repo_id:
            continue
        same_branch = tree.get("branch") == f"refs/heads/{pr['headRefName']}"
        if tree.get("linkedPR") == pr["number"] or tree.get("head") == pr["headRefOid"]:
            return tree
        if same_branch and not pr.get("isCrossRepository"):
            return tree
    return None


def default_base(root, branch):
    symbolic = git_out(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    for candidate in [symbolic, "origin/main", "origin/master", "main", "master"]:
        if not candidate or candidate == branch:
            continue
        if git(root, "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}")[0] == 0:
            return candidate
    return None


def diff_stats(root, diff_args):
    files = additions = deletions = 0
    for line in (git_out(root, "diff", "--numstat", "-M", *diff_args) or "").splitlines():
        parts = line.split("\t")
        if len(parts) >= 3:
            files += 1
            additions += int(parts[0]) if parts[0].isdigit() else 0
            deletions += int(parts[1]) if parts[1].isdigit() else 0
    return files, additions, deletions


def main():
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("target", nargs="?")
    parser.add_argument("--base")
    parser.add_argument("--local-head", action="store_true")
    parser.add_argument("--command", default="/thorough-review")
    parser.add_argument("--known", help="a file with what earlier reviews of this change found")
    parser.add_argument("--reviewers", help="only these, by their key in config.json: claude,codex")
    args = parser.parse_args()

    code, top, _ = sh(["git", "rev-parse", "--show-toplevel"])
    if code != 0:
        fail("Not inside a git repository. Open the PR's workspace and run again.")
    root = top.strip()
    # Before anything exists: the coordinator is about to run code that nobody has approved.
    if not guard_ran(root):
        emit({"status": "unguarded", "message": NO_GUARD})
        sys.exit(1)
    head = git_out(root, "rev-parse", "HEAD")
    branch = git_out(root, "rev-parse", "--abbrev-ref", "HEAD") or "HEAD"
    if not head:
        fail("This repository has no commits yet.")

    known = None
    if args.known:
        try:
            known = Path(args.known).read_text()
        except (OSError, UnicodeDecodeError) as error:
            fail(f"What is known about the change can't be read: {error}")

    config = load_config()
    reviewers = None
    if args.reviewers is not None:
        try:
            reviewers = named_reviewers(config, args.reviewers)
        except ValueError as error:
            fail(str(error))
    number, url_repo = parse_target(args.target)
    current = (orca_json(root, "worktree", "current") or {}).get("worktree") or {}
    linked_pr = current.get("linkedPR") if isinstance(current.get("linkedPR"), int) else None
    warnings = []

    # --- which change is under review -------------------------------------------------------
    pr = None
    if number:
        pr, reason = gh_pr(root, number)
        if not pr:
            fail(f"Could not read PR #{number}: {reason}")
    elif not args.base:
        pr, _ = gh_pr(root, linked_pr)  # linked PR, else whatever gh infers from the branch
        if pr and pr.get("state") not in (None, "OPEN") and pr["headRefOid"] != head:
            pr = None  # an old, closed PR of a reused branch name is not this change

    repo_slug = None
    if pr:
        match = PR_URL.match(pr.get("url") or "")
        repo_slug = f"{match.group(1)}/{match.group(2)}" if match else None
        if url_repo and repo_slug and url_repo.lower() != repo_slug.lower():
            fail(
                f"That URL is a pull request of {url_repo}, but this workspace is {repo_slug}. "
                "Open a workspace of that repository and run again."
            )

    remote = pick_remote(root, repo_slug)

    if pr and number:
        here = (
            head == pr["headRefOid"]
            or linked_pr == pr["number"]
            or (branch == pr["headRefName"] and not pr.get("isCrossRepository"))
        )
        if not here:
            arguments = [str(pr["number"])]
            if args.known:
                arguments += ["--known", str(Path(args.known).resolve())]
            if reviewers:
                arguments += ["--reviewers", ",".join(worker["key"] for worker in reviewers)]
            arguments = shlex.join(arguments)
            other = find_other_workspace(root, current.get("repoId"), pr, root)
            if other:
                emit({
                    "status": "elsewhere",
                    "message": f"PR #{pr['number']} is checked out in workspace "
                               f"{other.get('displayName') or other['path']!r}. Run `handoff`, "
                               "tell the user the review continues there, and stop.",
                    "workspace": {"path": other["path"], "name": other.get("displayName")},
                    "handoff": handoff_elsewhere(config, args.command, arguments,
                                                 other["path"]),
                })  # fmt: skip
                return
            if not remote:
                fail(f"PR #{pr['number']} is not checked out and this repository has no remote.")
            emit({
                "status": "missing",
                "message": f"PR #{pr['number']} is not checked out in any Orca workspace. Run the "
                           "`handoff` commands in order (fetch the PR head, create its workspace "
                           "with the review agent), tell the user, and stop.",
                "handoff": handoff_missing(config, args.command, arguments, pr["number"],
                                           remote),
            })  # fmt: skip
            return

    porcelain = git_out(root, "status", "--porcelain") or ""
    dirty = [line for line in porcelain.splitlines() if RUNS_DIRNAME not in line]

    if pr and head != pr["headRefOid"]:
        pr_head = pr["headRefOid"]
        if remote and git(root, "cat-file", "-e", f"{pr_head}^{{commit}}")[0] != 0:
            git(root, "fetch", "--quiet", remote, f"refs/pull/{pr['number']}/head", timeout=90)
        relation = head_relation(root, head, pr_head)
        # Before the run directory exists: a run of the old commits would be thrown away at once,
        # but the viewer app would already show and explain it.
        if relation.startswith("behind") and not dirty and not args.local_head:
            emit({
                "status": "behind",
                "message": f"PR #{pr['number']} has newer commits than this checkout "
                           f"({head[:10]}, the PR is at {pr_head[:10]}). Run `update`, then run "
                           "prepare.py again with the same arguments. If `update` fails, add "
                           "--local-head to review what is checked out.",
                "update": f"git merge --ff-only {pr_head}",
            })  # fmt: skip
            return
        warnings.append(
            f"Local HEAD {head[:10]} is not the PR head {pr_head[:10]}: "
            f"{relation}. Reviewing local HEAD."
        )

    # --- base and merge base -----------------------------------------------------------------
    if pr:
        mode = "pr"
        if remote:
            code, _, err = git(root, "fetch", "--quiet", remote, pr["baseRefName"], timeout=90)
            if code != 0:
                warnings.append(f"Could not fetch {remote}/{pr['baseRefName']}; using local refs.")
        candidates = [f"{remote}/{pr['baseRefName']}" if remote else None, pr["baseRefName"],
                      pr.get("baseRefOid")]  # fmt: skip
    else:
        mode = "local"
        base = args.base or default_base(root, branch)
        if not base:
            fail("No pull request found for this branch and no default base branch. "
                 f"Pass one: {args.command} --base <ref>")  # fmt: skip
        candidates = [base]

    base_ref = merge_base = None
    for candidate in filter(None, candidates):
        merge_base = git_out(root, "merge-base", candidate, "HEAD")
        if merge_base:
            base_ref = candidate
            break
    if not merge_base:
        fail(f"Could not find a merge base with {', '.join(filter(None, candidates))}.")

    # A PR review covers what is committed; a local review also covers uncommitted edits.
    diff_args = [merge_base, "HEAD"] if mode == "pr" else [merge_base]
    if dirty and mode == "pr":
        warnings.append("Uncommitted changes are present; the review covers committed HEAD only.")
    if mode == "local":
        untracked = [line[3:] for line in dirty if line.startswith("??")]
        if untracked:
            warnings.append(
                "Untracked files are not in the diff (git add -N them to include): "
                + ", ".join(untracked[:8]) + (" …" if len(untracked) > 8 else "")
            )  # fmt: skip

    files, additions, deletions = diff_stats(root, diff_args)
    if files == 0:
        emit({"status": "empty", "message": f"Nothing differs from {base_ref} ({merge_base[:10]})."})
        return

    if reviewers is None:
        address = git_out(root, "remote", "get-url", remote) if remote else None
        reviewers, problem = saved_reviewers(config, repo_slug or project_name(address))
        warnings += [problem] if problem else []

    # --- run directory -----------------------------------------------------------------------
    slug = f"pr-{pr['number']}" if pr else "local-" + re.sub(r"[^A-Za-z0-9._-]+", "-", branch)[:40]
    runs = Path(root) / RUNS_DIRNAME
    while True:
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        run_dir = runs / f"{slug}-{stamp}"
        try:
            run_dir.mkdir(parents=True, exist_ok=False)
            break
        except FileExistsError:  # started twice within a second
            time.sleep(0.1)
    # Self-ignoring directory: nothing in it can show up in git status or be committed.
    (runs / ".gitignore").write_text("*\n")
    (runs / ACTIVE_MARKER).write_text(run_dir.name + "\n")

    _, patch, _ = git(root, "diff", "--no-color", "--no-ext-diff", "-M", *diff_args)
    (run_dir / "diff.patch").write_text(patch)
    _, names, _ = git(root, "diff", "--name-status", "-M", *diff_args)
    (run_dir / "files.txt").write_text(names)
    (run_dir / "status-before.txt").write_text("\n".join(dirty) + ("\n" if dirty else ""))
    if pr:
        author = (pr.get("author") or {}).get("login", "unknown")
        (run_dir / "pr.md").write_text(
            f"# PR #{pr['number']}: {pr['title']}\n\nAuthor: {author}\nURL: {pr['url']}\n\n"
            f"{pr.get('body') or '(no description)'}\n"
        )

    known_file = run_dir / "known.md"
    if known is not None:
        # A copy: the reviewers find everything in one place, also when the earlier run is removed.
        known_file.write_text(known)

    diff_cmd = "git diff -M " + " ".join(diff_args)
    context = {
        "status": "ready",
        "mode": mode,
        "run_id": run_dir.name,
        "run_dir": str(run_dir),
        "repo_root": root,
        "repo": repo_slug,
        "branch": branch,
        "head": head,
        "base_ref": base_ref,
        "merge_base": merge_base,
        "diff_cmd": diff_cmd,
        "pr": {k: pr[k] for k in ("number", "title", "url", "baseRefName", "headRefName",
                                  "headRefOid", "isDraft", "state", "isCrossRepository")
               if k in pr} if pr else None,
        "diff": {"files": files, "additions": additions, "deletions": deletions,
                 "patch_lines": patch.count("\n")},
        "workers": reviewers,
        "known": str(known_file) if known is not None else None,
        "warnings": warnings,
        # The chat this review runs in, so the viewer app can show its state and lead back to it.
        "orca_session": os.environ.get("ORCA_AGENT_SESSION_ID"),
    }  # fmt: skip
    write_json(run_dir / "context.json", context)
    context["viewer"] = show(run_dir)
    emit({**context, "next": f"python3 {Path(__file__).parent / 'start_workers.py'} {run_dir}"})


if __name__ == "__main__":
    main()
