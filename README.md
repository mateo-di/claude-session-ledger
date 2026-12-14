![Project Manager Flow (PM Flow)](assets/pm-flow.svg)

# Pick up where you left off

Project Manager Flow (PM Flow) connects a Git repository and its worktrees to a project folder. The Claude Code plugin tracks sessions, commits and pull requests. The `pm` CLI lets you check that record from your terminal.

[Install](#install) · [First project](#first-project) · [Tasks and GitHub Projects](#tasks-and-github-projects) · [Linear](LINEAR.md) · [Privacy](#privacy-and-safety) · [Configuration](#configuration) · [Lifecycle spec](FLOW.md)

## From one session to the next

On Friday you fix a backup restore bug and open a pull request from Claude Code. On Monday you open a different worktree of the same repository. Run `pm digest` to see the last focus and jump back to the review.

```text
pm-flow: restore (active) — session none
Focus: Check recovery from a partial backup
Links: pr https://github.com/example/storage/pull/42
```

| When you… | PM Flow… |
| --- | --- |
| Open Claude Code | Resolves the project, recovers interrupted sessions and brings the digest into context. |
| Work on the project | Binds qualifying edits and Git activity to a session, counts commits and records the URL from `gh pr create`. |
| Finish a session | Closes it when the last participant detaches. A background worker turns eligible transcripts into daily entries in `implementation-log.md`. |

> [!IMPORTANT]
> **Journaling sends transcript text to a model and can incur charges.** Redaction is best effort. The defaults are USD 1 per model run and a USD 5 daily threshold. Keep the plugin disabled for sessions whose content must stay on your machine. [Review what leaves your machine](#privacy-and-safety) before installing.

## Install

Use Python 3.11+ (standard library only), Git and a POSIX system with `fcntl`. The plugin also requires a Claude Code CLI that supports `claude -p --safe-mode`. Install `gh` for pull request tracking or `bm` for optional Basic Memory notes.

### Claude Code plugin

```sh
claude plugin marketplace add mateo-di/project-manager-flow
claude plugin install pm-flow@claude-session-ledger
```

The first command uses the new GitHub repository name. The second uses the plugin ID `pm-flow` and the [marketplace ID](.claude-plugin/marketplace.json), which remains `claude-session-ledger` for existing installations.

### Terminal CLI

To run the examples below, add the checkout’s `bin` directory to your `PATH`. If you already have a checkout, use its location and skip the clone.

```sh
git clone https://github.com/mateo-di/project-manager-flow.git
export PATH="$PWD/project-manager-flow/bin:$PATH"
pm --help
```

That export lasts for the current shell. For later sessions, add the absolute path to your shell configuration.

## First project

From inside the Git repository you want to track, choose a unique project name. This example uses `restore` under the default personal project root.

```sh
mkdir -p ~/projects/restore
pm scaffold --only restore
pm resolve
pm digest
```

Check that `pm resolve` prints the path to `~/projects/restore`. If it shows `none`, read the reason and [check the repository link](#linking-a-source-repository). Open Claude Code in the repository to start working with the plugin.

### Project layout

Your project folder holds the record of the work. Your code stays in its existing checkout.

```text
~/projects/restore/
  .pm-state.json          # Project and session state, schema v3.0
  README.md               # Status and goals, edited by you or your agent
  workplan.md             # Planned work
  implementation-log.md   # Daily journal entries
  testing-plan.md         # Verification plan
```

The CLI and [hooks](bin/pm-hook) use [one writer](pmflow/state.py) for locked, atomic state updates. The journal worker owns the daily log. See the [lifecycle spec](FLOW.md) for ownership, events and invariants.

<details>
<summary>Customize the scaffold templates</summary>

For each missing file, `pm scaffold` checks `~/.claude/templates/` first, then the bundled [templates](templates/). Override just the files you need using `pm-state-template.json`, `readme-template.md`, `workplan-template.md`, `implementation-log-template.md` or `testing-plan-template.md`.

</details>

### Linking a source repository

For a **new** project folder, you can pass the Git checkout explicitly from anywhere. For an **existing** project, use `pm update-links`. Pick the command that matches your situation.

```sh
# New project with an empty folder under a project root
pm scaffold --only restore --source ~/code/storage

# Existing project, linked by local checkout or remote URL
pm update-links ~/projects/restore --source ~/code/storage
pm update-links ~/projects/restore --repository https://git.example.com/team/storage
```

If several projects share a repository, use `pm resolve` to list the matches and suggested commands. Set exactly one default with `pm update-links ~/projects/restore --repo-default`. Use `--no-repo-default` to clear a previous choice. A matching branch ticket takes precedence.

<details>
<summary>How PM Flow picks a project</summary>

1. **Project folder.** The nearest ancestor with a `.pm-state.json` under a project root wins. An inactive project stops the search. Inactive statuses are `completed`, `complete` and `archived`.
2. **Branch ticket.** In a Git worktree, a branch ticket like `sc-12345` (at least five digits) matches a single active project by `links.ticket`. Multiple matches stop the search as ambiguous. This rule needs a branch with a commit.
3. **Repository.** A single active project linked by `links.source` or `links.repository` wins. Among several matches, exactly one must have `links.repo_default` set to `true`. Otherwise the digest lists the candidates and the directory stays unresolved.

The last two rules only find projects directly under a project root. A nested project such as `<root>/group/project/` resolves from within its folder. PM Flow skips dot-directories and the reserved names `meta`, `learnings`, `sessions`, `decisions`, `tools`, `test`, `oncall`, `_templates` and `.obsidian`.

</details>

<details>
<summary>Repository discovery, worktrees and URL matching</summary>

- **Discovery.** Scaffold only records links when creating `.pm-state.json`. Automatic linking requires `--only` to match one project and a repository outside all project roots. A repository containing a project root or your home directory is excluded. To explicitly link such a repository with `--source`, pass its top folder. A subfolder is refused.
- **Local paths.** `links.source` covers the whole repository and its worktrees. PM Flow records the main checkout and a credential-free `origin` URL, falling back to the sole remote. For a linked worktree with a common Git directory named something other than `.git`, `--source` records that directory instead, so the link survives worktree removal. A nested checkout that loses its own `.git` can end up matching the outer repository.
- **Remotes.** `links.repository` matches a remote’s host and path across protocols. Repository names are case-sensitive. Use a network URL with a scheme or an SSH form like `user@host:org/repo` or `host:org/repo`. Local paths, `owner/name` shorthand, paths containing `;` and URLs with `@` after the host (including in queries or fragments) are ignored.
- **Aliases and trust.** Match the SSH alias used by the remote or set `links.source`. Prefer the local path when SSH and HTTPS paths differ. A copied `.git` directory can carry a matching remote, even in an unpacked archive. Check `pm resolve` before working with unfamiliar checkouts.

</details>

## Tasks and GitHub Projects

Give each task a stable key and a next step. For the restore bug, you could record which backup fixture to check while the pull request is in review.

First [set up a local scope](TASK-TRACKING.md#set-up-a-local-scope) and run these commands from an allowed worktree. If you intend to publish tasks, configure [a private GitHub Project](TASK-TRACKING.md#connect-a-private-github-project) or [Linear](LINEAR.md) **before** capturing them.

```sh
pm task mode --hook-mode observe --sync-mode paused
pm task find "Verify partial restore"
# If there is no match, create a task
pm task start --title "Verify partial restore" --next-step "Run the truncated backup fixture"
pm task list --view open
```

Replace `PM-1` in `pm task status PM-1` with the key you receive. The local database keeps pending updates while sync is paused.

- **Across clients** — [Bind a task to a session](TASK-TRACKING.md#work-from-a-task) to resume it later. The optional managed adapters support Claude Code, Codex and OpenCode. [Check each client in observation mode](TASK-TRACKING.md#enable-the-pilot) before enabling enforcement.
- **On GitHub** — [Verify the board and test manual sync](TASK-TRACKING.md#enable-the-pilot) before enabling automatic sends. The [portfolio scan](TASK-TRACKING.md#reconcile-multiple-private-boards) compares private boards without writing to GitHub. [Publishing a portfolio change](TASK-TRACKING.md#review-a-single-portfolio-change) requires a separate review.
- **On Linear and custom providers** — Connect [Linear](LINEAR.md) as a unified board (with non-destructive migration from GitHub Projects), or inspect [tracking providers and plugins](TASK-TRACKING.md#tracking-providers-and-plugins) with `pm task providers`.

The [task guide](TASK-TRACKING.md) uses the managed launcher `pm-scaffold.py`. Substitute `pm` when using the CLI installed above.

### Optional planning with files

Install [Planning with Files (PWF)](https://github.com/OthmanAdi/planning-with-files) alongside PM Flow and run `/pm-flow:plan-pm <task>` in Claude Code. The handoff includes a digest when the current directory resolves to one project and the digest is readable.

If context is unavailable or `PWF_PLAN_ROOT` is nonempty, you can continue with PWF alone. A missing or blocked PWF plugin stops the handoff. PWF selects, creates and attests its own plans. The handoff leaves session bindings and plans unchanged and saves no project link. PM Flow hooks can still observe later edits. Each plugin also works independently.

## Privacy and safety

**The hooks run without a model.** `SessionStart` and `SessionEnd` can launch the detached journal worker. `PostToolUse` handles project activity. Run `pm journal status` to check the queue, failures and spending.

| Question | Journal behavior |
| --- | --- |
| Which sessions qualify? | A bound session needs one human prompt. A session that only resolved to a project needs three. Queued human prompts and free-text `AskUserQuestion` replies count. Linked repositories and their worktrees follow the same rule. The worker skips projects with a path component named exactly `oncall`. |
| What goes to the model? | Your input, answers to `AskUserQuestion`, assistant text clipped to 1,500 characters per text block and a tool name with one argument clipped to 300 characters. Pattern-based redaction can miss secrets. |
| What stays out? | Tool output such as file contents and command results. The selected argument can still include a command, file path, pattern, URL, query, path or description, in that order of preference. |
| What does it cost? | Each run has a `--max-budget-usd` limit. Once daily spend reaches the configured threshold, remaining jobs wait for the next local day. |

<details>
<summary>Worker isolation, authentication and durable notes</summary>

The [journal worker](pmflow/journal.py) runs `claude -p --safe-mode --tools "" --strict-mcp-config --no-session-persistence` in an empty scratch directory with no tools or MCP servers and a 300-second timeout. Python checks the structured JSON response against a schema and redacts it before writing the log.

The child uses your Claude login (claude.ai or Console) through `HOME` and `CLAUDE_CONFIG_DIR`. Its allowlist also includes `PATH`, `USER`, `LOGNAME`, `LANG`, `LC_*`, `XDG_*` and `DBUS_SESSION_BUS_ADDRESS`. It receives neither `ANTHROPIC_API_KEY` nor Bedrock or Vertex variables. Jobs fail if you rely exclusively on those credentials.

The child sets `PM_HEADLESS=1` and `PM_DEPTH=1` to prevent recursion. Hooks skip headless runs and positive `PM_DEPTH` values. Basic Memory writes are off until you set `PM_FLOW_BM_WRITES=1`.

</details>

<details>
<summary>Ticket comments and planned commands</summary>

PM Flow does not post ticket comments. The [grounding check](pmflow/gate.py) requires verbatim quotes of your own words to support a sentence. The planned adapter would record proposed comments in `shadow` mode and only auto-post grounded comments in `aligned` mode. Free-form comments, replies, ticket creation and tickets you do not own would require approval.

Day close, the ticket adapter, `pm ticket` and `pm doctor` are [still planned](FLOW.md#5-not-yet-implemented). These are separate from the optional GitHub Projects and Linear integrations.

</details>

## Configuration

Set environment variables in the shell that launches Claude Code. The default project roots are `~/projects` and `~/projects-work`. PM Flow infers the `personal` Basic Memory label for the first root and `work` for later roots.

<details>
<summary>Environment variables and defaults</summary>

| Variable | Purpose | Default |
| --- | --- | --- |
| `PM_PROJECTS_ROOTS` | Project roots separated by `:` | `~/projects:~/projects-work` |
| `PM_FLOW_DATA` | Claims, queue, day ledgers, costs and errors | `$XDG_STATE_HOME/pm-flow` or `~/.local/state/pm-flow` |
| `PM_FLOW_CLAUDE` | Claude executable for the worker | `claude` |
| `PM_FLOW_JOURNAL_MODEL` | Journal model | `sonnet` |
| `PM_FLOW_JOURNAL_BUDGET` | USD per model run | `1.0` |
| `PM_FLOW_JOURNAL_DAILY_USD` | Daily spend threshold in USD | `5` |
| `PM_FLOW_BM_WRITES` | Set to `1` for notes from the worker and `pm correct` | Off |
| `PM_FLOW_BM` | Basic Memory executable | `bm` |
| `PM_FLOW_BM_CONFIG_DIR` | Passed to `bm` as `BASIC_MEMORY_CONFIG_DIR` | Unset, inherits your environment |
| `PM_BM_PROJECTS` | Comma-separated `label=project` mappings for `bm_project` | `personal=main,work=main` |

</details>

<details>
<summary>Plugin options, precedence and troubleshooting</summary>

The [plugin manifest](.claude-plugin/plugin.json) defines four options. PM Flow reads `projects_roots` and `bm_projects`. The reserved options `ticket_adapter` and `ticket_autopost` currently have no effect.

PM Flow takes the first usable value in this order.

1. `PM_PROJECTS_ROOTS` or `PM_BM_PROJECTS`. An explicitly empty `PM_BM_PROJECTS` clears all mappings.
2. `CLAUDE_PLUGIN_OPTION_PROJECTS_ROOTS` or `CLAUDE_PLUGIN_OPTION_BM_PROJECTS` supplied to hooks by Claude Code.
3. `pluginConfigs["pm-flow@<marketplace>"].options` in `settings.json` under `CLAUDE_CONFIG_DIR` or `~/.claude`. This is how the CLI reads saved choices outside hooks.
4. The built-in default.

Plugin roots are comma-separated. Saved settings also accept an array. PM Flow expands `~` and skips relative entries. Use `PM_PROJECTS_ROOTS` for paths containing commas. Outside hooks, the CLI cannot see managed settings or values passed with `--settings`.

The CLI reads the file without editing it. Run `pm resolve` to see warnings about unreadable or invalid settings, unexpected structure, duplicate `pm-flow@<marketplace>` entries or consulted root options with no absolute paths.

</details>

## Tests

Run the suite from the repository root on Linux. It uses temporary directories and stub `claude` and `bm` executables. The suite reads `/proc`, so it cannot run on macOS. Tested on Linux with Python 3.12 and 3.14.

```sh
python3 -m unittest discover -s tests
```

## License

[MIT License](LICENSE) © 2026 Mateo Di Loreto · [Back to top](#pick-up-where-you-left-off)
