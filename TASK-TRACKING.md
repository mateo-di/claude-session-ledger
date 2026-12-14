# Personal task tracking

Capture an outcome and its next step in PM Flow. Use its stable `PM-1`-style key to resume from another session, including after an interruption. The task database stores the local state and pending updates. Your configured tracking provider (GitHub Projects or [Linear](LINEAR.md)) shows each confirmed update when synchronization is enabled. Project documents and session journals continue to hold plans, decisions, and evidence.

The examples use the managed `~/.local/bin/pm-scaffold.py` launcher. In a source checkout, substitute its absolute `bin/pm` path.

## Set up a local scope

Create `${XDG_CONFIG_HOME:-$HOME/.config}/pm-flow/tasks.toml` as a regular file owned by your user. Use mode `0600` for the file and `0700` for its directory. Replace the example paths with existing directories you control. Omit repository entries you do not use. Include exclusions for all work roots. A repository entry uses its primary checkout and expected GitHub remote. PM Flow validates registered worktrees and checks effective paths, including symlink targets.

```toml
destination = "personal-pilot"
personal_roots = ["~/projects"]
excluded_roots = ["~/projects-work", "~/vscode-work"]
categories = ["research", "personal-ops"]
allowed_links = []

[[repositories]]
root = "~/vscode/my-personal-repo"
remote = "https://github.com/my-login/my-personal-repo.git"
```

Start from an allowed worktree. Use `--project <name>` when PM Flow cannot resolve a unique project folder. Outside Git, work under an allowed personal root and pass `--category` on each command. Start in `observe` and `paused`.

```sh
pm-scaffold.py task mode --hook-mode observe --sync-mode paused
pm-scaffold.py task find "Review restore flow"
pm-scaffold.py task start --title "Review restore flow" --next-step "Check the recovery fixture"
pm-scaffold.py task list --view open
pm-scaffold.py task status PM-1
pm-scaffold.py task queue --json
```

## Work from a task

- Search before starting another outcome. Use `task link <issue-url> --title ... --next-step ...` to reuse an eligible GitHub issue. Capture a new task with `task start` when there is no match. Use `--request-id` if a caller may retry the same capture.
- Pass `--client <client> --session <native-session-id>` to `start`, `link` or `resume PM-1` to bind the execution. Use `--execution <native-worker-id>` only for a verified child. `resume` changes the binding. Use `update PM-1 --state in_progress` to change the task state as needed.
- Record a result with `update PM-1 --progress --next-step "Check the second fixture"`. Set `--state blocked` with both `--blocker` and `--unblock`. Set `--state paused` with `--pause-reason`. A move to `in_review` or `done` requires `--evidence`.
- Use `list --view followup` for tasks due for follow-up and `list --view blocked` for blockers. Run `open PM-1` for the issue link or the Project URL and key. The Herdr task popup can recover work by the pane's native session on enabled personal profiles.

## Connect a private GitHub Project

Use a dedicated private, open Project owned by your personal account. From the trusted checkout that pins the integration login, verify the selected account and retrieve the Project ID and field IDs. GitHub requires `read:project` for these reads and `project` for writing. Grant access through account setup for the selected pin. [GitHub Projects API authentication](https://docs.github.com/en/issues/planning-and-tracking-with-projects/automating-your-project/using-the-api-to-manage-projects#authentication)

```sh
gh autoaccount exec --require-pin --expect-user my-login --verify-identity -- gh project view 1 --owner my-login --format json
gh autoaccount exec --require-pin --expect-user my-login --verify-identity -- gh project field-list 1 --owner my-login --format json
```

Create these Project custom fields with the exact names and types. PM Flow verifies them before sending changes.

| Type | Names and options |
|---|---|
| Text | Clave PM, Próximo paso, Bloqueo, Desbloqueo, Motivo de pausa, Evidencia |
| Date | Inicio, Último avance, Seguimiento, Revisar pausa, Cierre |
| Single select | Estado PM with Pendiente, En curso, En revisión, Bloqueada, Pausada, Terminada |
| Single select | Publicación PM with Incompleta, Confirmada |

Set `board_url` before any TOML table. Add `[github]` after the repository entries. Explicit field ID pins are optional. If you add `[github.field_ids]`, supply all 13 IDs under the keys `task_key`, `state`, `next_step`, `blocker`, `unblock`, `pause_reason`, `evidence`, `started_on`, `progressed_on`, `followup_on`, `pause_review_on`, `closed_on`, and `publication`.

```toml
[github]
login = "my-login"
owner = "my-login"
number = 1
project_id = "PVT_replace_with_Project_node_ID"
pin_cwd = "~/vscode/my-personal-repo"
```

Set `board_url = "https://github.com/users/my-login/projects/1"` for `task open` on drafts. Set the board configuration before capturing the tasks you intend to publish. Changes to the trusted policy can invalidate existing bindings or the provenance of queued updates. Inspect the local queue before changing policy or destination.

Turn off built-in automation that updates status or archives items during the pilot. Save operational views filtered to `Publicación PM` = `Confirmada`. Group or filter by `Estado PM`. Use a follow-up view on `Seguimiento` with `<=@today` and a recently completed view with a relative filter on `Cierre`. Check both filters in the pilot board. [GitHub Projects filters](https://docs.github.com/en/issues/planning-and-tracking-with-projects/customizing-views-in-your-project/filtering-projects)

## Tracking providers and plugins

PM Flow decouples the task synchronization engine from individual board backends through a versioned provider registry. Inspect installed providers, contract versions, declared capabilities, and any entry-point warnings with:

```sh
pm-scaffold.py task providers --json
```

Two providers are built in: `github-projects` and `linear`. Configure any non-legacy destination with `[[destinations]]` in `tasks.toml` (and optional `[project_destinations]` entries to route individual projects to specific destinations). When the default `destination` is defined in `[[destinations]]`, omit legacy top-level `[github]` and `board_url` settings so the default destination is unambiguous.

```toml
destination = "linear-personal"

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
```

External Python packages can register additional providers without editing `pmflow/` by publishing an entry point under the `pmflow.tracking_providers` group that resolves to a `pmflow.task_provider.ProviderPlugin` (or a zero-argument factory returning one). Malformed or colliding entry points are isolated and reported under `warnings` without affecting built-in providers.

See [LINEAR.md](LINEAR.md) for Linear credential setup, `tasks.toml` options, state and metadata mapping, Free-tier 250-issue limits, and non-destructive migration from GitHub Projects (`pm migrate github-to-linear`).

## Enable the pilot

From an allowed context, inspect the queue. Enable manual sync, capture an approved fixture task, then explicitly send it. Check the queue response and locate the card by `Clave PM`. Use a second fixture to exercise a linked issue.

```sh
pm-scaffold.py task queue --json
pm-scaffold.py task sync --check --json
pm-scaffold.py task mode --sync-mode manual
pm-scaffold.py task start --title "Pilot recovery check" --next-step "Read the confirmed card"
pm-scaffold.py task sync --json
```

Verify the check result shows the expected Project ID, field IDs, and `can_update: true` before sending. Use `task open <key>` with the key returned by the pilot capture.

The companion managed configuration uses the personal `features.pmTaskTracking.enabled` flag to load the Codex, Claude Code and OpenCode adapters and the Herdr popup. Start in observation. Use `task diagnose --json` to inspect the last observed event, route, and mode per client. It also reports a bounded count of unbound checkpoints and the latest timestamp. Measure coverage against an independent count of eligible tasks. Open the runtime's hook settings to check loading and trust when the client is unseen.

A verified native edit route can enforce a binding only when its individual `enforceCodex`, `enforceClaude` or `enforceOpenCode` flag and the CLI `--hook-mode enforce` are enabled. Use explicit capture for research and for routes whose execution or target cannot be correlated.

## Capture a native payload

Set `PM_HOOK_CAPTURE_DIR` to an absolute directory to record the native hook payloads. Capture is off by default. The hook creates the directory with mode 0700 only when it does not exist yet. Each event adds one JSON file with the client, the entry point, a UTC timestamp, and the payload, so unset the variable once the capture is done. Redaction works by zone. A tool response or result keeps no strings, and tool input keeps only paths. The rest of the payload keeps paths, pseudonyms of identifiers, and short enum-like words that contain no digits. Identifiers become pseudonyms keyed by a random `.salt` that the first capture writes into the directory, so they correlate only within one capture directory. A path is kept only when it looks like one, with the home directory shown as `~`. A path value that looks like a URL, carries `@`, `?` or `#`, or contains a long token-like run is redacted, and so is a dict key that does. Numeric identifiers are pseudonymized too. The path and enum rules are heuristics, so a short secret in a path segment or a digit-free word can still pass. Never commit `.salt` or `.salt.*`. Commit only reviewed JSON captures, and review every capture before it becomes a fixture. Every other string becomes `<redacted N chars>`, so no prompt, command or file content reaches disk. Use a captured file as a test fixture. Headless children stop at the guard and capture nothing.

## Pause and recover

Run `pm-scaffold.py task mode --sync-mode paused --hook-mode observe` from an allowed context. Pause waits on the writer's lock. Once the command confirms, another outbound attempt cannot start. Inspect `task queue --json` for the affected operation, latest attempt, and synchronization state. Keep the local task database and its queue together through cleanup or rollback.

Use `task sync --audit --json` to compare up to 20 previously confirmed cards with the board, even while synchronization is paused. It reads GitHub and records any conflicts locally. Run `task sync --audit <cursor> --json` with each returned `next_cursor` until the cursor is `null`.

If a create or link response was lost, run an authorized sync to reconcile the existing item by its exact correlation. A sync can adopt a single matching item. Missing or ambiguous results require review because the previous request may still have applied.

A conflicting remote change to a managed field freezes the projection. Run `task reconcile PM-1 --json` to compare the confirmed, local, and observed values. To publish the local state, pass its fresh `review_token` to `task reconcile PM-1 --keep-local <review-token>` and then run an authorized sync. To use a valid remote change, first record it through `task update` and inspect the conflict again. Changing the local revision or the remote observation expires the previous review. Keep priority and card ordering in the Project.

After a policy change that preserves the authorized board and account, resume the binding in a still-authorized scope and record a substantive checkpoint, such as an updated next step. The new revision captures the current policy. An identical update leaves the old provenance in place. Review any uncertain attempt before resuming sends. Use a distinct destination for a different board or account. Existing tasks and queued operations retain their original destination.

## Reconcile multiple private boards

Use `pm-scaffold.py portfolio --dry-run --json` to preview a read-only GitHub scan.
Create an owner-controlled `${XDG_CONFIG_HOME:-$HOME/.config}/pm-flow/portfolio.toml`
with the same permissions as `tasks.toml`. This separate file leaves the task policy
fingerprint and queued updates intact. Use a stable personal checkout for the pin.
Include only existing, private, open Projects owned by the pinned login and using
the 13 fields above.

```toml
version = 1
login = "my-login"
pin_cwd = "~/vscode/my-personal-repo"

[[destinations]]
number = 1
project_id = "PVT_first"

[[destinations]]
number = 2
project_id = "PVT_second"
```

Run `pm-scaffold.py portfolio --json` daily to refresh the private
`portfolio.json` in PM Flow's data directory. A complete scan replaces the snapshot
atomically. A configuration, transport or pagination failure exits nonzero and
preserves the previous snapshot. The JSON summary counts non-archived items,
overdue follow-ups and boards. Review each finding by board number, item ID and key.

The mirror binds confirmed cards with unique keys to their existing item and content
IDs, including cards without a marker. Missing cards and key conflicts remain visible.
Compare each changed card's saved `reference_values` with its latest `values`.
Further scans retain outstanding differences until they revert or you acknowledge
all reviewed field changes with `pm-scaffold.py portfolio --accept-fields TOKEN --json`.
Use the `review_token` from the saved snapshot. A new observation that differs from
that snapshot invalidates the token. Acknowledgment only updates the local field
baseline. Identity conflicts and proposals remain visible. For issues and canonical
PR evidence on cards in review, check the proposed action before changing the task.
Only the pinned owner's repositories qualify. The scan never creates cards, changes
GitHub fields or enqueues local task updates. Keep the task dispatcher enabled for
publishing approved local changes to its configured pilot board.

## Adopt an existing issue card

Run `pm-scaffold.py portfolio --json` first. Find the item ID of an open issue
from the pinned owner's repository on an enrolled private board. All PM fields
must be empty and the card must have no prior binding. Choose a unique key
outside the `PM-N` range. Archived duplicates, keys bound to missing cards,
existing local tasks for the issue and a paused dispatcher block adoption.

```sh
pm-scaffold.py portfolio-link-issue 2 PLAN-1 --item-id PVTI_example \
  --issue-url https://github.com/example/repo/issues/8 \
  --state pending --next-step "Review the fixture" --json
```

Choose `pending` or `in_progress`. Review the proposed card, field and value,
then repeat the same command with `--apply TOKEN` using its `review_token`.
Each token sends one field. Repeat the preview and apply pair for the key,
state, next step and finally `Confirmada`. Each step checks the previous
fields on GitHub. The command leaves the issue body and native Status alone
and never creates a card.

After the first send, finish this link before other portfolio writes.
Upgrade all clients before sending. During an active link, clients predating
`portfolio-link-issue` see a locked write. Do not use them to send or recover.
If an older scan drops the board signature, run `portfolio --json` again
with the updated client before resuming.
To resume, preview again with the same arguments. Keep `portfolio-write.json`.
If a write is uncertain, wait for it to settle and repeat the original command
with `--recover` in place of `--apply TOKEN`. Recovery only reads GitHub and
requires an exact match. If the card differs, stop and investigate without
resending. After publication, scan again and review the changes before
acknowledging the new baseline.

## Review a single portfolio change

Use `portfolio-update` only for an adopted, confirmed card with a unique non-pilot
key on an enrolled board. Keep `PM-N` items and issues already linked to local
tasks in the task outbox. The portfolio command checks both identity and key,
including archived duplicates. Review pending field changes before proposing edits.

First preview a single field. Check the board, key, item ID and proposed value.
Only the latest preview can be applied. Repeat the same arguments with its
`review_token` to send the change once.

```sh
pm-scaffold.py portfolio-update 2 IMP-00 --next-step "Review the fixture" --json
pm-scaffold.py portfolio-update 2 IMP-00 --next-step "Review the fixture" --apply TOKEN --json
```

Alternatively, preview `--state in_progress`. The state names match `task update`.
The board must already have the required supporting fields for the target state,
including evidence for review and for completing a draft. A linked issue can be
marked done only when GitHub reports it closed as completed, which serves as its
evidence. Done cards cannot be reopened here. Pausing the existing task dispatcher
also blocks new portfolio sends.
Next steps use plain text without URLs, local paths or credentials. The command
never changes issue bodies, sub-issues or other board fields.

A changed target or destination invalidates the review. The provider compares
the card again before sending and checks the full readback. These checks and the
mutation are separate requests, so avoid concurrent edits. After a
confirmed change, scan again and review the difference against the prior snapshot.
Never schedule `portfolio-update` as a background publisher.

On `mutation_uncertain`, stop. The private `portfolio-write.json` in the PM data
directory blocks new sends. Compare its item ID, field and proposed value with the
card on GitHub. Wait for the outstanding request to settle, then run
`pm-scaffold.py portfolio-update 2 IMP-00 --recover --json` with the affected
board and key. Recovery only reads GitHub. It marks the local record recovered
when the same card and all expected fields match. A mismatch leaves the attempt
frozen for investigation. Keep the record and never retry an uncertain mutation.

## Optional scheduler on Linux

After verifying manual sync and pause on the pilot, review the queue and use `pm-scaffold.py task mode --sync-mode auto --reviewed-queue`. A user timer can then invoke the same dispatcher. The service working directory must be an allowed context. If it is a personal non-Git directory, add an explicit `--category` to the invocation.

### `pm-task-sync.service`

```ini
[Unit]
Description=Synchronize PM Flow tasks

[Service]
Type=oneshot
WorkingDirectory=%h/vscode/my-personal-repo
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=%h/.local/bin/pm-scaffold.py task sync --automatic --json
```

### `pm-task-sync.timer`

```ini
[Unit]
Description=Schedule PM Flow synchronization

[Timer]
OnCalendar=*-*-* *:00/10:00
Persistent=true

[Install]
WantedBy=timers.target
```

Install the files in the user's systemd unit directory. Run `systemctl --user daemon-reload` and `systemctl --user enable --now pm-task-sync.timer`. Inspect runs with `journalctl --user -u pm-task-sync.service` and confirm results in the local queue. To roll back, pause synchronization before running `systemctl --user disable --now pm-task-sync.timer`. Each timer invocation respects the destination's current synchronization mode. [systemd timer reference](https://www.freedesktop.org/software/systemd/man/latest/systemd.timer.html)
