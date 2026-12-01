# FLOW.md — project lifecycle

Single source of truth for project states, PM session states, events, owners and invariants that the pm-flow plugin implements. Instructions given to the in-session agent (CLAUDE.md, agent or skill definitions) should point here instead of restating it. See §5 for what is specified but not yet implemented.

Owners: `hook` (`bin/pm-hook`, deterministic), `pm` (the CLI; every `.pm-state.json` write, from `pm` or a hook, goes through `pmflow/state.py`, locked and atomic), `journal worker` (`pm journal run` and day close, detached), `in-session agent` (the main session, a skill it runs, or a subagent it spawns for judgment), `user`.

## 1. Project states

State is `health.status` in `.pm-state.json` (the v3.0 shape). Every change goes through `pm update-health`; nothing changes status automatically (the digest shows "idle N d (usual gap M d)" and stops there).

| From | To | Who | When |
|---|---|---|---|
| — | `active` | `pm scaffold` run by the in-session agent | E16 project init |
| `active` | `blocked` | in-session agent (`pm update-health --status blocked`), with the blocker in `health.blockers` | E17, blocker confirmed with the user |
| `blocked` | `active` | in-session agent (`--clear-blockers`) | blocker resolved |
| `active` | `stale` | user, by hand | never automatic |
| `active`, `blocked`, `stale` | `completed` | in-session agent after the user confirms (`--status completed --completion 100`) | E19 project close |
| `completed` | `archived` | user, by hand (`pm update-health --status archived`, already accepted) | until an archive flag exists |

`completed` and `archived` projects never resolve as the bound project. `oncall/`, `_templates/`, `meta/` and dot-directories are never projects; a nested oncall incident with its own `.pm-state.json` is.

## 2. PM session states

A PM session is `current_session` in `.pm-state.json`. Claude sessions attach to it through claims in plugin data keyed by session id: the hook stdin `session_id` equals `CLAUDE_CODE_SESSION_ID` in the Bash tool, so hook-opened and agent-opened sessions share one claim. Each claim records `CLAUDE_PID` for liveness only. The state file never carries multi-session bookkeeping.

| State | Meaning | Enter by | Leave by |
|---|---|---|---|
| none | `current_session` is `null` | — | explicit or lazy open |
| `open` | one Claude session attached | `pm session-start` (E6) or lazy open (E2, E3) | last attached session ends, or sweep |
| `attached` | a second Claude session joined the same open session | `pm session-start` or lazy open while open; never closes the first. If the PM session was closed under an attached claim, the next bind opens a new one and reports `reopened` | its own SessionEnd detaches it |
| `closed` | history entry appended by `pm session-end`; commits counted from hook events (`git commit` for the bound repo; list-shaped legacy values keep their items as `commit_details`), duration from timestamps; `total_commits` and `total_time_minutes` updated | E5 (last attached) or E7 | — |
| `auto-closed` | `pm session-start` found an open session with no live claim; summary `[auto-closed]`; same close path as `closed` | E6 outside a SessionStart | — |
| `swept` | SessionStart found a claim whose recorded `CLAUDE_PID` is dead; closed through the same path, ending at the claim's last sign of life (the later of `last_seen` and the transcript mtime, else when the claim began) instead of now, and queued for journaling | E1 | — |
| `abandoned` | a long-open session nobody ended; history entry summary `[abandoned]`, duration 0, no time counted, `last_activity` untouched, commits still added to `total_commits`; no journal job | `pm close-abandoned --older-than DAYS` or `pm session-end --abandoned` | — |

Every close of a Claude session that has a transcript and a bound or candidate project queues a journal job (E10, `journal.enqueue_claim`); the worker then applies the prompt rule (a bound session needs one human prompt, a candidate-only one three). SessionEnd never fires on kill, crash, closed pane or reboot; the sweep is the recovery. The first open of a project on a local day (E2, E3 or E6) records an Unstarted → In Development proposal in the day ledger; E1 shows it in shadow and nothing applies it.

## 3. Events

Hooks are registered for three events (SessionStart, PostToolUse, SessionEnd); everything else is a `pm` command or an in-session step. Hooks return at once when `PM_HEADLESS=1`, `CLAUDE_AUTO_TITLE_INTERNAL=1` or `CONFIG_DRIFT_REVIEW_CHILD` is set, or `PM_DEPTH` > 0.

### 3.1 Deterministic (hook, `pm`, workers)

| # | Event | Trigger | Action | Owner | Writes |
|---|---|---|---|---|---|
| E1 | SessionStart | any source (`startup`, `resume`, `compact`, `clear`) | write the claim for `session_id` with `CLAUDE_PID`; `pm resolve <cwd>`; sweep claims whose recorded `CLAUDE_PID` is dead (close + queue); day close for every project whose newest day ledger is older than today (E11); `gh pr view --json state,mergedAt` on `links.pr` and propose Completed when merged; drain the queue detached; print the digest (≤ 2,500 chars: status, last focus, links, corrections as labelled quotes, pending drafts, verdicts and transition proposals, failed jobs, hook error count, ambiguity). Unresolved and no errors: silent | hook | `claims/`, `projects/<name>.json`, `queue/`, `errors.jsonl`; `.pm-state.json` through `pm` on sweep |
| E2 | PostToolUse `Bash` | successful command whose first token (after env prefixes and wrappers such as `env`, `time` or `rtk`) is `git` or `gh`, repo from `-C`/`-R`/`--repo` else cwd, matching the bound or candidate project: under the project folder, the claim's repo (any worktree of it, or, on GitHub only, the same `origin`), or the project's repo links (matched as in I8 rule 3, also for a `links.repository` that rule does not use because of `;` or `@`, or a `links.repository` that is the repo's local path or names its `origin`'s `owner/name`); `-R`/`--repo` is matched by `owner/name` only; a repo on another project's ticket branch never matches | `git commit`/`git push`/`gh pr create`: lazy open. `gh pr create`: `links.pr` from the URL in stdout, `progress` item in the day ledger, In Review proposal (shadow). `gh pr merge` on `links.pr`: merge item, Completed proposal. `async: true` | hook | `claims/`, `projects/`, `days/<project>/<date>.json`; `.pm-state.json` through `pm` |
| E3 | PostToolUse `Write`\|`Edit` | `tool_input.file_path` under the candidate project dir | lazy open. `async: true` | hook | as E2 |
| E4 | PostToolUseFailure | not registered | nothing runs | hook | nothing |
| E5 | SessionEnd | CLI exit | detach; if last attached: `pm session-end` (commits, duration). Queue a journal job with `journal.enqueue_claim` (the one queue rule, shared with the sweep): the claim has a transcript and a bound or candidate project. The worker then decides: a bound session needs ≥ 1 human prompt, a candidate-only one ≥ 3. ≤ 1.5 s; drain spawned with `start_new_session` | hook | `claims/`, `projects/`, `queue/`; `.pm-state.json` through `pm` |
| E6 | `pm session-start <dir> --focus` | an in-session agent or skill, or by hand | claim for `CLAUDE_CODE_SESSION_ID` (with `CLAUDE_PID`); open or attach; set focus; increment `total_sessions`; auto-close a dead open session (§2); first open of the day → In Development proposal | `pm` | `.pm-state.json`, `claims/`, `projects/`, `days/` |
| E7 | `pm session-end <dir> --summary [--todos]` | an in-session agent or skill, or by hand | close when last attached, else detach only; the claim ends here, so the session is queued for journaling here (E10) | `pm` | `.pm-state.json`, `claims/`, `projects/` |
| E8 | `pm update-links`, `pm update-health` | in-session agent or user | locked write (`flock`, re-read, temp file, `os.replace`) | `pm` | `.pm-state.json` |
| E9 | `pm resolve`, `pm digest`, `pm doctor`, `pm journal status`, `pm ticket status` | anyone | read-only; `doctor` merges the structure audit with state checks: hook errors, stale BM index, unresolved sessions with commits, no-ticket-no-exception projects, gate agreement rate | `pm` | nothing |
| E10 | `pm journal run` / `status` / `retry <id>` / `drop <id>` / `owns <dir>` | E1 and E5 drains, or by hand | per job: slice transcript at complete lines, skip seen `uuid`s, reduce and redact, split into chunks (below), run the locked-down child of I6 once per chunk and read `structured_output` (`log` sections + `items[]` of kind `decision\|correction\|blocker\|action\|progress`, source `human\|agreed\|agent`, quotes), Python validates (strings redacted with `transcript.redact`, markdown neutralized) and applies with a per-step ledger that also keeps the model result and the uuids it saw, so a retry never calls the model twice and marks only those uuids seen. The job carries `bound`, `candidate` and `day` (the local date the session ended; retries keep it). The worker drains until the queue is empty. A worker that dies on a job costs it an attempt; two attempts, then it waits in `failed/` (digest line, `pm journal retry\|drop`). A daily model budget leaves jobs queued, never dropped. Oncall incidents are never journaled | journal worker | `implementation-log.md` (the worker creates the day entry and its sections; `pm` owning the skeleton is not implemented, §5), `days/<project>/<date>.json` (deduped by text hash; items that qualified for Basic Memory but had no mapped project are marked `bm: unmapped`), Basic Memory `decisions/` and `learnings/` for human `decision`/`correction` items passing the quote check (I3) and the mechanics filter, `seen-uuids/`, job ledger, cost file, `errors.jsonl` |
| E11 | Day close | first SessionStart on a later day, or `pm day close` | per project with a day ledger: build one comment from the ledger; grade it (I3); re-check the carve-out at post time under a per-ticket `flock`; outcome: aligned + `ticket_autopost=aligned` → post; aligned + `shadow` → "would post" in the digest; not aligned → draft, with the ticket's last comments fetched as untrusted data for voice. Empty ledger → nothing. Transition proposals from E2 are surfaced here, never applied in v1 | journal worker | `drafts/`, post record under the ticket lock, the ticket comment (adapter) |
| E12 | `pm ticket confirm\|edit\|drop <id>` | user; `confirm*` and `edit*` are permission `ask` rules | post or discard a draft | user through `pm` | ticket comment, `drafts/` |
| E13 | `pm ticket verdict <id> ok\|bad` | user, on a "would post" | record the judgment; `aligned` mode is enabled only after ≥ 1 week of verdicts and the user's explicit go | user through `pm` | plugin data |
| E14 | `pm correct --wrong --right --context`, `pm supersede <permalink> --by` | in-session agent or user | search by subject and hash, then `bm tool write`/`bm tool edit` with frontmatter (`type`, `project`, `status`, `superseded_by`); unmapped `bm_project` → kept in the day ledger, no BM write | `pm` | Basic Memory notes |

Ticket adapter (planned, not implemented): a Shortcut REST adapter that would read `SHORTCUT_API_TOKEN` from the environment. Shortcut would be one adapter among others; the flow does not depend on it (`ticket_adapter` defaults to `none`).

### 3.2 In-session (judgment; every state write goes through `pm`)

| # | Event | Trigger | Steps | Owner | Writes |
|---|---|---|---|---|---|
| E15 | User wrap-up | "done", "bye", "wrap up", or a wrap-up skill | ask summary, blockers, next focus; `git status` and offer to commit; update `README.md` status and goals; `pm session-end --summary`; `pm day close`; report duration, commits, docs, ticket outcome from the digest. The log entry, BM notes and the comment come from E10/E11 | in-session agent | `README.md`; the rest through `pm` |
| E16 | Project init | "new project", or an init skill | gather name, description, goals, category; `pm scaffold` under a `projects_roots` entry (source repos live elsewhere, linked through `links.source`/`links.repository`: `pm scaffold --only <name>` from inside the repo or with `--source <path>`, later `pm update-links`); `bm_project` label set by `pm`; 2–5 README tags, reusing existing ones first; ticket gate as in E20; confirm | in-session agent | project files through `pm`; `README.md` tags |
| E17 | Mid-session checkpoint | a checkpoint request, a blocker, a scope change, a decision | `pm update-links --branch [--pr]`; blocker → `pm update-health --status blocked` and ticket → Blocked (standing approval, own linked ticket); decision or correction → `pm correct` when the user stated it, else leave it to the journal; ticket comment never here | in-session agent | through `pm`; ticket state (adapter) |
| E18 | Project status | a status request (one project, all, or health) | `pm digest`/`pm doctor`; BM search by subject, `build-context` only on a found note; report; README vs state drift reported, never auto-fixed | in-session agent | nothing |
| E19 | Project close | a close request | confirm outcome, decisions, learnings with the user; `README.md` → Status: Completed; `pm update-health --status completed --completion 100 --clear-blockers`; ticket → Completed (adapter, after the user's confirmation); durable outcome through `pm correct`/`pm supersede` or an existing subject note; the log entry comes from E10; a "Project closed" note is not implemented, §5 | in-session agent | `README.md`; the rest through `pm` and the adapter |
| E20 | Session start for project work | project name, "work on", "continue", "resume", or a start skill | read the E1 digest (ask which project when ambiguous; never list all projects); `bm` reads routed by `bm_projects`; ticket gate: linked → report the ticket id; none + non-exempt → the main session creates one through the ticket adapter (title confirmed by the user) then `pm update-links --ticket`; none + exempt → `**Ticket:** none — exception: <class>` once in `README.md`; `pm session-start --focus` | in-session agent | `README.md` exception line; the rest through `pm` |
| E21 | Optional Planning with Files (PWF) handoff | user runs `/pm-flow:plan-pm <task>`; requires both Claude Code plugins | with the bundled `pm`, run `resolve --json` from the current directory and show the `digest` only for an unambiguous project; pass the task unchanged to `planning-with-files:plan`. If PM context is unavailable or `PWF_PLAN_ROOT` is nonempty or cannot be checked, offer PWF alone. If PWF is unavailable, explain why and do not emulate it | in-session agent; PWF owns planning | no PM state or plan edits by the handoff; normal `pm` resolver cache may update |

Exempt from tickets: local machine and personal tooling, personal side projects, oncall incidents (follow-ups do get tickets). Everything else needs one; when unsure, ask.

E21 does not bind the Claude session or change the plan root. PWF selects, creates and attests its own plans (`task_plan.md`, `findings.md`, `progress.md`); the PM `workplan.md` remains separate. E3 may still observe a later eligible PWF edit. The handoff stores no link between the plan and the PM project or session, and there is no PWF-to-PM sync.

### 3.3 Journal worker: knobs and formats

| Env var | Meaning | Default |
|---|---|---|
| `PM_FLOW_CLAUDE` | the `claude` binary the child runs | `claude` |
| `PM_FLOW_JOURNAL_MODEL` | child model | `sonnet` |
| `PM_FLOW_JOURNAL_BUDGET` | `--max-budget-usd` of one child run | `1.0` |
| `PM_FLOW_JOURNAL_DAILY_USD` | model spend per local day; once reached, jobs stay queued until the next day (shown by `pm journal status` and the digest) | `5` |
| `PM_FLOW_BM_WRITES` | `1` lets the worker and `pm correct` write Basic Memory notes | off |
| `PM_FLOW_BM` | the `bm` binary | `bm` |
| `PM_FLOW_BM_CONFIG_DIR` | when set, exported to `bm` as `BASIC_MEMORY_CONFIG_DIR`; otherwise `bm` inherits the environment | unset |
| `PM_BM_PROJECTS` | `label=project` pairs mapping `bm_project` | `personal=main,work=main` |
| `PM_PROJECTS_ROOTS` | project roots, separated by `os.pathsep` (`:` on Linux and macOS) | `~/projects` and `~/projects-work` |
| `PM_FLOW_DATA` | plugin data directory (claims, queue, day ledgers, drafts, cost file) | `$XDG_STATE_HOME/pm-flow`, else `~/.local/state/pm-flow` |

`PM_PROJECTS_ROOTS` and `PM_BM_PROJECTS` override the plugin options `projects_roots` and `bm_projects`. Each option comes from the first source with a non-empty value: that variable (a set but empty `PM_BM_PROJECTS` maps nothing); `CLAUDE_PLUGIN_OPTION_<KEY>`, which Claude Code sets for hook processes only; `pluginConfigs["pm-flow@<marketplace>"].options` in `settings.json` under `CLAUDE_CONFIG_DIR`, else `~/.claude`; the default. In the plugin option and the settings file `projects_roots` is a comma-separated string or an array, `~` is expanded and relative entries are dropped. The settings file is only read; if it is unreadable, invalid, of an unexpected shape or has more than one `pm-flow@` entry it is ignored and `pm resolve` warns; it also warns when a `projects_roots` plugin value it consults has no absolute path (the digest does neither).

Day entry in `implementation-log.md`, newest first right after `## Sessions` (the session template comment below it is never touched):

```
### Day: YYYY-MM-DD

#### Focus
#### Decisions
#### Discoveries
#### Action items
#### Notes
```

Bullets are appended under each section and skipped when their normalized text is already in that day's entry. The write runs under the project's state lock and goes through a symlinked log to its target.

`pm journal owns <PROJECT_DIR>` tells an in-session agent whether it may write `implementation-log.md`: exit 0 when this Claude session (`CLAUDE_CODE_SESSION_ID`) has a claim, live or already ended, bound to that project (realpaths compared) with a transcript, outside oncall, i.e. the journaler will log the session there; exit 1 otherwise (no claim, unbound, candidate only, another project, no transcript, oncall); exit 2 when the session id is unset. One line says which case applied. It reads claims only: no refresh, no `queue/`.

Every path that ends a claim queues it through `journal.enqueue_claim`, which updates a session's queued or failed job in place: SessionEnd (the hook), `pm session-end` (`detach_info(on_ended=...)`), the sweep, from the hook or by hand with `pm sweep` (`on_swept`), and a bind that auto-closes a dead session (`on_ended`). `session-end --abandoned` and `close-abandoned` end no claim, and a rebind to another project keeps the claim alive, so none of those queue.

Chunking: the reduced transcript is split, in order, into consecutive chunks of at most `max_chars` (60,000) characters (`transcript.Slice.chunks`; a line is never split, one longer than the cap is clipped). Each chunk is one model call with its own result in the job's step ledger and its own `log`/`ledger`/`bm`/`seen` steps, applied oldest first; an entry belongs to the chunk of its last line, and a chunk's uuids are marked seen only after that chunk is applied. The chunk plan is fixed on the first run, so a retry, a transcript that grew, or a day boundary never re-sends or re-slices; the daily budget is checked before every call, and a capped job keeps its finished chunks and resumes at the next. At most `MAX_CHUNKS` (5) chunks are sent per job: older ones are omitted, their uuids marked seen and the day entry's Notes say so. Splitting on compaction boundaries instead of size is not done.

Queue rule: a Claude session with a transcript and a bound or candidate project gets a job (`journal.enqueue_claim`, called by SessionEnd and by the sweep for every swept claim, with the claim's end time deciding the day). The worker skips, without a model call, oncall projects, a project with no `.pm-state.json`, missing transcripts, an empty slice, a bound session with no human prompt and a candidate with fewer than three. Correction notes carry the gated sentence and its quotes only; model text is redacted before any write and Basic Memory skips items that talk about the tooling (I3's lexical filter).

## 4. Invariants

| # | Invariant |
|---|---|
| I1 | One writer per artifact: `.pm-state.json` → `pm` and the hooks, only through `pmflow/state.py` (`custom` is never touched by routine commands; the repo links `links.source`, `links.repository`, `links.repo_default` are set only by `pm scaffold` on a state file it creates, `pm update-links` and, carrying old repo links over, `pm migrate`, never by hooks); `implementation-log.md` → journal worker (it creates the day entry; `pm` owning the skeleton is not implemented, §5); `days/`, `drafts/`, `queue/`, `claims/` → hook and workers; Basic Memory `decisions/`, `learnings/` → journal worker and `pm correct`/`pm supersede`; `README.md`, `workplan.md`, `testing-plan.md` → in-session agent; ticket comment → day close or `pm ticket confirm`; ticket workflow state → in-session agent (Blocked, Completed after the user); In Development, In Review and Completed proposals only from E6/E2/E1 |
| I2 | At most one ticket comment per ticket per local calendar day, built once at day close, never from SessionEnd or from a per-session step |
| I3 | Autopost only when every sentence is grounded in `human` items: quotes ≥ 6 words, verbatim in that day's human text and absent from assistant or tool text, covering ≥ 60 % of the sentence's content tokens; lexical filter for mechanics (session, hook, context, agent, tool and file names) and secret/PII regex pass; carve-out holds at post time (own linked ticket, not support or incident per the adapter, no user comment that day on live re-read, no @-mentions). `agreed` and `agent` items never autopost |
| I4 | Only the user confirms or edits a draft (`Bash(pm ticket confirm*)`, `Bash(pm ticket edit*)` are `ask` rules); `aligned` autopost only after one week of verdicts and the user's go. Everything outside I3's class (free-form comments, replies, other people's tickets, support or incident tickets, ticket creation) needs per-instance approval |
| I5 | Hooks exit 0 within ~100 ms (SessionEnd ≤ 1.5 s), detach slow work, and count every caught error into `errors.jsonl`, shown in the next digest |
| I6 | The journal child is `claude -p --safe-mode --tools "" --strict-mcp-config --no-session-persistence --system-prompt <prompt> --json-schema <schema> --max-budget-usd <cap> --model sonnet`, an allowlisted env (HOME, PATH, USER, LOGNAME, LANG/LC_*, XDG_*, DBUS_SESSION_BUS_ADDRESS, CLAUDE_CONFIG_DIR) plus `PM_HEADLESS=1 PM_DEPTH=1`, an empty scratch cwd under the plugin data dir, 300 s timeout; its only output is `structured_output`, which Python validates against the schema; its text passes I3 before any shared system or Basic Memory write |
| I7 | Human text has three sources: `type: user` plain-text entries that are not `isMeta`, `isCompactSummary`, `isSidechain` or `toolUseResult`; `queue-operation` `enqueue` entries; AskUserQuestion answers in tool results. Stripped first: `<task-notification>`, agent hand-back frames, `<system-reminder>`, `<command-*>`, `<pasted_content>` blocks. Origin rule: only an entry whose `origin.kind` is `human` counts as typed (task notifications, cross-session frames, bash-mode output, compaction summaries and `claude -p` prompts carry none); an entry with no origin is non-human. The plugin's digest needs no stripping by hash: it arrives as an attachment entry, not as a user entry |
| I8 | Resolution applies three rules in order; active means not `completed`, `complete` or `archived`, and a project reachable by two paths counts once. (1) The nearest `.pm-state.json` ancestor under a project root; if it is inactive the cwd is unresolved and nothing else runs. (2) In a git work tree, the single active project whose `links.ticket` contains the branch's `sc-\d{5,}` ticket; several are ambiguous and nothing else runs; none falls through; a branch with no commit yet (a new repository or an orphan branch) cannot be read, so this rule does not apply there. (3) In a git work tree, the match is every active project that links its repository: its `links.source` (existing local path, `~` expanded, relative ignored) shares the cwd's git common dir, or its `links.repository` (network URL) has the host and path of one of the repo's remotes' fetch or push URLs, as stored or as rewritten by `insteadOf` (protocol, user, port, query and `.git` ignored; only the repo name is case-sensitive; a `links.repository` with `;` in its path or `@` after the host, in path, query or fragment, is not used). One match resolves. Several projects linking one repository is normal: exactly one of them with `links.repo_default` `true` settles it, and rule 2 still wins over that default; with none or more than one, the cwd is unresolved, all matches are shown (`pm resolve` also prints the `update-links` commands that settle it). Rules 2 and 3 see only projects directly under a project root; nested projects take part in rule 1 only. A failed git call never narrows the matches: an unanswered branch lookup leaves the cwd unresolved (`git did not answer`), and a failed repository lookup in rule 3 matches nothing. Anything else is unresolved and shown, never guessed (after an unmatched ticket the reason stays `no active project for sc-N`) |
| I9 | Workflow transitions come from verified events only (E6, E2, E1); In Development, In Review and Merged are proposed in v1, never applied; Completed needs the user |
| I10 | Day keys use the local timezone; `.pm-state.json` keeps the v3.0 shape; `migrate`, `scaffold`, `trim`, `full`, `audit` stay byte-for-byte in `pmflow/legacy.py` and are never called from hooks; two exceptions: `migrate` keeps `links.source` and `links.repo_default` when an old state file has them, and when `scaffold` has a repo link to record (`--source`, or one detected from the cwd for a single `--only` project, whose repo overlaps no project root and does not hold the home directory) it adds it to the state file it creates and prints one line (with `--source` and an existing state file, only a line pointing to `update-links`) |
| I11 | Basic Memory routing is `bm_project` mapped through `bm_projects` (sources in §3.3; default `personal=main,work=main`); an unmapped label means no BM write; every write searches by subject and hash first and edits an existing note over creating one |
| I12 | Oncall incidents resolve as projects but are never journaled and never get a ticket comment |

## 5. Not yet implemented

- Day close (E11), the ticket adapter and `pm ticket ...` (E12, E13), `pm doctor` and `pm day close`. The grounding gate they depend on (`pmflow/gate.py`, I3) is implemented.
- Workflow transition proposals (In Development, In Review, Completed) and the day-ledger proposal records of E1, E2 and E6, and E1's `gh pr view` merge detection. Nothing in the code proposes or applies a ticket transition.
- PR events beyond the link: on `gh pr create` the hook records the PR URL in `links.pr` only; there is no `progress` item in the day ledger. `events.py` parses `gh pr merge`, but `bin/pm-hook` ignores it.
- Parts of the E1 digest: `pmflow/digest.py` prints status, session, focus, links, idle gap, hook error count, journal failures and budget, ambiguity and swept sessions. Corrections as labelled quotes, pending drafts, verdicts and transition proposals are not produced.
- Searching by subject and editing an existing note (`bm tool edit`) before writing a new one; today only the `pm_hash` dedupe.
- `pm` owning the day skeleton of the implementation log (the worker creates it today).
- A `close` job kind and its "Project closed" note (E19): no producer exists yet.

## 6. Adopting pm-flow next to existing instructions

If your own CLAUDE.md, agents or skills already describe session tracking, ticket comments or Basic Memory writes, give each rule one owner from the tables above and delete the duplicate: hooks and the `pm` CLI own anything deterministic (session open and close, `.pm-state.json`, claims, queues); the in-session agent owns judgment steps (E15 to E20); the journal worker owns the log entry and durable notes. Where two sources disagree, this file wins.
