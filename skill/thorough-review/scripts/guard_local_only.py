#!/usr/bin/env python3
"""PreToolUse guard for /thorough-review: while a review is running, refuse shell commands that
leave this machine (posting to the pull request, pushing, deploying, remote hosts and databases).

In Claude Code the skill's frontmatter registers it for the Bash calls of the main review agent.
In Codex and Antigravity `guard_hook.py` adds it to the agent's own hooks. It reads the hook JSON
on stdin and answers with a deny decision, or stays silent to let the normal permission flow
decide. It is active only while <repo>/.thorough-review/ACTIVE exists, which prepare.py writes
and `render.py --final` removes, so it never outlives the review. In the workspace of a repro
worker that is not Claude, REPRO does the same; `repro_guard.py` writes it.

With --always it is active whatever the marker says: the thorough-review-repro skill registers
it that way, because a repro worker's session exists only for the review.

An agent can skip a hook without a word: Codex does until the user has trusted it. So the guard
leaves a mark when it sees a script start that needs it, and that script refuses to go on without
one (`guard_ran` in common.py).

This is a seat belt against a slip, not a sandbox: a command can be written to get past it.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import ACTIVE_MARKER, REPRO_MARKER, RUNS_DIRNAME, leave_guard_mark  # noqa: E402

# The scripts that check for the guard, by their place in the skill: other projects have a
# prepare.py too.
NEEDS_GUARD = re.compile(r"thorough-review[^;&|\n]*/(prepare|repro_guard)\.py\b")

LOCAL_HOSTS = re.compile(
    r"^(localhost|127(\.\d+){3}|0\.0\.0\.0|\[?::1\]?|host\.docker\.internal|[a-z0-9_-]+)$", re.I
)
URL = re.compile(r"\b[a-z][a-z0-9+.-]*://(?:[^/\s:@'\"]+(?::[^/\s@'\"]*)?@)?(\[[^\]]+\]|[^/\s:'\"?#]+)", re.I)

# (pattern, what it is). Matched against each command segment (split on ; && || |).
RULES = [
    (r"\bgit\b(?:\s+-\S+(?:\s+\S+)?)*\s+push\b", "git push"),
    (r"\bgh\s+pr\s+(comment|review|merge|close|reopen|edit|ready|create|lock|unlock)\b",
     "writing to a pull request"),
    (r"\bgh\s+issue\s+(comment|create|close|reopen|edit|delete|lock|unlock|transfer|pin)\b",
     "writing to an issue"),
    (r"\bgh\s+(release|gist)\s+(create|edit|delete|upload)\b", "publishing with gh"),
    (r"\bgh\s+workflow\s+(run|enable|disable)\b|\bgh\s+run\s+(rerun|cancel|delete)\b",
     "triggering CI"),
    (r"\bgh\s+repo\s+(create|delete|edit|fork|rename|archive|sync)\b", "changing a repository"),
    (r"\bgh\s+(secret|variable)\s+(set|delete|remove)\b", "changing repository secrets"),
    (r"\b(npm|pnpm|yarn|bun)\s+(npm\s+)?publish\b|\btwine\s+upload\b|\bcargo\s+publish\b|"
     r"\bgem\s+push\b|\bdocker\s+(push|login)\b|\bdocker\s+buildx\s+build\b.*--push\b",
     "publishing a package or image"),
    (r"\bterraform\s+(apply|destroy|import)\b|\bpulumi\s+(up|destroy)\b|\bcdk\s+deploy\b|"
     r"\bsam\s+deploy\b|\b(serverless|sls)\s+deploy\b", "changing infrastructure"),
    (r"\b(vercel|netlify|firebase|wrangler|railway|flyctl|fly|heroku|render)\s+"
     r"(deploy|publish|up|release|promote|--prod)\b|\bvercel\s+--prod\b", "deploying"),
    (r"(^|\s)(ssh|scp|sftp)\s", "connecting to a remote host"),
    (r"\borca\s+(slack\s+(post|react)|gmail|calendar|drive|docs|sheets|bot\s+reply|linear|jira)\b",
     "sending through an Orca connector"),
]  # fmt: skip
CLOUD_CLI = re.compile(r"(^|\s)(aws|gcloud|gsutil|az|doctl)\s")
KUBE_WRITE = re.compile(
    r"\b(kubectl|helm)\s+(?:\S+\s+)*?(apply|delete|patch|scale|rollout|exec|edit|create|replace|"
    r"set|drain|cordon|install|upgrade|uninstall|rollback)\b"
)
LOCAL_KUBE = re.compile(r"--(kube-)?context[= ]\s*(kind-|minikube|docker-desktop|k3d-|orbstack)")
DB_CLIENT = re.compile(r"(^|\s)(psql|pg_dump|pg_restore|mysql|mysqldump|mongosh|mongo|redis-cli|"
                       r"prisma|drizzle-kit|alembic|sqlcmd|clickhouse-client)\s")  # fmt: skip
HTTP_CLIENT = re.compile(r"(^|\s)(curl|wget|http|https|xh)\s")
HTTP_WRITE = re.compile(
    r"(-X|--request|--method)[= ]\s*['\"]?(POST|PUT|PATCH|DELETE)\b|"
    r"\s(-d|--data\S*|-F|--form\S*|-T|--upload-file|--json|--post-data\S*|--body-data\S*)[= ]|"
    r"(^|\s)(http|https|xh)\s+(POST|PUT|PATCH|DELETE)\b",
    re.I,
)
GH_API = re.compile(r"\bgh\s+api\b")
GH_API_WRITE = re.compile(
    r"(-X|--method)[= ]\s*['\"]?(POST|PUT|PATCH|DELETE)\b|\s(-f|-F|--field|--raw-field|--input)[= ]",
    re.I,
)
GH_API_READ = re.compile(r"(-X|--method)[= ]\s*['\"]?GET\b", re.I)


def remote_hosts(text):
    hosts = []
    for match in URL.finditer(text):
        host = match.group(1)
        if not LOCAL_HOSTS.match(host):
            hosts.append(host)
    return hosts


def violation(command):
    """Why this command leaves the machine, or None."""
    for segment in re.split(r"\s*(?:;|&&|\|\||\||\n)\s*", command):
        if not segment.strip():
            continue
        for pattern, label in RULES:
            if re.search(pattern, segment):
                return label
        if GH_API.search(segment) and GH_API_WRITE.search(segment) and not GH_API_READ.search(segment):
            return "a GitHub API write"
        if CLOUD_CLI.search(segment) and not re.search(r"--endpoint-url[= ]\S*(localhost|127\.0\.0\.1)", segment):
            return "a cloud provider CLI"
        if KUBE_WRITE.search(segment) and not LOCAL_KUBE.search(segment):
            return "changing a Kubernetes cluster that is not marked local"
        if DB_CLIENT.search(segment):
            hosts = remote_hosts(segment)
            host_flag = re.search(r"\s(-h|--host)[= ]\s*['\"]?([^\s'\"]+)", segment)
            if host_flag and not LOCAL_HOSTS.match(host_flag.group(2)):
                hosts.append(host_flag.group(2))
            if hosts:
                return f"a database client pointed at {hosts[0]}"
        if HTTP_CLIENT.search(segment) and HTTP_WRITE.search(segment):
            hosts = remote_hosts(segment)
            if hosts:
                return f"an HTTP write to {hosts[0]}"
    return None


def review_active(cwd):
    try:
        top = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], cwd=cwd or None, capture_output=True,
            text=True, timeout=5, check=False,
        ).stdout.strip()  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return False
    runs = Path(top) / RUNS_DIRNAME
    return bool(top) and any((runs / name).exists() for name in (ACTIVE_MARKER, REPRO_MARKER))


def read_event(event):
    """(command, folder, how to refuse) of a shell call, or None for anything else.

    Claude Code and Codex send the same JSON; Antigravity has its own.
    """
    call = event.get("toolCall")
    if isinstance(call, dict):
        if call.get("name") != "run_command":
            return None
        command = (call.get("args") or {}).get("CommandLine")
        folder = event.get("cwd") or (event.get("workspacePaths") or [None])[0]
        return str(command or ""), folder, lambda why: {"decision": "deny", "reason": why}
    if event.get("tool_name") != "Bash":
        return None
    command = (event.get("tool_input") or {}).get("command")
    return str(command or ""), event.get("cwd"), lambda why: {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": why,
        }
    }  # fmt: skip


def main():
    try:
        event = json.load(sys.stdin)
    except ValueError:
        return
    call = read_event(event) if isinstance(event, dict) else None
    if not call or not call[0].strip():
        return
    command, folder, refuse = call
    if NEEDS_GUARD.search(command):
        leave_guard_mark(folder)
    if "--always" not in sys.argv[1:] and not review_active(folder):
        return
    reason = violation(command)
    if not reason:
        return
    print(json.dumps(refuse(
        f"thorough-review local-only guard: refused ({reason}). A review reproduces bugs "
        "on this machine only and posts nothing. If the bug needs this to be shown, mark "
        "the finding `not-attempted` with that reason. If the user asked for it, they can "
        "run it themselves; the guard ends with `render.py --final`."
    )))  # fmt: skip


if __name__ == "__main__":
    main()
