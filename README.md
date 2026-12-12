# PM Flow

PM Flow is a project manager that keeps a ledger of the projects you work on and the sessions you spend on them, without relying on the model to remember to do it. Its Claude Code plugin id is `pm-flow` and its CLI is `pm`.

- **Deterministic hooks own the session lifecycle.** `SessionStart`, `PostToolUse` and `SessionEnd` hooks (`bin/pm-hook`) bind each Claude session to a project, open and close its PM session, count commits and record the PR URL from `git`/`gh` calls, and recover sessions that never ended. Hooks never call a model themselves; `SessionStart` and `SessionEnd` start the detached journal worker, which does.
- **One writer per artifact.** Every write to `.pm-state.json` goes through `pmflow/state.py` (used by the `pm` CLI and the hooks): locked and atomic. The journal worker writes `implementation-log.md`. Everything else has a single named owner, listed in [FLOW.md](FLOW.md) (invariant I1).
- **A locked-down, detached journal worker.** After a session ends, a background worker runs `claude -p` over the transcript with `--safe-mode --tools "" --strict-mcp-config`, a JSON schema for its answer, a per-run `--max-budget-usd`, an allowlisted environment, an empty scratch working directory, a timeout and a daily spend cap. Python validates and redacts the answer before writing a daily entry to `implementation-log.md`.
- **A grounding gate before anything is posted to a ticket.** The gate exists (`pmflow/gate.py`): a sentence passes only if verbatim quotes of the user's own words cover it. The component that posts to tickets is not built yet, so nothing is posted today.

[FLOW.md](FLOW.md) is the full spec: project and session states, events, owners, invariants and knobs. It also lists what is specified but not yet implemented (section 5): day close, the ticket adapter and `pm ticket`, `pm doctor`.

## Requirements

- Python 3.11 or newer (standard library only)
- Claude Code CLI recent enough to support `claude -p --safe-mode`
- git
- Optional: `gh` (PR detection), Basic Memory `bm` (durable notes)
- POSIX only (uses `fcntl`). Tested on Linux with Python 3.12 and 3.14. The test suite reads `/proc` and does not run on macOS.

## Install

```
claude plugin marketplace add mateo-di/claude-session-ledger
claude plugin install pm-flow@claude-session-ledger
```

PM Flow is distributed through the `claude-session-ledger` repository and marketplace, which lists one plugin, `pm-flow`. To use the CLI outside Claude Code, put `bin/pm` on your `PATH`.

See [Personal task tracking](TASK-TRACKING.md) for setup, daily commands, and the optional GitHub Projects and agent integrations.

## Optional: Planning with Files

Install the [Planning with Files (PWF) Claude Code plugin](https://github.com/OthmanAdi/planning-with-files) alongside `pm-flow` to use this integration. Neither plugin needs the other for its normal workflow.

Run `/pm-flow:plan-pm <task>` to start PWF planning with project context from the bundled `pm` CLI. The command adds context only when it can resolve a single PM project from the current directory and read its digest. If context is unavailable or `PWF_PLAN_ROOT` is nonempty, it offers to continue with PWF alone. If the PWF plugin is missing or blocked, the command reports that and stops.

The command does not bind the session, edit plans itself, or save a link between the plan and the PM project. PWF owns plan selection, creation and attestation. Normal `pm-flow` hooks may still observe later edits.

## Project layout

A project is a directory under one of the project roots that contains a `.pm-state.json` (schema v3.0, created by `pm scaffold`):

```
~/projects/my-project/
  .pm-state.json          # state, owned by `pm`
  README.md               # status and goals, edited by you or the in-session agent
  workplan.md
  implementation-log.md   # daily entries, written by the journal worker
  testing-plan.md
```

A working directory resolves by the first of these that finds a project:

1. the nearest ancestor project (an inactive one ends the search);
2. in a git work tree, the single active project whose `links.ticket` contains the ticket id in the branch name (`sc-12345`-style, five or more digits); several end the search as ambiguous;
3. in a git work tree, the active project that links its repository. Several projects linking one repository is normal: the one marked as its default (`links.repo_default`) wins when exactly one is, and otherwise the directory is unresolved. A branch ticket (rule 2) still wins over the default.

Anything else is shown as unresolved and never guessed; `pm resolve` says why. Directories named `meta`, `learnings`, `sessions`, `decisions`, `tools`, `test`, `oncall`, `_templates`, `.obsidian` and dot-directories are not projects.

### Linking a source repository

A linked repository, including every git worktree of it, belongs to the project even though it lives outside the project folder. A link is `links.source` (a local checkout) or `links.repository` (a remote URL, matched against the repository's remotes whatever the protocol).

```
mkdir -p ~/projects/my-project                             # scaffold fills an existing folder
pm scaffold --only my-project                              # new project, run from inside the repository
pm scaffold --only my-project --source ~/code/my-repo      # new project, from anywhere
pm update-links ~/projects/my-project --source ~/code/my-repo
pm update-links ~/projects/my-project --repository https://git.example.com/team/my-repo
pm update-links ~/projects/my-project --repo-default       # settle a shared repository
```

`pm scaffold` links only a `.pm-state.json` it creates, recording the main checkout and the `origin` URL (or that of the only remote) without credentials. From a linked worktree whose git directory is not named `.git` (a bare repository, a separate git directory), `--source` here and in `update-links` records that git directory instead, which outlives the worktree. Without `--source`, scaffold links only when `--only` matches one project and the current repository neither contains nor lies inside a project root, nor holds your home directory. With `--source`, a folder inside a repository that holds your home directory or a project root is refused; pass that repository's top folder to link it.

While a shared repository does not have exactly one default, nothing is guessed: the session digest lists the projects, and `pm resolve` also prints `pm update-links` commands to choose from (`--repo-default` marks a project, `--no-repo-default` removes the mark).

Limits:

- Rules 2 and 3 only find projects directly under a project root; a nested one (`<root>/group/project/`) resolves only from inside its own folder.
- A `links.source` anywhere inside a repository links the whole repository.
- `owner/name` shorthand and local paths in `links.repository` are not used to resolve a directory.
- A `links.repository` with `;` in its path, or `@` after the host (in the path, query or fragment), is not used to resolve a directory.
- A host whose HTTPS and SSH URLs have different paths needs `links.source`.
- A clone that reaches its host through an SSH host alias needs `links.source`, or `links.repository` written with the alias, as the remote has it.
- The repository name in `links.repository` is case-sensitive.
- A URL with neither a scheme nor the `user@host:` or `host:` form (`host/org/repo`) is not matched, nor is one with `;` in its path.
- Any directory whose git config names a linked URL as a remote matches, such as an unpacked archive that ships its own `.git`.
- A `links.source` folder inside another repository that loses its own `.git` links that outer repository.

`pm scaffold` fills the standard files from templates. For each file it looks in `~/.claude/templates/` first, so you can override any of them, and falls back to the copies shipped in this repository's `templates/` directory (`pm-state-template.json`, `readme-template.md`, `workplan-template.md`, `implementation-log-template.md`, `testing-plan-template.md`).

## Configuration

`.claude-plugin/plugin.json` declares four plugin options. `projects_roots` and `bm_projects` are used; `ticket_adapter` and `ticket_autopost` do nothing yet, because ticketing is not implemented.

Each of the two used options comes from the first of these that has a non-empty value:

1. the environment variable `PM_PROJECTS_ROOTS` or `PM_BM_PROJECTS` (a `PM_BM_PROJECTS` that is set but empty maps nothing);
2. the option as Claude Code hands it to plugin hooks, `CLAUDE_PLUGIN_OPTION_PROJECTS_ROOTS` or `CLAUDE_PLUGIN_OPTION_BM_PROJECTS`;
3. the saved option, `pluginConfigs["pm-flow@<marketplace>"].options` in the `settings.json` of `CLAUDE_CONFIG_DIR`, else of `~/.claude`. This is how `pm` run from the Bash tool or a terminal sees it;
4. the default.

In 2 and 3, `projects_roots` is a comma-separated list (the settings file may also hold an array); `~` is expanded and relative entries are ignored. A path that contains a comma needs `PM_PROJECTS_ROOTS`. Values passed with `--settings` or set in managed settings are not visible to `pm` outside hooks. The settings file is only read, and it is ignored when it cannot be read or parsed, has an unexpected shape, or has more than one `pm-flow@<marketplace>` entry; `pm resolve` then prints a `warning:` line, as it does for a `projects_roots` value in 2 or 3 that it consults and finds no absolute path in.

Environment variables, set in the environment Claude Code runs in:

| Variable | Meaning | Default |
|---|---|---|
| `PM_PROJECTS_ROOTS` | project roots, separated by `:` | `~/projects` and `~/projects-work` |
| `PM_FLOW_DATA` | plugin data directory (claims, queue, day ledgers, cost file, error log) | `$XDG_STATE_HOME/pm-flow`, else `~/.local/state/pm-flow` |
| `PM_FLOW_CLAUDE` | the `claude` binary the journal child runs | `claude` |
| `PM_FLOW_JOURNAL_MODEL` | model for the journal child | `sonnet` |
| `PM_FLOW_JOURNAL_BUDGET` | `--max-budget-usd` for one child run | `1.0` |
| `PM_FLOW_JOURNAL_DAILY_USD` | model spend per local day; once reached, jobs stay queued until the next day | `5` |
| `PM_FLOW_BM_WRITES` | `1` lets the worker and `pm correct` write Basic Memory notes | off |
| `PM_FLOW_BM` | the `bm` binary | `bm` |
| `PM_FLOW_BM_CONFIG_DIR` | when set, passed to `bm` as `BASIC_MEMORY_CONFIG_DIR`; otherwise `bm` inherits your environment | unset |
| `PM_BM_PROJECTS` | `label=project` pairs mapping a project's `bm_project` label to an installed Basic Memory project | `personal=main,work=main` |

The first project root is treated as `personal` and any later root as `work` when `pm` infers `bm_project`. Hooks do nothing when `PM_HEADLESS=1` or `PM_DEPTH` is above 0; the journal child runs with both set so it cannot trigger itself.

## Privacy and safety

- **Transcript text goes to the model.** The journal worker sends a reduced form of each session transcript to the model named in `PM_FLOW_JOURNAL_MODEL`, after a pattern-based (best-effort) secret redaction: what you typed; the assistant's text replies, each clipped to 1500 characters; one line per tool call (`TOOL <name>: <arg>`) with the first of its command, file path, pattern, URL, query, path or description, clipped to 300 characters; and the options you picked in AskUserQuestion prompts. Tool output (file contents, command results) is not sent. Do not enable the plugin on sessions whose content must not leave your machine.
- **Linked repositories count.** A session that resolves to a project through a linked repository (or a worktree of it) is a project session, so it is journaled, and its transcript text goes to the model, under the same queue rule as any other: one typed prompt if it is bound to the project's PM session, three if the project was only resolved. A shared repository without exactly one default resolves to no project this way.
- **Auth.** The child gets `HOME` and `CLAUDE_CONFIG_DIR` so that it can use your Claude login (claude.ai or Console). Its environment is otherwise an allowlist (`PATH`, `USER`, `LOGNAME`, `LANG`/`LC_*`, `XDG_*`, `DBUS_SESSION_BUS_ADDRESS`). It does not receive `ANTHROPIC_API_KEY` or Bedrock/Vertex variables, so setups that authenticate only through those will see journal jobs fail.
- **Spend.** Each child run is capped by `PM_FLOW_JOURNAL_BUDGET` and total spend per local day by `PM_FLOW_JOURNAL_DAILY_USD`. Jobs over the cap wait; they are not dropped.
- **No tools.** The child runs with no tools and no MCP servers, in an empty scratch directory, with a 300 s timeout. Its only output is JSON checked against a schema.
- **Basic Memory writes are off** until you set `PM_FLOW_BM_WRITES=1`.
- **Ticket posting is not implemented yet** (day close and the ticket adapter, see FLOW.md section 5), so pm-flow posts nothing to any ticket today. Once it exists, the intended rule is that a comment is auto-posted only if it passes the grounding gate and you have switched `ticket_autopost` to `aligned`; the default, `shadow`, will only record what would be posted. Free-form comments, replies, tickets you do not own and ticket creation will always need your approval.

## Tests

```
python3 -m unittest discover -s tests
```

Run it from the repository root. The tests use stub `claude` and `bm` binaries and temporary directories.

## License

MIT, see [LICENSE](LICENSE).
