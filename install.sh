#!/usr/bin/env bash
# Installs (or updates) the /thorough-review skills for Claude Code on this machine:
#   thorough-review         the main reviewer (/thorough-review)
#   thorough-review-repro   loaded by parallel reproduction workers; carries the local-only guard
# Codex and Antigravity use the same copies when one of them is the main agent (see the README).
# The Orca plugin is installed separately, because Orca asks you to approve its access:
#   orca plugin install "$(pwd)/plugin"
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
skills="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills"

for skill in thorough-review thorough-review-repro; do
  mkdir -p "$skills/$skill"
  # A copy, not a link: this checkout may be an Orca workspace that gets removed later.
  # projects.json is the user's own: who reviews which project.
  rsync -a --delete --exclude '__pycache__' --exclude 'tests' --exclude 'projects.json' "$here/skill/$skill/" "$skills/$skill/"
done
chmod +x "$skills"/thorough-review/scripts/*.py

echo "Installed /thorough-review and thorough-review-repro to $skills"
echo "Models and repro-worker settings: $skills/thorough-review/config.json"
