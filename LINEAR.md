# Linear tracking and migration

Use Linear Free as a single visual board (Kanban, table, Projects, and Project Updates) across your personal projects while keeping deep project records—`workplan.md`, `implementation-log.md`, specs, and `.pm-state.json`—local in your project folders. PM Flow talks directly to `https://api.linear.app/graphql` using Python’s standard library with no third-party runtime dependencies.

See [Personal task tracking](TASK-TRACKING.md) for local task capture, session bindings, conflict recovery, and general policy rules, or [README.md](README.md) for installation and session journaling.

## Set up credentials

Never put a Linear API key, token, secret, or password in `tasks.toml`. PM Flow rejects secret option keys during policy validation, never stores API keys in SQLite or logs, and redacts `lin_api_...` keys and `Bearer` tokens from error messages. The API endpoint is fixed to `https://api.linear.app/graphql` and cannot be overridden from configuration.

PM Flow reads the key exclusively from the environment variable named in `options.api_key_env` (default `LINEAR_API_KEY`, matching `^[A-Z][A-Z0-9_]{0,63}$`). Inject it per invocation from your OS keyring or a process-scoped variable:

```sh
# Recommended: inject from the OS keyring (`linear` secret group)
keychain-secrets.sh exec linear -- pm task sync --check --json

# Alternative: process-scoped environment variable for a single command
LINEAR_API_KEY="lin_api_..." pm task sync --check --json
```

If the variable is unset or Linear returns `401`/`403`, PM Flow fails closed with a configuration error without echoing the credential.

## Configure `tasks.toml`

Create or update `${XDG_CONFIG_HOME:-$HOME/.config}/pm-flow/tasks.toml` (mode `0600`, parent directory `0700`). Set `destination` to the `id` of your Linear `[[destinations]]` entry. Do not keep legacy top-level `[github]` or top-level `board_url` keys when the default `destination` is defined in `[[destinations]]`.

```toml
destination = "linear-personal"
personal_roots = ["~/projects"]
excluded_roots = ["~/projects-work", "~/vscode-work"]
categories = ["research", "personal-ops"]
allowed_links = []

[[repositories]]
root = "~/vscode/my-personal-repo"
remote = "https://github.com/my-login/my-personal-repo.git"

[[destinations]]
id = "linear-personal"
profile = "personal"
provider = "linear"
version = 1
account = "my-workspace"
target = "LINEAR_TEAM_ID"
board_url = "https://linear.app/my-workspace/team/KEY/active"

[destinations.options]
api_key_env = "LINEAR_API_KEY"
auto_archive_days = 14
# Optional: explicit PM state -> Linear workflow state name mapping
# state_map = { pending = "Todo", in_progress = "In Progress", in_review = "In Review", blocked = "Blocked", paused = "Backlog", done = "Done" }
# Optional: default Linear Project ID or name for newly created tasks
# default_project = "PM Flow"
```

| Field | Required | Notes |
| --- | --- | --- |
| `id` | Yes | Destination identifier referenced by `destination` or `[project_destinations]`. |
| `profile` | Yes | Must be `"personal"`. |
| `provider` | Yes | Must be `"linear"`. |
| `version` | Yes | Contract version (`1`). |
| `account` | Yes | Linear workspace URL key / identifier. |
| `target` | Yes | Linear Team ID verified against the Linear API. |
| `board_url` | No | Canonical `https://linear.app/...` URL (no query or fragment). Derived from the verified team if omitted. |
| `options.api_key_env` | No | Environment variable holding the Linear API key (default `LINEAR_API_KEY`). |
| `options.state_map` | No | Mapping from any of the 6 PM states to exact Linear workflow state names in the team. |
| `options.default_project` | No | Linear Project ID or name assigned to newly created issues. |
| `options.auto_archive_days` | No | Integer `>= 1` used as the default threshold for archiving completed issues (default `14`). |

Verify the connection, workflow states, and active-issue count before capturing or sending tasks:

```sh
keychain-secrets.sh exec linear -- pm task sync --check --json
```

The JSON response includes `can_update: true`, deterministic logical `field_ids`, and `provider_metadata` (`team_key`, `team_name`, `organization_url_key`, `active_issue_count`, `free_tier_limit`, `free_tier_warning`, and `free_tier_at_limit`).

## How PM Flow maps tasks to Linear

### States

PM Flow maps its 6 canonical states to your Linear team’s `WorkflowState` entries during verification:

| PM state | Managed label | Default name matches (case-insensitive) | Fallback Linear state type |
| --- | --- | --- | --- |
| `pending` | `Pendiente` | `Todo`, `To Do`, `Pendiente` | `unstarted`, `backlog` |
| `in_progress` | `En curso` | `In Progress`, `En curso` | `started` |
| `in_review` | `En revisión` | `In Review`, `En revisión`, `En revision` | `started` |
| `blocked` | `Bloqueada` | `Blocked`, `Bloqueada` | `started`, `unstarted`, `backlog` |
| `paused` | `Pausada` | `Paused`, `Pausada`, `Backlog` | `backlog`, `unstarted` |
| `done` | `Terminada` | `Done`, `Terminada`, `Completed` | `completed` |

If your team uses custom workflow state names, configure `options.state_map`; `verify()` checks that every mapped name exists on the team before any write occurs.

### Managed fields and description block

Linear issues do not expose arbitrary custom fields. To preserve all 12 PM Flow managed fields (`task_key`, `state`, `next_step`, `blocker`, `unblock`, `pause_reason`, `evidence`, `started_on`, `progressed_on`, `followup_on`, `pause_review_on`, `closed_on`) plus the `publication` status (`Incompleta` / `Confirmada`), PM Flow leaves your free-form issue text untouched at the top of the description and maintains a delimited metadata block and readable footer below it:

```markdown
<!-- pm-flow:meta:v1
{"followup_on":"2026-12-17","next_step":"Verify restore fixture","publication":"Confirmada","started_on":"2026-12-14","state":"En curso","task_key":"PM-7"}
-->
---
**PM Flow** · `PM-7` · **Estado:** En curso · **Seguimiento:** 2026-12-17
- **Próximo paso:** Verify restore fixture
```

- Logical field IDs (`linear:<team_id>:<field>`) are exposed on the verified board so destination signatures and outbox delivery behave identically to GitHub Projects.
- Draft and linked-issue correlation markers allow `TaskSync` to recover uncertain creates (`MutationUncertain`) without creating duplicates.

### Follow-up dates and conflict detection

- **`followup_on` ↔ `dueDate`:** Setting or clearing `followup_on` updates Linear’s native `dueDate` (`YYYY-MM-DD`), so Linear’s built-in due/overdue views stay accurate.
- **Kanban moves and remote edits:** Every read-back reconciles the metadata block against Linear’s live `state` and `dueDate`. Dragging a card across columns or editing its due date in Linear changes the observed values and item fingerprint. PM Flow freezes projection and flags a remote conflict just as it does on GitHub Projects; inspect and resolve it with `pm task sync --audit --json` and `pm task reconcile <key> --json` (see [Pause and recover](TASK-TRACKING.md#pause-and-recover)).

### Linear Free quota and archiving

Linear Free allows up to **250 non-archived issues** per workspace.

- `pm task sync --check --json` reports `active_issue_count` alongside `free_tier_limit` (`250`), `free_tier_warning` (`true` at `>= 200`), and `free_tier_at_limit` (`true` at `>= 250`).
- `LinearTracker` provides `archive_issue(issue_id)` and `archive_completed(older_than_days=...)` (defaulting to `options.auto_archive_days`, default `14`), which call Linear’s `issueArchive` mutation on completed or canceled issues so finished work remains searchable without counting against the 250-issue active cap.
- `LinearTracker` also exposes native Linear operations (`list_projects`, `ensure_project`, and `create_project_update` with health `onTrack`, `atRisk`, or `offTrack`) for project-level status workflows.

## Migrate from GitHub Projects

`pm migrate github-to-linear` duplicates your existing GitHub Projects boards into Linear—each GitHub Project becomes a **Linear Project** and each non-archived card becomes a **Linear Issue**—with **zero mutations to GitHub**.

- **Strictly read-only on GitHub:** `export` executes only GraphQL `query` operations via `gh autoaccount exec --require-pin --expect-user <login> --verify-identity -- gh api graphql` and rejects any query containing `mutation`. GitHub Projects boards and items are never edited, closed, archived, or deleted.
- **Idempotent and resumable:** `apply` maintains a private manifest at `~/.local/state/pm-flow/migration-github-to-linear.json` (mode `0600`, atomic writes after every project and item) and embeds a stable `<!-- pm-flow:source:github:<board_number>:<item_id> -->` marker plus origin links in every created Linear issue. Re-running after a network interruption skips items already in the manifest or already present in Linear (`skipped_existing`) and never creates duplicates.

### 1. Export GitHub Projects (read-only)

Export all boards listed in `~/.config/pm-flow/portfolio.toml` to a private `0600` JSON file:

```sh
pm migrate github-to-linear export \
  --output ~/.local/state/pm-flow/github-export.json --json
```

Pass `--portfolio-config PATH` to use an alternate `portfolio.toml`. When offline, pass `--from-portfolio-snapshot [PATH]` (default `~/.local/state/pm-flow/portfolio.json`) to build an export from your latest local snapshot instead.

### 2. Preview the migration plan

Review project counts, per-state item totals, projected Linear Free quota, warnings, and a generated `tasks.toml` cutover snippet without writing to Linear or GitHub:

```sh
pm migrate github-to-linear plan \
  --source ~/.local/state/pm-flow/github-export.json \
  --team-id <LINEAR_TEAM_ID> \
  --account <workspace-url-key> \
  --archive-done --json
```

Done-item handling flags (mutually exclusive):

- `--archive-done`: create completed items in Linear and immediately archive them via `issueArchive`, preserving history without consuming active Free-tier quota.
- `--skip-done`: omit completed items from Linear issue creation and record the skipped count in the Linear project description.

Optional flags shared by `plan` and `apply`: `--account SLUG`, `--api-key-env VAR`, `--manifest PATH`, and `--allow-over-free-limit` (for paid workspaces).

### 3. Apply the duplication to Linear

Running `apply` without `--apply` executes a safe dry run. Pass `--apply` to create Linear Projects and Issues:

```sh
keychain-secrets.sh exec linear -- pm migrate github-to-linear apply \
  --source ~/.local/state/pm-flow/github-export.json \
  --team-id <LINEAR_TEAM_ID> \
  --account <workspace-url-key> \
  --archive-done --apply --json
```

If `existing_linear_active + items_to_create_active` exceeds `250`, `apply` fails closed with `free_tier_limit_exceeded` unless `--allow-over-free-limit` is specified.

### 4. Switch `tasks.toml` and keep GitHub as backup

Both `plan` and `apply` return a `tasks_toml_snippet` that points `destination = "linear-personal"` at your Linear team while leaving your GitHub Projects boards untouched as a read-only backup (with a commented `github-projects` destination block you can keep as a secondary destination if desired). Inspect `pm task queue --json` before editing `tasks.toml` so pending updates are accounted for before cutover.

## Register custom tracking provider plugins

List every available tracking provider, its contract version, capabilities, and source:

```sh
pm task providers --json
```

PM Flow ships with two built-in providers:

| Provider | Capabilities |
| --- | --- |
| `github-projects` | `draft`, `link_issue`, `migrate_source`, `read`, `write` |
| `linear` | `archive`, `draft`, `link_issue`, `migrate_target`, `project_updates`, `projects`, `read`, `write` |

Third-party packages can add providers (for example Jira, Shortcut, or Plane) without modifying `pmflow/` by advertising an entry point in the `pmflow.tracking_providers` group:

```toml
[project.entry-points."pmflow.tracking_providers"]
my-provider = "my_package.pmflow_plugin:PLUGIN"
```

Each entry point must resolve to a `pmflow.task_provider.ProviderPlugin` instance (or a zero-argument callable returning one) implementing `version = 1`, `connect`, and optional `validate_destination`, `capabilities`, `description`, and `error_prefix`. Entry-point discovery is defensive: a broken or conflicting plugin never blocks built-in providers and is reported under `warnings` in `pm task providers --json`.
