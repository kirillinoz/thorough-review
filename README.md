# Thorough Review

A multi-agent pull request review for [Orca](https://github.com/stablyai/orca). Claude and Codex
look for bugs independently, every finding is reproduced on your machine, and you get a
who-found-what matrix plus PR comments ready to post.

It runs on the Claude Code and Codex accounts that Orca is already signed in to. It is a Claude
Code skill (the review itself) plus an optional Orca plugin (a **Review PR** button). Codex or
Antigravity can [run the review](#another-main-agent-than-claude) instead of Claude.

```text
| ID | Finding                               | Severity | Location         | Claude analysis | Codex analysis | Reproduced |
|----|---------------------------------------|----------|------------------|-----------------|----------------|------------|
| F1 | outOfStock returns before lookups end | high     | `src/stock.ts:9` | ✅ C1           | ✅ X1          | ✅ yes     |
| F2 | applyCoupon returns fractional cents  | medium   | `src/cart.ts:13` | ✅ C2           | —              | ✅ yes     |
| F3 | cartTotal counts qty 0 as 1           | medium   | `src/cart.ts:5`  | —               | ✅ X2          | 🚫 refuted |
```

## How it works

1. **Start** with `/thorough-review [PR number or URL]` in a Claude chat in Orca, or press
   **Review PR**.
2. The **main agent** (Claude Opus 5.6, xhigh) gives the same task to two reviewers: a **Claude
   worker** (Opus 5.6, xhigh) and a **Codex worker** (GPT-6.2-Sol, xhigh). Each reads the code
   and looks for bugs without seeing the other's work. You can add more reviewers in
   `config.json`.
3. The main agent **merges** the reports. Findings with the same root cause become one row, and
   each row records which reviewer reported it.
4. The main agent **reproduces** every row on this machine with unit tests, scripts, local
   services, a local dev server or end-to-end tests. Nothing remote is touched. It starts with
   the first report while slower reviewers are still working. When many rows are left (6 or
   more by default), **repro workers** take groups of them in parallel, each in a throwaway
   workspace.
5. The result is a **matrix**: finding × (Claude analysis, Codex analysis, reproduced). Each
   finding says why it has its severity. When reproduction shows a bug is worse or milder than
   the reviewers rated it, the matrix marks it ↑ or ↓ and the finding says what changed.
   It also says whether this PR caused the bug or only shows an older one, and whether the fix is
   small. From that the agent suggests what to post, and suggests less with each round of fixes: see
   [which findings to recommend](skill/thorough-review/SKILL.md#which-findings-to-recommend).
6. Each finding gets a **draft PR comment** with the line it pins to, the problem, how it was
   reproduced and a suggested fix. Nothing is posted until you say which ones ("post F2 and
   F5", "post all"). Posted comments don't name Claude or Codex or show the review's
   F-numbers, and the summary counts only what you chose to post.

## Requirements

- [Orca](https://github.com/stablyai/orca) 1.4.248 or newer, with the `claude` (Claude Code) and
  `codex` agents signed in. The default models are `claude-opus-5-6` and `gpt-6.2-sol`. If your
  plans don't include them, change them under [Configuration](#configuration).
- The [GitHub CLI](https://cli.github.com) (`gh`), signed in, for reviewing and commenting on
  pull requests.
- Python 3.9 or newer (standard library only), `git` and `rsync`.

It has been tested on macOS.

## Install

```sh
git clone https://github.com/kirillinoz/thorough-review.git
cd thorough-review
./install.sh
```

`install.sh` copies the two skills, `thorough-review` and `thorough-review-repro`, to
`~/.claude/skills/` (or `$CLAUDE_CONFIG_DIR/skills/`). Install them there, not into a project's
`.claude/skills/`, because the local-only guard hook runs from that path.

The **Review PR** button is optional:

```sh
orca plugin install "$(pwd)/plugin"
```

Orca lists the access the plugin asks for (read the workspace, send to a terminal, its own
settings) and prints the command to approve it with `--approve <fingerprint>`.

To update, run `git pull && ./install.sh`. If the plugin changed, install it again the same way.

To uninstall:

```sh
rm -rf ~/.claude/skills/thorough-review ~/.claude/skills/thorough-review-repro
orca plugin uninstall local.thorough-review   # if you installed the plugin
```

## Use

| You want to review | Do this |
| --- | --- |
| The PR checked out in this workspace | `/thorough-review`, or press **Review PR** in the status bar |
| A PR by number or URL | `/thorough-review 1234`, or type it in the **Thorough Review** panel |
| A branch that has no PR yet | `/thorough-review --base main` |
| A PR with only one of the reviewers | `/thorough-review 1234 --reviewers codex` |
| The same change once more, to find what is missing | `/thorough-review 1234 --known <file>` |

A PR that is checked out in another workspace is reviewed there: the agent starts a review agent
in that workspace and stops. A PR that isn't checked out anywhere first gets a new workspace,
created from the PR head.

`--known` names a text file with what is known about the change: findings of the first review and
comments, in any form. Each reviewer first looks without it, then reads it, leaves out what it has
and goes on where it has nothing. [Reven](https://github.com/kirillinoz/reven) writes that file for
you. Without the option the reviewers know nothing of an earlier review.

The button always starts Claude, on the model and effort set in Settings → Plugins → Thorough
Review. A typed prompt runs in whichever chat you type it into, so start that chat on Opus 5.6
xhigh if you want the same setup.

### Another main agent than Claude

The main agent and the repro workers run the code under review, so they need the local-only guard.
Claude Code gets it from the skill. Codex and Antigravity need it in their own settings:

```sh
python3 ~/.claude/skills/thorough-review/scripts/guard_hook.py add codex        # or antigravity
```

This adds one `PreToolUse` hook to `~/.codex/hooks.json` or `~/.gemini/config/hooks.json`. Outside
a review it does nothing. **Codex skips a new hook without saying so until you trust it**: start
`codex` once, type `/hooks` and trust the one that runs `guard_local_only.py`. `status` in place of
`add` says whether the hook is there, `remove` takes it out again.

Then set `agent`, `model` and `effort` of `main` in `config.json`, and of `repro_workers` when they
should not be Claude either, and start the review in an Orca workspace:

```sh
python3 ~/.claude/skills/thorough-review/scripts/start_review.py 1234   # or --base main
```

A review never runs without the guard. The guard leaves a mark each time it sees a review start,
and `prepare.py` stops when that mark is missing, for Claude as well. OpenCode can review, but not
be the main agent yet, because the guard has no hook for it.

The guard has been tried in both agents, but no whole review has been run with them yet.

### Posting

Tell the agent which findings to post ("post F2 and F5", "post all", "post the rest"). It runs
`post.py`, which builds one GitHub review in a fixed format, posts it against the reviewed
commit and records what was posted, so nothing goes out twice. Say "show me first" to get a
`--dry-run` preview of exactly what would be posted. To post by hand:

```sh
python3 ~/.claude/skills/thorough-review/scripts/post.py .thorough-review/<run> F2 F5 --dry-run
```

The matrix of who found what stays in the chat and in `report.md`. It is for you, not the PR
author.

### The desktop app

With [Reven](https://github.com/kirillinoz/reven), a desktop app for macOS, installed, every
review also opens there: a map of where the change sits, its steps in pseudo-code next to
the exact diff, and the drafts on the lines where GitHub will show them, to edit, add to and
post. Whether it opens by itself is one of the app's settings; `TR_VIEWER=off` keeps the skill
from starting it. Without the app nothing changes.

## Before you run it

- **Reproducing a finding runs the PR's code on your machine**: its tests, scripts, dev server.
  It is the same as checking out the PR and running its tests yourself. Only review PRs whose
  code you would run.
- **Nothing leaves the machine during a review.** The skill's rules allow local tests,
  scripts, servers, containers and databases only. A finding that would need anything remote is
  recorded as `not attempted`.
- A `PreToolUse` hook (`scripts/guard_local_only.py`) refuses shell commands that reach beyond
  the machine while a review runs: `git push`, `gh` writes, deploy and cloud CLIs, `ssh`,
  database clients and HTTP writes aimed at non-local hosts. It catches slips. It is not a
  sandbox. A review does not start in an agent where the hook does not run.
- The analysis workers only read. Their task forbids running project code, editing files and
  posting.
- Repro workers follow the `thorough-review-repro` skill, with the same guard for their whole
  session. Each works in a fresh checkout and starts no servers, containers or databases. Rows
  that need one stay with the main agent.
- Posting only happens when you ask, through `post.py`, as your `gh` account.
- A review runs at least three agents at xhigh effort, so a large PR uses a noticeable share of
  your plan limits.

## What you get

In the chat you get the matrix, one section per finding and the comment drafts. On disk they
are in `<workspace>/.thorough-review/<run>/`. The folder ignores itself, so it never shows up in
`git status`.

| File | Content |
| --- | --- |
| `report.md` | The full report, as shown in the chat |
| `review.json` | The merged matrix with verdicts and evidence |
| `findings-claude.json`, `findings-codex.json` | Each reviewer's raw findings |
| `setup.md` | How the main agent found the project installs and runs its tests |
| `repro-workers.json`, `repro-r*.json` | Repro workers: their groups and raw verdicts (when used) |
| `comments.json` | What "post all" would send (PR reviews only) |
| `post-*.json` | Each review that was actually posted |
| `diff.patch`, `context.json` | What was reviewed |

## Statistics

Every posted comment and review carries a hidden HTML comment. It holds who found the finding,
its severity and verdict, and, once per review, the whole matrix (posted and unposted rows, but
no finding text) with each reviewer's model. Because the data lives on GitHub, the statistics
survive after the session and the workspace are gone:

```sh
python3 ~/.claude/skills/thorough-review/scripts/stats.py --repo owner/repo --since 2026-01-01
python3 ~/.claude/skills/thorough-review/scripts/stats.py --local ~/orca/workspaces/my-app/*   # unposted runs still on disk
```

```text
| Reviewer | Model                     | Runs | Found | Critical | High | Medium | Low | Reproduced | Refuted | Only it | Caught of confirmed |
| codex    | `gpt-6.2-sol (xhigh)`     | 4    | 21    | 1        | 6    | 8      | 6   | 15 (71%)   | 2 (10%) | 9       | 15 of 19 (79%)      |
| claude   | `claude-opus-5-5 (xhigh)` | 4    | 14    | 1        | 5    | 5      | 3   | 11 (79%)   | 1 (7%)  | 4       | 11 of 19 (58%)      |
```

`stats.py` only reads from GitHub: your reviews on PRs updated since `--since` (one year by
default). It groups by reviewer and model, so changing a model shows up as a new row. `--json`
gives the raw rows. Hidden doesn't mean private, though. Anyone can read the markers through the
API or a quote reply, which is why they never hold the text of findings you chose not to post.

## Configuration

- `skill/thorough-review/config.json` sets the reviewers under `workers`. Add, remove or change
  them there; each needs its own `key` and `id_prefix`. The same agent can be there twice, for two
  views that do not know of each other. A model that carries its effort in its
  id takes `"effort": null`, because Orca refuses a separate effort for it. `main` in the same
  file is the agent that a handoff and `start_review.py` start: `claude`, `codex` or
  `antigravity`. Run `./install.sh` again after editing, or edit the installed copy
  in `~/.claude/skills/thorough-review/`.
- `~/.claude/skills/thorough-review/projects.json` says which of these reviewers look at a project,
  by its name on GitHub: `{"owner/repo": ["codex"]}`. A project that is not in it gets all of them, and
  `--reviewers` goes before it. [Reven](https://github.com/kirillinoz/reven) writes this file for
  you; `install.sh` leaves it alone.
- `repro_workers` in the same file sets `min_rows` (rows left before repro workers start,
  default 6), `max_workers` (default 3), and their agent, model and effort. What is left out is
  the same as for `main`.
- To change settings on one machine without editing the file, use environment variables:
  `TR_<KEY>_MODEL` and `TR_<KEY>_EFFORT` for each reviewer (for example `TR_CODEX_MODEL`),
  `TR_MAIN_MODEL`, `TR_MAIN_EFFORT`, `TR_REPRO_MODEL`, `TR_REPRO_EFFORT`, `TR_REPRO_MIN_ROWS` and
  `TR_REPRO_MAX_WORKERS`.
- The button's main agent is set in Settings → Plugins → Thorough Review.

## Repository layout

```text
skill/thorough-review/
  SKILL.md                    the main agent's instructions, phase by phase
  worker-spec.md              the task every analysis worker gets
  known-spec.md               what they are told when the change was reviewed before
  repro-spec.md               the task a repro worker gets (its rows and setup notes)
  config.json                 models, efforts, repro-worker settings
  scripts/start_review.py     starts a review with the main agent from config.json
  scripts/prepare.py          resolves the PR or branch, writes the run folder, or hands off
  scripts/start_workers.py    starts all analysis workers at once
  scripts/repro_workers.py    plans, starts, collects and cleans up repro workers
  scripts/render.py           status, matrix checks, report, the PR comment format
  scripts/post.py             posts chosen findings as one GitHub review and records them
  scripts/viewer.py           tells the desktop app about a new run, when it is installed
  scripts/stats.py            per-reviewer statistics from posted reviews and local run folders
  scripts/guard_local_only.py the local-only hook
  scripts/guard_hook.py       adds that hook to Codex or Antigravity
  scripts/repro_guard.py      turns it on for a repro worker that is not Claude
  tests/
skill/thorough-review-repro/
  SKILL.md                    what a repro worker does; registers the local-only guard for Claude
plugin/                       the Orca plugin: status bar button, palette command, panel
install.sh                    copies the skills to ~/.claude/skills/
```

## Development

```sh
python3 -m unittest discover -s skill/thorough-review/tests
cd plugin
orca plugin types .      # TypeScript typings for your editor, in plugin/.orca/ (not committed)
orca plugin validate . && orca plugin test . && orca plugin check .
```

## License

[MIT](LICENSE). Not affiliated with Orca, Anthropic or OpenAI.
