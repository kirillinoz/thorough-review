#!/usr/bin/env python3
"""Parallel reproduction for /thorough-review (Phase 4, for reviews with many rows left).

Usage:
  repro_workers.py plan <run_dir>      the groups it would start, or why reproducing alone is better
  repro_workers.py start <run_dir>     start one repro worker per group
  repro_workers.py collect <run_dir>   merge the verdicts that have arrived into review.json
  repro_workers.py cleanup <run_dir>   release finished workers and remove their workspaces

Rows still `pending` are grouped so that rows on the same file (or with the same `repro_group`)
go to the same worker; rows marked `needs_services` or handed back stay with the main agent.
Each worker gets an Orca workspace of its own: a fresh checkout of the reviewed commit, nested
under this one, so temporary tests and test runs cannot collide. A Claude worker loads the
`thorough-review-repro` skill, which carries the local-only guard; any other worker reads the same
file and starts with `repro_guard.py`, which makes sure that the guard runs.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    SKILL_DIR,
    effort_flags,
    emit,
    git_out,
    load_config,
    orca_cli,
    read_json,
    sh,
    write_json,
)

STATE_FILE = "repro-workers.json"
OUTPUT_REL = ".thorough-review/repro.json"
VERDICTS = {"yes", "no", "refuted", "not-attempted"}
SETTLED = {"succeeded", "failed", "cancelled", "stopped", "abandoned"}
START_TIMEOUT_S = 900  # a new workspace may run the project's setup before the agent is ready


def natural(text):
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", str(text))]


def fail(message):
    emit({"status": "error", "message": message})
    sys.exit(1)


# --- planning ----------------------------------------------------------------------------------


def candidate_rows(review):
    return [
        row for row in review.get("findings") or []
        if row.get("reproduced", "pending") == "pending"
        and not row.get("needs_services") and not row.get("handback_reason")
    ]  # fmt: skip


def plan_groups(rows, max_workers):
    """Row ids per worker. Rows on one file (or one repro_group) are never split up."""
    clusters = {}
    for row in rows:
        key = row.get("repro_group") or row.get("file") or f"#{row['id']}"
        clusters.setdefault(str(key), []).append(row["id"])
    bins = [[] for _ in range(min(max_workers, len(clusters)))]
    for ids in sorted(clusters.values(), key=lambda ids: (-len(ids), natural(ids[0]))):
        min(bins, key=len).extend(ids)
    return sorted((sorted(b, key=natural) for b in bins if b), key=lambda b: natural(b[0]))


def decide(review, settings):
    """(groups, None) when parallel workers pay off, else (None, why not)."""
    rows = candidate_rows(review)
    if len(rows) < settings["min_rows"]:
        return None, (f"{len(rows)} rows can go to workers, fewer than min_rows "
                      f"({settings['min_rows']}): reproduce them yourself.")  # fmt: skip
    groups = plan_groups(rows, settings["max_workers"])
    if len(groups) < 2:
        return None, "All those rows touch one file, so one agent is as fast: reproduce them yourself."
    return groups, None


def row_brief(row, run_dir, workers):
    """What a repro worker needs about one row: the merged row and each reviewer's own report."""
    reports = []
    for worker in workers:
        path = run_dir / f"findings-{worker['key']}.json"
        if not path.exists():
            continue
        by_id = {str(f.get("id")): f for f in read_json(path).get("findings", [])}
        for fid in (row.get("found_by") or {}).get(worker["key"]) or []:
            found = by_id.get(fid) or {}
            fields = ("description", "failure_scenario", "repro_hint")
            reports.append({k: found[k] for k in fields if found.get(k)})
    brief = {k: row[k] for k in ("id", "title", "severity", "file", "line", "end_line", "problem")
             if row.get(k) not in (None, "")}  # fmt: skip
    brief["reviewer_reports"] = [r for r in reports if r]
    return brief


def first_action(agent):
    """How a worker gets its procedure and its guard. Only Claude Code loads skills with hooks."""
    if agent == "claude":
        return ("load the `thorough-review-repro` skill with the Skill tool, then follow it.\n"
                "It holds the procedure and turns on a guard that keeps this session's commands "
                "on this machine.")  # fmt: skip
    return (f"run `python3 {SKILL_DIR}/scripts/repro_guard.py` in this workspace. It turns on a "
            "guard\nthat keeps this session's commands on this machine, or says that the guard "
            "is missing and what\nto do then. After that read "
            f"`{SKILL_DIR.with_name('thorough-review-repro')}/SKILL.md` in full and\nfollow it.")  # fmt: skip


def target_line(context):
    pr = context.get("pr")
    if pr:
        return f"pull request #{pr['number']} \"{pr['title']}\" ({pr['url']})"
    return f"branch `{context['branch']}` against `{context['base_ref']}`"


# --- commands ----------------------------------------------------------------------------------


def cmd_plan(run_dir, context, review, config):
    groups, reason = decide(review, config["repro_workers"])
    movable = {r["id"] for r in candidate_rows(review)}
    keep = [r["id"] for r in review.get("findings") or []
            if r.get("reproduced", "pending") == "pending" and r["id"] not in movable]  # fmt: skip
    emit({"status": "parallel" if groups else "alone", "message": reason,
          "groups": {f"r{n}": ids for n, ids in enumerate(groups or [], 1)},
          "stays_with_main": keep})  # fmt: skip


def cmd_start(run_dir, context, review, config):
    if (run_dir / STATE_FILE).exists():
        fail(f"Repro workers were already started for this run ({STATE_FILE}). Use collect.")
    setup = run_dir / "setup.md"
    if not setup.exists() or not setup.read_text().strip():
        fail("Write setup.md in the run folder first (how this project installs and runs its "
             "tests): every repro worker gets it.")  # fmt: skip
    settings = config["repro_workers"]
    groups, reason = decide(review, settings)
    if not groups:
        emit({"status": "alone", "message": reason})
        return
    cli = orca_cli()
    if not cli:
        fail("The orca CLI is not on PATH.")

    rows = {r["id"]: r for r in review["findings"]}
    template = (SKILL_DIR / "repro-spec.md").read_text()
    starts = []
    for number, ids in enumerate(groups, 1):
        name = f"r{number}"
        briefs = [row_brief(rows[i], run_dir, context["workers"]) for i in ids]
        spec = template
        for key, value in {
            "ROW_IDS": ", ".join(ids), "GROUP": name, "HEAD": context["head"],
            "TARGET": target_line(context), "SETUP": setup.read_text().strip(),
            "ROWS_JSON": json.dumps(briefs, indent=2, ensure_ascii=False),
            "FIRST_ACTION": first_action(settings["agent"]),
        }.items():  # fmt: skip
            spec = spec.replace("{{" + key + "}}", value)
        spec_file = run_dir / f"repro-{name}.spec.md"
        spec_file.write_text(spec)
        argv = [
            cli, "orchestration", "worker-start", "--environment", "local",
            "--spec-file", str(spec_file), "--worktree", "new-child",
            "--name", f"{context['run_id']}-{name}", "--base-branch", context["head"],
            "--display-name", f"Repro {', '.join(ids)}",
            "--comment", f"thorough-review {context['run_id']}: reproduction worker, "
                         "removed when the review ends",
            "--agent", settings["agent"], "--model", settings["model"],
            *effort_flags(settings), "--task-title", f"Reproduce {', '.join(ids)}", "--json",
        ]  # fmt: skip
        proc = subprocess.Popen(argv, cwd=context["repo_root"], stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)  # fmt: skip
        starts.append((name, ids, proc))

    state = {"head": context["head"], "groups": []}
    for name, ids, proc in starts:
        try:
            out, err = proc.communicate(timeout=START_TIMEOUT_S)
            code = proc.returncode
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
            code = 124
        (run_dir / f"repro-{name}.receipt.json").write_text(
            out if out.strip() else json.dumps({"exit": code, "stderr": err}))
        try:
            parsed = json.loads(out)
        except json.JSONDecodeError:
            parsed = {}
        result = parsed.get("result") or {}
        workspace = str(result.get("workspace") or "")
        ok = code == 0 and parsed.get("ok") is not False and "::" in workspace
        state["groups"].append({
            "name": name, "rows": ids, "state": "started" if ok else "failed",
            "dispatch_id": result.get("dispatchId"),
            "worktree": workspace.split("::", 1)[1] if "::" in workspace else None,
            "error": None if ok else ((parsed.get("error") or {}).get("message") or err.strip()
                                      or f"worker-start exited {code}"),
        })  # fmt: skip
    write_json(run_dir / STATE_FILE, state)
    failed = [g for g in state["groups"] if g["state"] == "failed"]
    emit({
        "status": "started" if not failed else "check",
        "groups": state["groups"],
        "next": "Reproduce the rows that stay with you (needs_services, handed back) now, then "
                "end your turn; Orca wakes you as each repro worker reports. Run collect then."
                + ("" if not failed else " Groups that failed to start: reproduce their rows "
                   "yourself; read their receipt before anything else and never start them "
                   "again blindly."),
    })  # fmt: skip


def cmd_collect(run_dir, context, review, config):
    state_path = run_dir / STATE_FILE
    if not state_path.exists():
        fail("No repro workers were started for this run.")
    state = read_json(state_path)
    rows = {r["id"]: r for r in review["findings"]}
    summary = {"collected": [], "waiting": [], "problems": [], "handed_back": [], "new_findings": []}
    for group in state["groups"]:
        if group["state"] != "started":
            continue
        output = Path(group["worktree"] or "/nonexistent") / OUTPUT_REL
        if not output.exists():
            summary["waiting"].append(group["name"])
            continue
        try:
            data = read_json(output)
        except ValueError as error:
            summary["problems"].append(f"{group['name']}: repro.json is not valid JSON ({error})")
            continue
        shutil.copyfile(output, run_dir / f"repro-{group['name']}.json")
        answered = set()
        for result in data.get("results") or []:
            rid = str(result.get("id"))
            if rid not in group["rows"]:
                summary["problems"].append(f"{group['name']}: {rid} is not one of its rows")
                continue
            answered.add(rid)
            row = rows[rid]
            if row.get("reproduced", "pending") != "pending":
                continue  # you already settled it
            verdict = result.get("reproduced")
            evidence = str(result.get("evidence") or "").strip()
            if verdict == "handback":
                row["handback_reason"] = str(result.get("handback_reason") or evidence or
                                             "handed back without a reason")  # fmt: skip
                summary["handed_back"].append(rid)
            elif verdict in VERDICTS and evidence:
                row["reproduced"], row["evidence"], row["reproduced_by"] = verdict, evidence, group["name"]
                if str(result.get("repro") or "").strip():
                    row["repro"] = result["repro"].strip()
                if str(result.get("notes") or "").strip():
                    row["repro_notes"] = result["notes"].strip()
            else:
                summary["problems"].append(f"{rid}: no valid verdict with evidence from {group['name']}")
        for rid in group["rows"]:
            if rid not in answered:
                summary["problems"].append(f"{rid}: {group['name']} returned no result for it")
        for found in data.get("new_findings") or []:
            summary["new_findings"].append({"from": group["name"], **found})
        group["state"] = "collected"
        summary["collected"].append(group["name"])
    write_json(run_dir / "review.json", review)
    write_json(state_path, state)
    pending = [r["id"] for r in review["findings"] if r.get("reproduced", "pending") == "pending"]
    if summary["waiting"]:
        step = (f"Still running: {', '.join(summary['waiting'])}. End your turn; Orca wakes you "
                "when the next one reports.")  # fmt: skip
    else:
        step = ("All repro workers are in. Check each verdict against its evidence, reproduce "
                "the rows still pending yourself (handed back, problems), add new findings as "
                "rows, then run cleanup.")  # fmt: skip
    emit({"status": "waiting" if summary["waiting"] else "done", **summary,
          "pending_rows": pending, "next": step})  # fmt: skip


def cmd_cleanup(run_dir, context, review, config):
    state_path = run_dir / STATE_FILE
    if not state_path.exists():
        emit({"status": "nothing", "message": "No repro workers were started for this run."})
        return
    state = read_json(state_path)
    cli = orca_cli() or "orca"
    head = state["head"]
    report = []
    for group in state["groups"]:
        if group["state"] == "cleaned":
            continue
        if group["state"] == "started":
            report.append(f"{group['name']}: not collected yet; run collect first (kept)")
            continue
        if group.get("dispatch_id"):
            code, out, _ = sh([cli, "orchestration", "worker-show", "--dispatch",
                               group["dispatch_id"], "--json"], timeout=30)  # fmt: skip
            worker_state = ((json.loads(out).get("result") or {}).get("state")
                            if code == 0 and out.strip().startswith("{") else None)  # fmt: skip
            if worker_state and worker_state not in SETTLED:
                report.append(f"{group['name']}: worker is still {worker_state} (kept)")
                continue
            sh([cli, "orchestration", "worker-release", "--dispatch", group["dispatch_id"],
                "--json"], timeout=60)  # fmt: skip
        tree = Path(group.get("worktree") or "/nonexistent")
        if tree.exists():
            ahead = git_out(str(tree), "rev-list", "--count", f"{head}..HEAD")
            if ahead and ahead != "0":
                report.append(f"{group['name']}: {tree} has {ahead} commit(s) on top of the "
                              "reviewed head; left in place for you to look at")  # fmt: skip
                continue
            branch = git_out(str(tree), "rev-parse", "--abbrev-ref", "HEAD")
            code, _, err = sh([cli, "worktree", "rm", "--worktree", f"path:{tree}", "--force",
                               "--json"], timeout=120)  # fmt: skip
            if code != 0:
                report.append(f"{group['name']}: could not remove {tree}: {err.strip()[:200]}")
                continue
            if branch and branch != "HEAD" and git_out(context["repo_root"], "rev-parse",
                                                       f"refs/heads/{branch}") == head:
                sh(["git", "branch", "-D", branch], cwd=context["repo_root"])  # fmt: skip
        group["state"] = "cleaned"
        report.append(f"{group['name']}: workspace removed")
    write_json(state_path, state)
    emit({"status": "done" if all(g["state"] == "cleaned" for g in state["groups"]) else "partial",
          "report": report})  # fmt: skip


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["plan", "start", "collect", "cleanup"])
    parser.add_argument("run_dir")
    args = parser.parse_args()
    run_dir = Path(args.run_dir).resolve()
    context = read_json(run_dir / "context.json")
    review_path = run_dir / "review.json"
    if not review_path.exists():
        fail("review.json does not exist yet.")
    review = read_json(review_path)
    config = load_config()
    {"plan": cmd_plan, "start": cmd_start, "collect": cmd_collect, "cleanup": cmd_cleanup}[
        args.command
    ](run_dir, context, review, config)


if __name__ == "__main__":
    main()
