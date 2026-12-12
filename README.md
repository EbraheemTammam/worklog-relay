# worklog-relay

Turn the commits you push into progress reports in your issue tracker and your team chat, without writing a status update by hand.

`worklog-relay` is a small command-line tool with two commands:

- **`task-create`** creates an issue from a template with your team's fields (type, category, sprint, reporter, assignee) and a local Git branch for it.
- **`task-report`** finds the new pushed commits on your open issues and asks how far along each one is. It adds the day's work to each issue's **Work Done** section, as the commit messages or as a short plain-language summary written by a coding agent CLI on your machine (Claude Code, Codex, Gemini, Copilot, Cursor, OpenCode or your own), then posts one summary message to a Google Chat space after a delay you choose. A report at 100% moves the issue to Done once the message has been sent.

It works well when an AI agent or a strict commit convention writes your commits, because every commit already says which issue it belongs to.

> **Supported today:** Jira Cloud (issues), Bitbucket Cloud (commit links), Google Chat (messages, optional), Claude Code, Codex, Gemini, Copilot, Cursor or OpenCode CLI (Work Done summaries, optional).
> **Planned:** other trackers such as ClickUp, plus GitHub and GitLab commit links. See [Roadmap](#roadmap).

The tool never stages, commits, pushes, switches branches or starts a time tracker. It only reads your Git history and writes to the tracker and chat you configure.

---

## Contents

- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Installation](#installation)
- [Configuration](#configuration)
- [Commit message convention](#commit-message-convention)
- [Creating a task](#creating-a-task)
- [Reporting progress](#reporting-progress)
- [Command reference](#command-reference)
- [What gets written](#what-gets-written)
- [Scheduling and delivery](#scheduling-and-delivery)
- [Cancel and undo](#cancel-and-undo)
- [Multiple projects](#multiple-projects)
- [Troubleshooting](#troubleshooting)
- [Security](#security)
- [Development](#development)
- [Roadmap](#roadmap)

---

## How it works

```
task-create ──► Jira issue (from template) + local branch  feature/PROJ-123-short-title
                         │
        you or your agent commit:  [PROJ-123][Short title][ADD] Validate input
                         │  git push
task-report prepare ──► finds new pushed commits per open, assigned issue
                         │  asks: "PROJ-123 progress 0–100?"
                         ├─► optional: a coding agent CLI summarizes; you approve
                         ├─► Jira: appends the lines under Work Done, dated
                         └─► queues a Chat message, sent after delay_minutes
                                        │
                     one-time scheduled task ──► task-report deliver
                                        ├─► posts the message to Google Chat
                                        └─► at 100%: moves the issue to Done
```

Each issue has a **reporting boundary**, the last commit already reported. `prepare` reports only commits after it, then moves the boundary forward. Every reported commit is also recorded in a hidden property on the Jira issue, so a commit is never reported twice, even from another machine.

## Requirements

- **Git**, with fetch access to your remote from the same environment the tool runs in.
- **Python 3.9 or newer.** There are no third-party dependencies, except:
  - `tomli` on Python 3.9 and 3.10, to read TOML settings (`python3 -m pip install tomli`).
  - `tzdata` on native Windows, for time zones (`python -m pip install tzdata`).
- **A Jira Cloud account** with an API token.
- **Optional:** a Google Workspace account and a Google Cloud project, if you want Chat messages.
- **Optional:** a coding agent CLI, installed and signed in (Claude Code, Codex, Gemini CLI, GitHub Copilot CLI, Cursor CLI or OpenCode), if you want [plain-language summaries](#6-plain-language-summaries-optional) in Work Done.

Supported platforms: **Linux** (Debian, Ubuntu and others with systemd), **WSL** on Windows, and **native Windows**.

## Installation

Clone the repository anywhere, then run the setup script for your platform. The commands find their own folder, so the location doesn't matter, but keep it fixed while reports are queued: scheduled deliveries run the tool from that path.

### Linux / WSL

```sh
git clone https://github.com/YOU/worklog-relay.git ~/tools/worklog-relay
cd ~/tools/worklog-relay
./install.sh --project my-service
```

`install.sh`:

1. Checks for Git and Python 3.9+, and installs `tomli` on Python 3.9 or 3.10.
2. Creates `.local/` with mode 700, for credentials and state.
3. Creates `defaults.toml`, and `projects/NAME.toml` when you pass `--project NAME`, from the example files.
4. Links `task-report` and `task-create` into `~/.local/bin`, or into the folder given with `--bin DIR`, and tells you if that folder isn't on your `PATH`.
5. Tells you which coding agent CLI it found for [plain-language summaries](#6-plain-language-summaries-optional).

### Windows (PowerShell)

```powershell
git clone https://github.com/YOU/worklog-relay.git $HOME\tools\worklog-relay
cd $HOME\tools\worklog-relay
powershell -ExecutionPolicy Bypass -File install.ps1 -Project my-service
```

`install.ps1`:

1. Checks for Git and a real Python 3.9+, not the Microsoft Store placeholder.
2. Installs `tzdata`, plus `tomli` on Python 3.9 or 3.10.
3. Creates `.local\`, readable only by you.
4. Creates the settings files the same way as `install.sh`.
5. Adds the folder to your user `PATH`; pass `-NoPath` to skip this.

Open a new terminal afterwards. `task-report` and `task-create` then run through `task-report.cmd` and `task-create.cmd`.

Both scripts are safe to run again. They never overwrite existing settings files, so you can rerun them with `--project` / `-Project` to add another project. If you move the folder, rerun the script to update the links or `PATH`.

<details>
<summary>Manual installation</summary>

**Linux / WSL:** `chmod 700` a new `.local/` folder, copy `defaults.example.toml` to `defaults.toml`, and link the commands: `ln -s "$PWD/task-report" "$PWD/task-create" ~/.local/bin/`.

**Windows:** `python -m pip install tzdata tomli` (`tomli` only on Python < 3.11), copy `defaults.example.toml` to `defaults.toml`, and add the folder to your `PATH`.

</details>

## Configuration

Everything the tool reads or writes lives in its own folder:

| Path | Contents | Committed? |
|---|---|---|
| `defaults.toml` | Settings shared by every project. | No, personal |
| `projects/NAME.toml` | One file per repository. Overrides any default. | No, personal |
| `defaults.example.toml`, `project.example.toml` | Commented templates for the two files above. | Yes |
| `templates/issue.json` | Description template for new issues, in Atlassian Document Format. | Yes |
| `.local/` | Credentials, OAuth token, per-project state and the lock file. Created with mode 700. | No, secret |

`.gitignore` already excludes the personal and secret files.

### 1. Shared defaults

The setup script creates `defaults.toml` from `defaults.example.toml`. Edit it:

| Key | Default | Meaning |
|---|---|---|
| `jira_site` | (required) | Your site, for example `https://example.atlassian.net`. |
| `timezone` | `UTC` | An IANA time zone name, such as `Europe/Berlin`. The report date is calculated in this zone. |
| `workdays` | Sunday to Thursday | The days you work, as a list of names, for example `["monday", "tuesday", "wednesday", "thursday", "friday"]`. Three-letter names work too. The report is dated the last workday before today. |
| `done_status` | (required) | The status a 100% report moves the issue to, for example `Done`. |
| `chat_enabled` | `false` | Send a Google Chat message for each report. |
| `delay_minutes` | `30` | How long to wait before sending, from 0 to 1440. Gives you time to preview, cancel or undo. |
| `scheduler` | `auto` | How the delayed send is triggered: `auto`, `wsl`, `windows`, `systemd` or `none`. See [Scheduling](#scheduling-and-delivery). |
| `wsl_distribution` | (none) | Windows' name for your WSL distribution, as shown by `wsl.exe -l`. Used only when `WSL_DISTRO_NAME` isn't set. |
| `[reporter] name` | (required for `task-create`) | The display name set as Reporter and Assignee of new issues. |
| `[reporter] accountId` | (none) | The Atlassian account ID. Set it to skip the lookup by name and avoid ambiguous matches. |
| `[issue_types]` | (required for `task-create`) | Maps `task-create --type` values to Jira issue types, for example `feature = "Story"`, `fix = "Bug"`. |

### 2. A project

`./install.sh --project my-service` (or `install.ps1 -Project my-service`) creates `projects/my-service.toml` from `project.example.toml`. You can also copy it by hand.

The file name (`my-service`) is the project name used by `--project`.

| Key | Meaning |
|---|---|
| `repo` | Absolute path of the local Git repository. `~` is expanded. |
| `project` | Jira project key, for example `PROJ`. |
| `bitbucket_repo` | Web URL of the repository, for example `https://bitbucket.org/team/my-service`. Commit links are `<bitbucket_repo>/commits/<sha>`. |
| `base_branch` | Branch new task branches start from, for example `main` or `development`. `task-create` fetches it and starts from the remote copy (`<remote>/<base_branch>`), or from your local copy when the remote has none. Commits already on it that don't follow the commit convention are skipped when reporting. |
| `remote` | Remote that pushed commits must be reachable from, for example `origin`. |
| `chat_space` | Google Chat space, `spaces/XXXXXXXXXXX`. Needed only when `chat_enabled = true`. |
| `[category] name` | Value of your category custom field on new issues. |
| `[category] field_name` | Name of the category field in Jira, used to look up its ID. Default `Category`. |
| `[category] field` | Field ID, for example `customfield_12345`, instead of the name lookup. |
| `[category] value` | Raw JSON value for the field when it isn't a single select, for example `value = { id = "10001" }`. |
| `[sprint] name` | Sprint for new issues. Update it each sprint. |
| `[sprint] boardId` | Board to find the sprint name on (active and future sprints). |
| `[sprint] id` | A fixed numeric sprint ID, instead of the name lookup. |
| `[sprint] field` | Sprint field ID. Found by the name "Sprint" when missing. |

Any default can be overridden in a project file. Tables such as `[sprint]` merge one level deep with the defaults. Settings are TOML, so you can comment out an old value with `#` and keep it for later. Older `defaults.json` and `projects/*.json` files, including `//` and `/* */` comments, are still read when no `.toml` file of the same name exists.

To find custom field IDs, open `https://YOUR-SITE.atlassian.net/rest/api/3/field` while signed in and search for the field name. A board's ID is in its URL (`.../boards/145`).

### 3. Jira credentials

Create an API token at <https://id.atlassian.com/manage-profile/security/api-tokens>, then create `.local/jira.json`:

```json
{
  "email": "you@example.com",
  "jira_token": "YOUR_API_TOKEN"
}
```

For a **scoped** token, also add `"jira_api_base": "https://api.atlassian.com/ex/jira/YOUR_CLOUD_ID"`.

The account needs permission to search, create, edit, assign and transition issues, set Reporter, and edit the category and sprint fields.

### 4. Google Chat (optional)

Skip this section if you keep `chat_enabled = false`. In that case `prepare` only updates Jira, and a 100% report moves the issue to Done straight away.

1. In the [Google Cloud console](https://console.cloud.google.com/), create or pick a project.
2. Enable the **Google Chat API**.
3. Under **Google Chat API → Configuration**, give the Chat app a name and avatar. If an endpoint is required, any HTTPS URL works, such as `https://example.com`, because no interactive features are used. The app name appears next to your name on every message. Google shows it for user-authenticated API messages and it can't be hidden, so choose something like "Worklog".
4. Configure the **OAuth consent screen** and add the scope `https://www.googleapis.com/auth/chat.messages.create`.
   - An **Internal** app, in a Workspace organization, keeps its authorization.
   - An **External** app in **Testing** mode expires its authorization after 7 days, so you would run `task-report authorize` weekly. Publish the app to avoid that.
5. Create an **OAuth client ID** of type **Desktop app** and download its JSON. Save it as `.local/google.json`. Check that `client_secret` holds the secret, which starts with `GOCSPX-`, and not the client ID.
6. Run:

   ```sh
   chmod 600 .local/*.json
   task-report authorize
   ```

   A browser opens for Google sign-in. Sign in as the person the messages should come from. The refresh token is saved to `.local/oauth.json`.
7. Find the space ID: open the space in Chat in a browser. The URL ends in `/space/XXXXXXXXXXX` (or `/room/…`), and the space is `spaces/XXXXXXXXXXX`. Put it in `chat_space` and set `chat_enabled = true`.

### 5. The issue template

`task-create` copies `templates/issue.json` into each new issue's description. It is an [Atlassian Document Format](https://developer.atlassian.com/cloud/jira/platform/apis/document/structure/) document with level-2 headings **Problem**, **Requirements**, **Acceptance Criteria**, **Work Done** and **Verification**. Edit it freely, but keep a **Work Done** heading, or a bold `Work Done:` paragraph, because `prepare` writes there.

### 6. Plain-language summaries (optional)

By default Work Done gets one line per commit message. Commit messages are written for developers, so when a coding agent CLI is installed, `prepare` instead asks it for a plain-language summary of each task's new commits. It covers every distinct piece of work, describing what changed rather than how it was coded, in as many lines as the work needs, up to `max_lines` (10 by default):

```
Commit messages                                     Summary written to Work Done
Add pytest fixtures for kafka consumer mocks   →    • Expanded automated test coverage for the live data pipeline
Fix flaky test_reconnect timeout in ws handler      • Fixed an unreliable reconnection test
```

The summary is written by a coding agent CLI already on your machine, with the account it is signed in with: no API key and no extra billing beyond your existing plan.

| `agent` | CLI | Runs |
|---|---|---|
| `claude` | [Claude Code](https://docs.claude.com/en/docs/claude-code) | `claude -p` with JSON-schema output, no tools, no MCP servers, no saved session |
| `codex` | [Codex](https://developers.openai.com/codex/cli) | `codex exec --ephemeral` in a read-only sandbox with an output schema |
| `gemini` | [Gemini CLI](https://www.geminicli.com/docs/cli/headless) | `gemini -p … --output-format json` |
| `copilot` | [GitHub Copilot CLI](https://docs.github.com/en/copilot) | `copilot -p … --silent`, without custom instructions or built-in MCP servers |
| `cursor` | [Cursor CLI](https://cursor.com/docs/cli/headless) | `cursor-agent -p --output-format json` |
| `opencode` | [OpenCode](https://opencode.ai) | `opencode run` |
| `command` | anything else | your `command`, with the prompt on stdin; it prints `{"lines": [...]}` or one line per bullet |
| `auto` (default) | | the first installed of `claude`, `codex`, `gemini`, `copilot`, `cursor`, `opencode`, then the next if it fails |

1. Install one of them, put it on your `PATH` and sign in (check with, for example, `claude -p "hi"`).
2. That's it with the default `agent = "auto"`. To pick one, set it under `[summary]` in `defaults.toml` or a project file:

   ```toml
   [summary]
   agent = "codex"            # who writes the summary
   fallback = ["claude"]      # tried in order if it fails; default none
   model = "<model name>"     # model for that agent; default is the agent's own
   gemini_model = "…"         # per-agent models: claude_model, codex_model, gemini_model, …
   effort = "low"             # reasoning effort: low, medium, high, or default (the agent's own)
   timeout = 90               # seconds per summary, 10-600
   max_lines = 10             # a ceiling, 1-50
   # command = ["my-agent", "--quiet"]   # for agent = "command"
   ```

3. Override for one run: `--agent NAME` (only that agent, no fallback; `--agent none` skips the summary), `--model NAME`, `--effort LEVEL` and `--agent-timeout SECONDS`.

`max_lines` is a ceiling: fewer lines are written when there is less to say, and only the first `max_lines` are kept if there are more. Every agent runs in an empty temporary folder, so it has nothing to read.

How it behaves:

- `prepare` prints which agent is writing, then shows each summary and asks: **Y**es (use it), **r**egenerate, or **c**ommit messages instead. `--yes` accepts without asking, and `--no-summary` skips the summary for one report. `enabled = false` turns it off.
- With `auto` and nothing installed, the commit messages are used, silently. An agent you picked that isn't installed is reported.
- Summaries run at **low reasoning effort** by default (`--effort low` for Claude Code, `model_reasoning_effort="low"` for Codex, `--reasoning-effort low` for Copilot). Coding setups often default to high effort, which can make a ten-line summary take minutes. `effort = "default"` keeps the agent's own setting; the other agents have no effort option and ignore it.
- `prepare` shows which agent wrote each summary and how long it took.
- A slow or broken agent never holds a report up for long. Each attempt is stopped after `timeout` seconds, together with anything the agent started. Claude Code is limited to one retry, so an ended subscription or a usage limit fails in seconds instead of retrying for minutes. An agent that failed is not asked again in the same run, and when every agent failed, the remaining tasks use their commit messages straight away. **Ctrl+C** while it waits skips the summaries for that run.
- Only the task title and the one-line commit messages are sent to the agent's provider, never code or diffs. Check that your employer allows this.
- The Chat message still lists every commit URL, and the hidden issue property still records the commits, so nothing is reported twice and `undo` removes exactly the summary lines.

## Commit message convention

Every commit on a task branch must have this subject:

```
[ISSUE-KEY][Task title][ACTION] Description
```

For example:

```
[PROJ-123][Validate source versions][ADD] Reject missing source versions
[PROJ-123][Validate source versions][FIX] Handle empty version strings
```

- Only commits whose **first** bracket is the issue key are reported.
- `ACTION` is free text. `ADD`, `UPDATE`, `FIX` and `REMOVE` are typical.
- The **description**, the text after the brackets, becomes the bullet in Jira.
- A commit in the range that doesn't match the pattern **stops** `prepare` with its hash, so nothing is reported wrongly. Reword it with `git rebase` or move the boundary past it with `bind --from`.
- Commits that are already on the remote base branch (for example `origin/main`) are other people's work that came in when you merged or rebased onto it. Those are skipped when they don't follow the pattern, and `prepare` prints how many it skipped. Your own task commits are still reported after your branch is merged.
- An off-convention commit that names a different issue key, and not this task's key, belongs to another task, for example a branch this one was built on. It is skipped too, and counted. An off-convention commit that names this task's key, or no key at all, still stops `prepare`.
- Merge commits are ignored.
- Commits must be **pushed**, meaning reachable from a remote-tracking branch of `remote`. `prepare` runs `git fetch --prune` first.

## Creating a task

```sh
cd ~/code/my-service
task-create --type feature --title 'Validate source versions'
```

This:

1. Creates a Jira issue in the project, of the issue type mapped from `--type`, with the template description, your category and sprint, and you as Reporter and Assignee.
2. Fetches `base_branch` from `remote` and creates the local branch `feature/PROJ-123-validate-source-versions` from the up-to-date remote copy, so the branch doesn't start behind even when your local `main` is stale. If the fetch fails, or the branch exists only locally, it starts from your local `base_branch` and prints a warning. Your current checkout isn't changed.
3. Prints the issue URL and branch name.

Switch to the branch when you're ready: `git switch feature/PROJ-123-validate-source-versions`.

**Recovery.** The attempt is recorded before Jira is called, so a failure can be resumed safely:

| Situation | Command |
|---|---|
| Jira created the issue but creating the branch failed | `task-create --resume` |
| The Jira response was lost (timeout). You check in Jira and the issue exists | `task-create --adopt PROJ-123` |
| You check in Jira and no issue was created | `task-create --clear-attempt` |

## Reporting progress

```sh
cd ~/code/my-service
task-report prepare
```

`prepare`:

1. Fetches the remote and lists your **open issues assigned to you** in the project.
2. For each issue, finds its branch: the one bound to it, or else the single local branch whose name contains the key.
3. Collects pushed commits after the issue's boundary.
4. Asks for a progress percentage per issue. Press Enter to skip an issue.
5. Writes the commit bullets into each issue's Work Done, then queues the Chat message and registers its send time.

Typical runs:

```sh
task-report prepare                                     # interactive
task-report prepare --progress PROJ-123=70              # only this issue, no prompts
task-report prepare --progress PROJ-123=100 --progress PROJ-140=40
task-report prepare --delay 5                           # send in 5 minutes instead of delay_minutes
task-report prepare --date 01-12-2026                   # date the report other than the previous workday
task-report prepare --max-commits 20                    # report only the oldest 20 commits per issue
task-report prepare --yes                               # accept the Work Done summaries without asking
task-report prepare --agent claude --model sonnet      # pick the summary agent and model this time
task-report prepare --no-summary                        # one Work Done line per commit message this time
```

**The first report on a branch.** When an issue has no binding yet, its boundary is the last commit recorded in the issue's hidden `worklog-relay` property (or, for issues reported by older versions, the last commit linked in Work Done). If there is none, the boundary is the current branch tip: `prepare` prints `baseline recorded; waiting for a task commit`, and only later commits are reported. To report commits that already exist, set the boundary yourself:

```sh
task-report bind PROJ-123 feature/PROJ-123-validate-source-versions --from abc1234
```

The next report starts **after** `abc1234`. Use `bind` without `--from` for a renamed branch, or when more than one branch matches the key.

**Progress only.** You can report a new percentage without new commits. An issue with no new commits and an unchanged percentage is skipped.

**Big reports.** A Chat message is limited to 32,000 bytes. Select fewer issues or use `--max-commits`. 100% is refused for a partial batch: report the rest first.

## Command reference

`--project NAME` works with every command and goes **after** the subcommand (`task-report list --project my-service`). Without it, the project is the one whose `repo` contains the current directory.

### `task-create`

| Option | Meaning |
|---|---|
| `--type TYPE` | A key of `[issue_types]`, made of lowercase letters, digits and hyphens. It is also the branch prefix. |
| `--title TEXT` | Issue summary. A slug of it, up to 70 characters, is used in the branch name. |
| `--resume` | Finish a pending attempt whose issue key is known. |
| `--adopt KEY` | Attach a pending attempt to an existing issue. The summary and project must match. |
| `--clear-attempt` | Forget a pending attempt that created nothing. |

### `task-report`

| Command | Meaning |
|---|---|
| `prepare [--progress KEY=P ...] [--date DD-MM-YYYY] [--delay MIN] [--max-commits N] [--yes] [--no-summary] [--agent NAME] [--model NAME] [--effort LEVEL] [--agent-timeout SECONDS]` | Build a report, write Jira, and queue or perform delivery. |
| `list` | Show reports: `ID  status  send-time  space`. Outside a project repository it lists every project. `OVERDUE` marks a report that should have been sent, with its last error. |
| `preview ID` | Print the message text of a report. |
| `cancel ID` | Stop an unsent report (`writing`, `queued` or `sending`). Jira bullets and boundaries stay as they are. |
| `undo [ID] [--yes]` | Reverse the most recent report, or `ID`, so it can be prepared again. See [Cancel and undo](#cancel-and-undo). |
| `schedule ID` | Register the send time again, after a scheduler failure. |
| `deliver` | Send every due report in **all** projects. The scheduler runs this command, and you can run it by hand. |
| `bind KEY BRANCH [--from COMMIT]` | Tie an issue to a branch and optionally set its reporting boundary. |
| `authorize` | Run Google sign-in and save the refresh token. |

**Report status:** `writing` → `queued` → `sending` → `closing` → `sent`. With Chat off, the final status is `done`. Reports can also end as `cancelled` or `undone`.

## What gets written

### Jira: Work Done

`prepare` finds the Work Done section, either a level-2 **Work Done** heading or a bold `Work Done:` paragraph. The section ends at the next heading of level 1 or 2, or at the end of the description. Bullets are grouped by day under a Jira **date** element:

```
Work Done:
  📅 Dec 2, 2026
    • Reject missing source versions
    • Handle empty version strings
```

- Each bullet is the commit description as plain text, or a plain-language summary of the day's commits when [summaries](#6-plain-language-summaries-optional) are on. The commits themselves are linked in the Chat message, and in Jira's Development panel if your code host is connected to Jira.
- The date is the **previous workday**: the last day in `workdays` before today, in your `timezone`. With the default Sunday-to-Thursday week, a report prepared on Sunday, Friday or Saturday is dated Thursday, and one prepared on Monday is dated Sunday. `--date` overrides it.
- Bullets for a date that is already present join its list. A new date goes at the end of the section.
- Level-3 headings like `02-12-2026` are also recognized as dates, so older hand-written sections keep working.
- Which commits each report wrote is recorded in a hidden issue property, `worklog-relay`. It isn't shown in Jira's interface. It keeps a commit from being added twice, lets a second machine continue where the first stopped, and lets `undo` remove exactly that report's bullets. Bullets written by older versions, which link their commit, are still recognized.

The tool reads the description, edits it, and writes the whole description back. Jira has no compare-and-swap, so **don't edit the same issue while `prepare` runs**. The tool assumes you are the only one editing your issues' Work Done sections.

### Google Chat message

```
02-12-2026

task url: https://example.atlassian.net/browse/PROJ-123
commits:
- https://bitbucket.org/team/my-service/commits/a1b2c3d4e5...
- https://bitbucket.org/team/my-service/commits/e4f5a6b7c8...
progress: 70%

task url: https://example.atlassian.net/browse/PROJ-140
commits:
- https://bitbucket.org/team/my-service/commits/0f9e8d7c6b...
progress: 40%
```

The message is sent with Chat's own markup syntax, so line breaks are kept. Each send uses the report ID as the request ID, so a retry never posts twice.

## Scheduling and delivery

`prepare` doesn't keep a process running. It registers a **one-time** wake-up for the send time, which runs `task-report deliver`.

| `scheduler` | Mechanism |
|---|---|
| `auto` | `windows` on native Windows, `wsl` inside WSL, `systemd` on Linux with a user systemd instance, otherwise `none`. |
| `wsl` | A Windows Task Scheduler task runs `conhost.exe --headless wsl.exe --distribution D --user U --exec …/task-report deliver`, so no window flashes. The distribution is `WSL_DISTRO_NAME`, or `wsl_distribution` when that isn't set. |
| `windows` | A Task Scheduler task runs `pythonw.exe lib\tasks.py deliver`, which opens no window. |
| `systemd` | User units `~/.config/systemd/user/task-report-ID.{service,timer}` with `OnCalendar=` (UTC) and `Persistent=true`. Run `loginctl enable-linger $USER` so sends happen while you're logged out. |
| `none` | Nothing is registered. Run `task-report deliver` yourself after the send time, or from cron. |

Behavior:

- **Missed times.** If the computer is asleep or off at the send time, the task runs as soon as it can: `StartWhenAvailable` on Windows, `Persistent` on systemd. The computer is not woken.
- **Retries.** A failed delivery records the error and registers its own retries after 5, 15, 30 and 60 minutes. Exit codes can't be used for this: under `conhost --headless` they are always 0. After the last retry, `list` shows `OVERDUE` and `prepare` warns you.
- **Closing to Done.** At 100%, the issue moves to `done_status` after the message is sent, and only if it is still open and assigned to you, and this is still the latest report for it. A delayed 100% report can't close an issue you have since reported at 80%.
- **Cleanup.** Wake-ups of finished, cancelled or undone reports are deleted on the next `prepare`, `cancel` or `undo`.
- **Windows task names** look like `worklog-relay report <id>` and `... retry N`.
- **Counts as reported.** Once a report is queued, its commits and percentage count as reported. Cancelling doesn't bring them back; use `undo` for that.

## Cancel and undo

| | `cancel ID` | `undo [ID]` |
|---|---|---|
| Stops an unsent message | Yes | Yes |
| Removes the report's bullets from Jira | No | Yes. A date line goes only if all its bullets were removed |
| Restores the boundary, percentage and latest-report pointer | No | Yes |
| Works on a sent report | No | Yes. The Chat message stays: delete it in Chat. An issue moved to Done stays Done: reopen it in Jira |
| Asks for confirmation | No | Yes. `--yes` skips it |

`undo` takes the most recent report that isn't already undone, including cancelled ones. It refuses when a later report exists for the same issue, so undo newer reports first. After `undo`, run `prepare` again.

## Multiple projects

One install serves any number of repositories. Add a `projects/NAME.toml` for each. The project is chosen by matching `git rev-parse --show-toplevel` against each project's `repo`, so commands work from any subfolder. State is kept per project in `.local/state-NAME.json`. Credentials and the Google token are shared.

## Troubleshooting

| Message or symptom | Fix |
|---|---|
| No summary is offered | With `agent = "auto"`, no supported agent CLI is on the `PATH` of the shell running `prepare`; or `[summary] enabled` is `false`. |
| `no summary (…)`, then commit messages are used | Every agent tried failed; the message names each one's error: not signed in, an ended subscription or usage limit, not installed, `no answer within N seconds`, or an unknown model. The report goes ahead with the commit messages. Pick another agent with `--agent`, or raise `timeout`. |
| `prepare` waits long at `writing the summary with …` | Check that `[summary] effort` is `low` (the default); `high` or `default` with a high-effort agent setup is slow. It stops after `[summary] timeout` seconds (90 by default). Press **Ctrl+C** to skip the summaries at once. |
| `Unknown project` or no project detected | Run from inside the repository, or pass `--project NAME` after the subcommand. Check that `repo` is the repository's top-level path. |
| `reconcile malformed commit <sha>` | A commit on your branch, not on the remote base branch and not naming another issue, doesn't follow the convention. Reword it, or `bind --from` past it. If it's a colleague's commit that came from the base branch, run `git fetch` so the remote base branch includes it. |
| `push commit <sha> before reporting` | Push the branch to `remote`. |
| `multiple branches: …` / `branch … is missing` | `task-report bind KEY BRANCH`. |
| `saved boundary is outside branch history` | The branch was rebased or reset. Use `bind KEY BRANCH --from COMMIT` to set a new boundary. |
| `Google authorization expired or was revoked` | `task-report authorize`. With an External app in Testing mode this happens every 7 days. |
| The message arrives as one long line | You're on an old version. Messages now use Chat markup syntax. |
| `Expected one reporter account, found N` | Set `[reporter] accountId`. |
| `Jira project … doesn't allow setting Reporter` | The project's create screen has no Reporter field. When the configured Reporter is the account in `.local/jira.json`, `task-create` leaves the field out and Jira sets it to you. For anyone else, use that person's API token, or ask a Jira admin to add Reporter to the create screen. |
| `Expected one Category, found 0` | Set `[category] field_name` to your field's exact name, or `[category] field` to its ID. |
| `Expected one active or future sprint, found 0` | `[sprint] name` doesn't match a sprint on `boardId`. Update it, or set `[sprint] id`. |
| A report is `OVERDUE` | Read its error in `list`, fix the cause, then run `task-report deliver`. |
| `Unknown timezone` on Windows | `python -m pip install tzdata`. |
| TOML error on Python 3.9 or 3.10 | `python3 -m pip install tomli`. |

## Security

- Credentials, the OAuth refresh token and state live in `.local/`, created with mode 700. Keep the JSON files at mode 600.
- `.gitignore` excludes `.local/`, `defaults.toml` and `projects/*.toml`. Never commit them.
- The only Google scope requested is `chat.messages.create`. The tool can post messages as you, but can't read them.
- The Google sign-in uses the desktop loopback flow with PKCE and a random state value.
- With summaries on, each task's title and one-line commit messages are sent to the agent CLI you chose, and so to its provider; code and diffs never are. The agent runs in an empty temporary folder, without tools where the CLI allows it (Codex in a read-only sandbox). Its sign-in is kept by the CLI itself, not in this folder.
- One global lock file prevents two runs, such as a scheduled `deliver` and your `prepare`, from changing state at the same time. The lock is released while `prepare` waits for your input.

## Development

```sh
bash tests/workflow.sh
```

The tests run offline. They use fake Jira and Chat services, real temporary Git repositories, and a stubbed scheduler. A separate test class checks the commands each scheduler backend builds, and another runs `install.sh` in a temporary folder. Add a test for every behavior change.

| File | Role |
|---|---|
| `lib/tasks.py` | Commands, state, Git and the Work Done document editing. |
| `lib/integrations.py` | Jira REST client, Google OAuth and Chat delivery. |
| `lib/summary.py` | Optional Work Done summaries via a local coding agent CLI. |
| `lib/scheduler.py` | One-time wake-ups for WSL, Windows and systemd. |
| `task-report`, `task-create`, `*.cmd` | Thin launchers for POSIX shells and Windows. |
| `install.sh`, `install.ps1` | Setup scripts for Linux/WSL and Windows. |
| `guide.html` | An illustrated setup and usage guide. |

## Roadmap

- **Tracker providers:** a provider interface with Jira as the first implementation, then ClickUp and others.
- **Code hosts:** commit links for GitHub (`/commit/<sha>`) and GitLab, in addition to Bitbucket.
- **Chat providers:** Slack and Microsoft Teams, in addition to Google Chat.
- **Commit convention:** a configurable subject pattern.

Contributions are welcome. Please open an issue to discuss larger changes first.

## License

Add a `LICENSE` file before publishing. MIT is a common choice for small tools.
