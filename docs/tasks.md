# Task queue

The load hub decides when a heavy command may run. The task queue sits on top of it: you put many tasks from
several repositories into one queue, and a daemon works through them unattended, as fast as the hub lets it,
never more than the machine can take. Each task gets its own git worktree and its own `claude -p` executor; the
result is checked, landed by the project's rule, and anything that needs the owner lands in an inbox.

## Parts

| Part | Role |
|---|---|
| `agenthub task …` | The CLI: `add` (one task, or a batch with `--from FILE.jsonl`, one JSON object per line), `ls`, `show`, `cancel`, `answer`, `inbox`, `pause`, `resume`. It writes to the queue's SQLite database (WAL) directly; there is no socket. In a batch a line may carry `"key": "name"`, and a later line of the same file may name it in `after` next to task ids, so the parts of one big task go in at once: `{"key": "api", …}`, then `{"after": ["api"], …}`. |
| `agenthub tasks serve` | The dispatcher, one per machine (a `flock` on `<state_dir>/dispatcher.lock`; a second one exits with status 78 and a message). |
| `agenthub-tasks.service` | Runs the dispatcher. `agenthub install` writes and enables it, and starts it only when the tasks config exists (`ConditionPathExists=` keeps it off at boot otherwise); `agenthub uninstall` removes it. The unit carries the `PATH` of the shell that ran `agenthub install`: the user manager's own `PATH` rarely has `~/.local/bin`, where `claude` and `agenthub` usually live; run `agenthub install` again after the `PATH` changes. |

## States

```
queued ──> running ──> merging ──> done
   ^  │       │           │
   │  │       ├─> needs_owner (a question, or a landing lost to a moving base) ── task answer ──┐
   │  │       └─> failed                                                                        │
   │  └─> failed (a dependency failed or was cancelled)                                         │
   └────────────────────────────────────────────────────────────────────────────────────────────┘
any state that is not done or failed ──> cancelled (task cancel)
```

A task is ready when it is `queued` and every task it depends on is `done`. A queued task whose dependency ended
`failed` or `cancelled` can never start: on the next tick it fails with the reason `dependency T<n> failed` (or
`cancelled`) and a line in the inbox, and so do the tasks that wait for it. Such a failure is not counted by the
quality stop: the one real failure already is. Ready tasks start by priority, then by the time they were added;
projects mix freely. Classes and aging between projects are the hub's job: the executor's session gets the class of
the project's path from the hub config.

## How a task runs

Every 5 seconds the dispatcher looks at the queue. Unless it is paused, it starts ready tasks while fewer than
`max_running` executors run: the task moves `queued > running` in one compare-and-set, and a worker thread runs:

1. **Executor.** A worktree `<repo>/.agenthub/worktrees/T<id>` on branch `agenthub/T<id>-<slug>` from the project
   base, and `claude -p` with the brief, through `agenthub run --session task-<id> --kind agent --wait <task_timeout>`.
   It waits in the hub's queue like any heavy command, at most `task_timeout`: when the wait expires the hub sheds
   it (exit 75) and the task goes back to the queue without spending an attempt; the whole step (wait and run) is
   stopped after twice `task_timeout`. A task's worktree must be the top of a git worktree: a folder inside the
   owner's checkout never counts, so the queue never commits or lands the owner's own work. The executor changes
   no git history (it does not commit, rebase or push): when it answers `done`, the queue commits
   every tracked file it changed and the new files it lists in `files`; other untracked files (caches, build
   output) stay out and are named in the summary. The executor and its checks run with `AGENTHUB_TASK=<id>` in
   their environment: no one sits at a terminal for them, so a hook that waits for the user (a Stop hook that
   lingers to wake the session later) should return at once when it is set, or `claude -p` waits for it before
   it exits.
2. **Check.** The task's check (or the project's) runs in the worktree, also through the hub.
3. **Landing** (`merging`), one at a time per repository: by the project's `mode`.
   - `branch` (default): the task is `done` with `kept` in its result (`agenthub task show` prints it), the
     inbox gets "T<id> branch ready: `<branch>` …", and the worktree is removed while the branch stays for the
     owner to merge. A task that depends on it starts from the base branch and does not see the kept branch: for
     a chain of tasks that build on each other use `push` mode.
   - `push`: rebase onto `<remote>/<base>`, run the project check, push `HEAD` to the base. A landed task keeps
     the range of commits it added (`<remote>/<base> <old>..<new>` in its result); its worktree and branch, and
     those of its merge tasks, are removed.

What each outcome does:

| Outcome | Next |
|---|---|
| executor done, check passes | `merging`, then landing |
| executor done, check fails | like failed, with the check's tail |
| question | `needs_owner`, the question in the inbox |
| failed, timeout | attempt + 1; while attempts < `max_attempts` (2): back to `queued` with the failure and the log tail appended to the brief; then `failed` and a line in the inbox |
| usage limit | back to `queued`, attempt not spent; no new task starts until the reset time the executor reported (30 minutes when it gave none, at least 1 minute when it is already past) |
| shed by the hub (exit 75) | back to `queued`, attempt not spent |
| refused by the hub (exit 69, or 2 for an unknown kind) | `failed`, the dispatcher pauses: the hub config needs a fix |
| landed | `done` |
| branch kept (mode `branch`) | `done`, the branch waits for the owner |
| landing check fails | like failed (the next attempt sees the check output) |
| landing check shed by the hub | stays `merging`, landed again no sooner than 60 seconds later |
| push rejected twice because the base moved | stays `merging`, landed again no sooner than 60 seconds later; after 3 such races `needs_owner` |
| rebase conflict | a merge task (below); the task waits in `merging` |

Only a worktree the queue made counts as a task's worktree: the top of a git worktree under
`<repo>/.agenthub/worktrees/`. A task whose recorded worktree is anything else (the owner's checkout, another
worktree, a plain folder) gets a fresh one, and landing refuses it, so the queue never commits or pushes the
owner's own work. A worker thread that dies on a task puts it back in the queue; the third death fails it.

### Conflicts: the merge task

When the rebase conflicts, the dispatcher adds a task of kind `merge` (`parent` = the task, same project, same
worktree and branch, title `merge T<id>`). Its brief is a spec for a human reader: the task's brief and summary and,
for every task of the same project that already landed and touched the conflicting files, that task's title,
brief, summary and the commits it added (`git log --stat` of its landed range) plus their diff of those files (at
most 400 lines): what both tasks must keep. It goes through the queue like any task, but the queue does the git
work itself:

1. A rebase left over from an earlier attempt is aborted; in `push` mode the base is fetched first; then the queue
   runs `git rebase <base>` in the worktree. A clean rebase finishes the merge task without calling `claude`.
2. On conflicts, up to 5 rounds: `claude -p` gets the brief plus the merger rules: the conflicted files of this
   round by name; edit them so the specs of both sides hold and no conflict marker lines (`<<<<<<< `, `=======`,
   `>>>>>>> `, `||||||| `) remain; run no git command that changes history or the index state of the rebase (no
   commit, add, rebase, merge, reset, checkout, push). The queue then checks the files for marker lines (any left:
   the merge task fails with their names), stages them and runs `git rebase --continue`; new conflicts start the
   next round. Still conflicting after 5 rounds: failed.
3. A question, failure, usage limit, shed, refusal or timeout from `claude` aborts the rebase (the worktree is
   clean again, so the next attempt starts from scratch) and is handled like the same outcome of any task.

When the merge task is done (its files are the diff of the branch against the base), the original task is landed
again; when it fails, the original fails too. A conflict that comes back after `max_attempts` merge tasks fails the
original.

## Cancelling

`agenthub task cancel ID` marks the task `cancelled` at once. On the next tick the dispatcher stops its executor
or check if one still runs, and once nothing works on the task it removes the task's worktree and branch (once;
the task's `worktree` field is cleared then). A cancelled merge task leaves the worktree alone: it is its
parent's. A task cancelled while it lands is not stopped: a push already under way still goes through, and only
the state change after it is dropped.

## Pauses and the inbox

- **By hand:** `agenthub task pause` / `resume`. A pause stops only new tasks; running ones go on. It differs
  from `agenthub admissions pause`, which holds every heavy command on the machine, live sessions included.
- **Usage limit:** a pause until the reset time; it lifts by itself (or `task resume`).
- **Quality stop:** after a work task fails, if `fail_limit` (3) of the last `fail_window` (10) finished tasks
  failed, the dispatcher pauses and says so. Tasks failed because a dependency failed do not count. A pause by
  hand or by quality stays until `task resume`.
- **Inbox:** everything that needs the owner (questions, branches ready, failures, pauses) is a dated line in
  `<state_dir>/inbox.md` and a desktop notification when `notify-send` is installed. `agenthub task inbox` lists the
  tasks waiting for the owner (questions and failures; a kept branch is a `done` task, it shows in `inbox.md` and in
  `agenthub task show`); `agenthub task answer ID "text"` appends the answer to the brief and queues the task again.

## Restarts

On start the dispatcher puts tasks left in `running` back to `queued` without spending an attempt; the worktree is
reused, and the executor is told an earlier attempt may have left work there. Before that it stops the task's hub
runs that are still alive in their own scopes, so a new executor never shares the worktree with an old one. A worker
thread that dies on an error (a locked database, a bug) puts its task back to `queued` the same way, with an event
that says so. Tasks in `merging` stay there and are landed again (or keep waiting for their merge task). On
`SIGTERM` running steps get 60 seconds to finish; then the dispatcher sends `SIGTERM` to the executors and checks
still running and gives them 20 seconds. A task whose step ended because of the stop goes back to `queued` (a
landing stays `merging`) without spending an attempt. The unit uses `KillMode=mixed` and `TimeoutStopSec=120`, so
systemd signals only the dispatcher and leaves the stopping of the executors to it.

## Config: `~/.config/agenthub/tasks.toml`

Separate from the hub config on purpose: every hook reads the hub config, and a typo in the task settings must not
break it. `$AGENTHUB_TASKS_CONFIG` points to another file.

```toml
[tasks]
max_running = 3        # executors at once; default: the size of the hub's `agents` pool, else 4
task_timeout = "45m"   # one executor run
fail_window = 10       # quality stop: look at this many finished tasks
fail_limit = 3         # ... and pause when this many of them failed
claude = "claude"      # the executor binary
agenthub = "agenthub"  # the hub client

[[projects]]
path = "~/work/app"
base = "main"
remote = "origin"
mode = "push"          # rebase, check, push to the base
check = "make test"
model = "sonnet"
effort = "medium"
priority = 1

[[projects]]
path = "~/work/site"   # mode "branch": every branch waits for the owner
```

A task's own `check`, `agent`, `model`, `effort` and `priority` win over the project's.

## Safety

- Executors run `claude -p` with `--permission-mode bypassPermissions` inside their worktree: give the queue only
  repositories and briefs you would hand to an unattended agent.
- Executors never bypass the hub: they run with `--kind agent`, and the kind takes a unit of the `agents` pool, so
  the pool size caps how many run at once on the whole machine. Add the kind to the hub config with a pattern
  that matches no command, so only an explicit `--kind agent` uses it:

  ```toml
  [pools]
  agents = 3

  [[kinds]]
  name = "agent"
  match = '(?!)'
  estimate = "600M"
  pools = ["agents"]
  ```

  The hub reads a new kind after `systemctl --user restart agenthub.service`. The restart drops the hub's queue:
  live sessions keep running and their waiting commands go on without the hub, so restart at a quiet moment.
- Landing in `push` mode never forces: a rejected push is retried after a fresh rebase, a conflict goes to a
  merge task, and nothing is pushed without the project check passing.
- The state folder (`~/.local/state/agenthub/tasks` by default) holds briefs, results and the executors' full
  output, so the queue creates it and its `logs/` folder with mode 0700, and `tasks.db`, the logs and `inbox.md`
  with mode 0600.
