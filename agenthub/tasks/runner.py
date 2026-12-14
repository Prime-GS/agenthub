"""One task, one executor: headless `claude -p` in the task's own git worktree, started through the hub.

The worktree lives inside the project (`<repo>/.agenthub/worktrees/T<id>`, hidden by `.git/info/exclude`) on the
branch `agenthub/T<id>-<slug>`. The executor answers by a JSON schema (done, question or failed); the hub may shed
the run (exit 75) or refuse it (69, or 2 for an unknown kind). The full stdout and stderr of every attempt go to
`<state_dir>/logs/T<id>.log`.

A merge task (kind 'merge', in its parent's worktree and branch) does not touch git history either: the queue rebases
the branch onto the base itself, and only when that stops on conflicts it asks `claude -p` to edit the conflicted
files, checks them, stages them and continues the rebase, round after round.
"""
import dataclasses
import datetime
import json
import os
import re
import signal
import subprocess
import threading
import time

SCHEMA = {'type': 'object',
          'properties': {'status': {'enum': ['done', 'question', 'failed']},
                         'summary': {'type': 'string'},
                         'question': {'type': 'string'},
                         'files': {'type': 'array', 'items': {'type': 'string'}}},
          'required': ['status', 'summary']}
EX_TEMPFAIL = 75      # agenthub run: shed by the hub, wait expired or cancelled
EX_UNAVAILABLE = 69   # agenthub run: refused
EX_USAGE = 2          # agenthub run: unknown kind or pool
HUB_SAID = re.compile(r'^agenthub: (?:refused|unknown (?:kind|pool))', re.M)   # the client's own words, not the executor's exit
LIMIT_TEXT = re.compile(r'(usage|rate)[ _-]?limit|limit reached|too many requests', re.I)
LIMIT_WAIT = 1800
LIVE = {}                    # proc -> task id (or None): executors and checks running now, so they can be ended
LIVE_LOCK = threading.Lock()
GIT_TIMEOUT = 120
FETCH_TIMEOUT = 300
KILL_GRACE = 10
TAIL_LINES = 40
# a longer prompt goes through stdin: one argv string is capped at 128 KiB by the kernel
ARGV_PROMPT_MAX = 100_000
MERGE_ROUNDS = 5
CONFLICT_MARKERS = ('<<<<<<< ', '>>>>>>> ', '||||||| ')
STOP_TIMEOUT = 30


@dataclasses.dataclass
class Outcome:
    status: str          # 'done' | 'question' | 'failed' | 'timeout' | 'limit' | 'shed' | 'refused'
    summary: str = ''
    question: str | None = None
    branch: str | None = None
    worktree: str | None = None
    reset_at: float | None = None
    log: str | None = None
    files: list = dataclasses.field(default_factory=list)
    usage: dict | None = None


class GitError(Exception):
    pass


def git(cwd, *args, timeout=GIT_TIMEOUT):
    try:
        p = subprocess.run(['git', '-C', cwd, *args], capture_output=True, text=True, errors='replace',
                           timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise GitError(f'git {" ".join(args)}: no answer in {timeout}s') from e
    if p.returncode != 0:
        raise GitError(f'git {" ".join(args)}: {(p.stderr or p.stdout).strip()}')
    return p.stdout.strip()


def git_ok(cwd, *args):
    try:
        git(cwd, *args)
        return True
    except GitError:
        return False


def pick(task, project, key):
    """A task's own value beats the project's."""
    return task.get(key) or getattr(project, key, None)


def slug(title):
    s = re.sub(r'[^a-z0-9]+', '-', (title or '').lower()).strip('-')[:30].strip('-')
    return s or 'task'


def log_path(task, settings):
    d = os.path.join(settings.state_dir, 'logs')
    os.makedirs(d, mode=0o700, exist_ok=True)   # executor output may quote anything the repo holds
    return os.path.join(d, f'T{task["id"]}.log')


def write_log(path, title, argv, code, out, err):
    stamp = datetime.datetime.now().astimezone().isoformat(timespec='seconds')
    shown = ' '.join(a if len(a) < 200 else a[:200] + '…' for a in argv)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), 'a', encoding='utf-8') as f:
        f.write(f'== {stamp} {title}\n$ {shown}\nexit: {code}\n-- stdout\n{out or ""}\n-- stderr\n{err or ""}\n')


def tail(text, n=TAIL_LINES):
    return '\n'.join((text or '').rstrip().splitlines()[-n:])


# worktree

def exclude_worktrees(repo):
    common = git(repo, 'rev-parse', '--git-common-dir')
    common = os.path.join(repo, common) if not os.path.isabs(common) else common
    info = os.path.join(common, 'info')
    os.makedirs(info, exist_ok=True)
    path = os.path.join(info, 'exclude')
    text = open(path, encoding='utf-8').read() if os.path.exists(path) else ''
    if '.agenthub/' in (line.strip() for line in text.splitlines()):
        return
    with open(path, 'a', encoding='utf-8') as f:
        f.write(('\n' if text and not text.endswith('\n') else '') + '.agenthub/\n')


def base_ref(project, fetch):
    """`<remote>/<base>` when the task's work goes to the remote (mode 'push'), else the local base branch."""
    remote = getattr(project, 'remote', None)
    if remote and getattr(project, 'mode', 'branch') == 'push':
        if fetch:
            try:
                git(project.path, 'fetch', remote, project.base, timeout=FETCH_TIMEOUT)
            except GitError:
                pass  # offline: an older copy of the remote branch is still a base
        ref = f'{remote}/{project.base}'
        if git_ok(project.path, 'rev-parse', '--verify', '--quiet', ref + '^{commit}'):
            return ref
    return project.base


def is_worktree(path):
    """The top of a git worktree, not a folder inside one: a plain folder inside the owner's checkout must never pass
    for a task's worktree, or the queue would commit and push the owner's work."""
    if not path or not os.path.isdir(path):
        return False
    try:
        top = git(path, 'rev-parse', '--show-toplevel')
    except GitError:
        return False
    return os.path.realpath(top) == os.path.realpath(path)


def queue_worktree(path, project):
    """A worktree this queue made: the top of a git worktree under <repo>/.agenthub/worktrees/, never the owner's
    checkout or a folder in it."""
    root = os.path.join(os.path.realpath(project.path), '.agenthub', 'worktrees') + os.sep
    return bool(path) and os.path.realpath(path).startswith(root) and is_worktree(path)


def ensure_worktree(task, project):
    """(worktree, branch, base ref): the task's worktree when it is still there, else a new one."""
    repo = project.path
    exclude_worktrees(repo)
    wt = task.get('worktree')
    if not queue_worktree(wt, project):
        wt = os.path.join(repo, '.agenthub', 'worktrees', f'T{task["id"]}')
    if queue_worktree(wt, project):
        branch = git(wt, 'rev-parse', '--abbrev-ref', 'HEAD')
        return wt, branch, base_ref(project, fetch=False)
    base = base_ref(project, fetch=True)
    branch = task.get('branch') or f'agenthub/T{task["id"]}-{slug(task.get("title"))}'
    git(repo, 'worktree', 'prune')
    os.makedirs(os.path.dirname(wt), exist_ok=True)
    if git_ok(repo, 'rev-parse', '--verify', '--quiet', f'refs/heads/{branch}'):
        git(repo, 'worktree', 'add', wt, branch)
    else:
        git(repo, 'worktree', 'add', '-b', branch, wt, base)
    return wt, branch, base


# executor

def prompt_for(task, branch, check, reused=False):
    parts = [f'Task T{task["id"]}: {task.get("title") or ""}'.rstrip()]
    if task.get('brief'):
        parts.append(task['brief'])
    rules = ['Rules:',
             '- Work only inside the current directory: it is a git worktree made for this task.',
             f'- Stay on the current branch ({branch}). Do not commit, switch branches or push: when you answer '
             '"done", the queue commits every tracked file you changed and every new file you list in "files" '
             '(paths relative to this directory). Leave build output and caches out of "files".']
    if check:
        rules.append(f'- Before you finish, run the check `{check}`; it must pass.')
    rules += ['- If a decision of the owner is needed, do not guess: answer with status "question" and put the '
              'question in "question".',
              '- Answer with status "done" and a short summary when the task is complete, or "failed" with the '
              'reason when it cannot be done.']
    if task.get('attempts') or reused:
        rules.append('- An earlier attempt may have left work in this worktree; continue from it.')
    parts.append('\n'.join(rules))
    return '\n\n'.join(parts)


def run_bounded(argv, cwd, timeout, stdin=None, env=None, tid=None):
    """(exit code, stdout, stderr, timed out); on timeout the whole process group is stopped."""
    proc = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors='replace',
                            start_new_session=True, env=env)
    with LIVE_LOCK:
        LIVE[proc] = tid
    try:
        return bounded(proc, stdin, timeout)
    finally:
        with LIVE_LOCK:
            LIVE.pop(proc, None)


def bounded(proc, stdin, timeout):
    try:
        out, err = proc.communicate(stdin, timeout=timeout)
        return proc.returncode, out, err, False
    except subprocess.TimeoutExpired:
        pass
    out = err = ''
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass
        try:
            out, err = proc.communicate(timeout=KILL_GRACE)
            break
        except subprocess.TimeoutExpired:
            continue
    else:
        proc.kill()
        proc.wait()
    return proc.returncode, out, err, True


def terminate(procs):
    for proc in procs:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    return len(procs)


def stop_all():
    """SIGTERM to the process group of every executor and check still running (the dispatcher is stopping)."""
    with LIVE_LOCK:
        procs = list(LIVE)
    return terminate(procs)


def stop_task(tid):
    """SIGTERM to the process groups of one task's executor and checks (the task was cancelled)."""
    with LIVE_LOCK:
        procs = [proc for proc, owner in LIVE.items() if owner == tid]
    return terminate(procs)


def stop_hub_runs(task, settings):
    """Stops the hub runs of the task's session that outlived the dispatcher (best effort); how many it stopped."""
    session = f'task-{task["id"]}'
    try:
        p = subprocess.run([settings.agenthub, 'status', '--json'], capture_output=True, text=True, errors='replace',
                           timeout=STOP_TIMEOUT)
        status = json.loads(p.stdout) if p.returncode == 0 else {}
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return 0
    if not isinstance(status, dict):
        return 0
    ids = []
    for run in (status.get('runs') or []) + (status.get('queue') or []):
        if isinstance(run, dict) and run.get('session') == session and run.get('id') not in ids:
            ids.append(run.get('id'))
    stopped = 0
    for rid in ids:
        try:
            p = subprocess.run([settings.agenthub, 'stop', str(rid), '--reason', 'task queue restarted'],
                               capture_output=True, timeout=STOP_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired):
            continue
        stopped += p.returncode == 0
    return stopped


def remove_worktree(task, project, keep_branch=False):
    """After the task landed: its worktree and branch go (best effort); keep_branch=True removes only the worktree.
    Only a worktree this queue made is touched."""
    wt, branch = task.get('worktree'), task.get('branch')
    root = os.path.join(os.path.realpath(project.path), '.agenthub', 'worktrees') + os.sep
    if not wt or not os.path.realpath(wt).startswith(root):
        return False
    try:
        git(project.path, 'worktree', 'remove', '--force', wt)
        if not keep_branch and branch and branch.startswith('agenthub/'):
            git(project.path, 'branch', '-D', branch)
    except (GitError, OSError):
        return False
    return True


def last_json(text):
    for line in reversed((text or '').splitlines()):
        line = line.strip()
        if line.startswith('{'):
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                return obj
    try:
        obj = json.loads(text or '')
        return obj if isinstance(obj, dict) else None
    except ValueError:
        return None


def reset_time(text, now):
    m = re.search(r'\|\s*(\d{9,11})\b', text or '')
    if m:
        return float(m.group(1))
    m = re.search(r'resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*([ap]m)?', text or '', re.I)
    if m:
        hour, minute, half = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or '').lower()
        if half == 'pm' and hour < 12:
            hour += 12
        elif half == 'am' and hour == 12:
            hour = 0
        if hour < 24 and minute < 60:
            local = datetime.datetime.fromtimestamp(now).astimezone()
            at = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if at.timestamp() <= now:
                at += datetime.timedelta(days=1)
            return at.timestamp()
    return now + LIMIT_WAIT


def structured(res):
    so = res.get('structured_output')
    if isinstance(so, dict):
        return so
    text = res.get('result')
    if isinstance(text, str):
        m = re.search(r'\{.*\}', text, re.S)
        if m:
            try:
                obj = json.loads(m.group(0))
            except ValueError:
                return None
            if isinstance(obj, dict) and obj.get('status') in ('done', 'question', 'failed'):
                return obj
    return None


def is_limit(res):
    """A usage limit stops the session with is_error and subtype 'success'; an error_* subtype (max turns, an error
    during the run) is a failure even when its text mentions a rate limit."""
    if res.get('api_error_status') == 429:
        return True
    return bool(res.get('is_error') and res.get('subtype', 'success') == 'success'
                and LIMIT_TEXT.search(str(res.get('result') or '')))


def usage_of(res):
    if not isinstance(res.get('usage'), dict) and res.get('total_cost_usd') is None:
        return None
    usage = dict(res.get('usage') or {})
    if res.get('total_cost_usd') is not None:
        usage['total_cost_usd'] = res['total_cost_usd']
    return usage


def read_result(code, out, err):
    """The executor's answer as (status, summary, question, usage, reset_at)."""
    res = last_json(out)
    if res is None:
        if code == EX_TEMPFAIL:
            return 'shed', f'the hub did not run the executor (exit 75): {tail(err, 3)}', None, None, None
        if code in (EX_UNAVAILABLE, EX_USAGE) and HUB_SAID.search(err):
            return 'refused', f'the hub refused the executor (exit {code}): {tail(err, 3)}', None, None, None
        if LIMIT_TEXT.search(out + '\n' + err):
            return 'limit', tail(out + '\n' + err, 3), None, None, reset_time(out + '\n' + err, time.time())
        return 'failed', f'the executor gave no result (exit {code}): {tail(err or out, 5)}', None, None, None
    usage = usage_of(res)
    if is_limit(res):
        text = str(res.get('result') or '')
        return 'limit', text, None, usage, reset_time(text, time.time())
    so = structured(res)
    if so is None:
        if res.get('is_error') or res.get('subtype', 'success') != 'success':
            why = res.get('result') or res.get('subtype') or res.get('terminal_reason')
            return 'failed', f'the executor stopped: {why}', None, usage, None
        return 'done', str(res.get('result') or ''), None, usage, None
    status = so.get('status')
    summary = str(so.get('summary') or '')
    if status == 'question':
        return 'question', summary, str(so.get('question') or summary), usage, None
    if status == 'done':
        return 'done', summary, None, usage, None
    return 'failed', summary or f'the executor answered status {status!r}', None, usage, None


def commit_leftovers(task, wt, listed=()):
    """Commits changed tracked files and the new files the executor listed; other untracked files (caches, build
    output) stay out. Returns the untracked paths left behind."""
    git(wt, 'add', '-u')
    root = os.path.realpath(wt) + os.sep
    for path in listed or ():
        full = os.path.realpath(os.path.join(wt, str(path)))
        if full.startswith(root) and os.path.isfile(full):
            rel = full[len(root):]
            if not git_ok(wt, 'check-ignore', '-q', '--', rel):
                git(wt, 'add', '--', rel)
    if git(wt, 'diff', '--cached', '--name-only'):
        git(wt, 'commit', '-q', '-m', f'T{task["id"]}: {task.get("title") or ""}'.rstrip())
    return [line[3:] for line in git(wt, 'status', '--porcelain').splitlines() if line.startswith('?? ')]


def task_env(task):
    """The executor's and its checks' environment: AGENTHUB_TASK tells hooks they serve a queued task (no one waits
    at a terminal for them, so a Stop hook that waits for the user should return at once)."""
    return dict(os.environ, AGENTHUB_TASK=str(task['id']))


def hub_wait(settings):
    """`--wait` for `agenthub run`: a step waits in the hub's queue at most task_timeout (then exit 75, shed)."""
    return f'{max(1, int(settings.task_timeout))}s'


def process_bound(settings):
    """The whole step: the wait in the hub's queue plus the run."""
    return 2 * settings.task_timeout


def add_usage(a, b):
    if not a or not b:
        return a or b
    out = dict(a)
    for k, v in b.items():
        out[k] = out[k] + v if isinstance(v, (int, float)) and isinstance(out.get(k), (int, float)) else v
    return out


def ask_claude(task, project, settings, wt, text, out, label):
    """One `claude -p` through the hub in the worktree; fills out's status, summary, question, usage and reset_at.
    Returns the executor's stdout."""
    claude = [settings.claude, '-p']
    stdin = None
    if len(text) <= ARGV_PROMPT_MAX:
        claude.append(text)
    else:
        stdin = text
    claude += ['--output-format', 'json', '--json-schema', json.dumps(SCHEMA),
               '--permission-mode', 'bypassPermissions']
    for key in ('agent', 'model', 'effort'):
        value = pick(task, project, key)
        if value:
            claude += [f'--{key}', str(value)]
    argv = [settings.agenthub, 'run', '--session', f'task-{task["id"]}', '--kind', 'agent',
            '--wait', hub_wait(settings), '--', *claude]
    bound = process_bound(settings)
    try:
        code, stdout, stderr, timed_out = run_bounded(argv, wt, bound, stdin, task_env(task), tid=task['id'])
    except OSError as e:
        write_log(out.log, f'T{task["id"]} {label}', argv, None, '', str(e))
        out.status, out.summary = 'failed', f'cannot start the executor: {e}'
        return ''
    write_log(out.log, f'T{task["id"]} {label}{" (timed out)" if timed_out else ""}', argv, code, stdout, stderr)
    if timed_out:
        out.status, out.summary = 'timeout', f'no answer in {bound}s (hub queue and run); stopped'
        return stdout or ''
    status, out.summary, out.question, usage, out.reset_at = read_result(code, stdout or '', stderr or '')
    out.status, out.usage = status, add_usage(out.usage, usage)
    return stdout or ''


def run_executor(task, project, settings):
    log = log_path(task, settings)
    reused = queue_worktree(task.get('worktree'), project)
    try:
        wt, branch, base = ensure_worktree(task, project)
    except (GitError, OSError) as e:
        write_log(log, f'T{task["id"]} worktree', [], None, '', str(e))
        return Outcome('failed', f'cannot prepare the worktree: {e}', log=log)
    out = Outcome('failed', branch=branch, worktree=wt, log=log)
    if task.get('kind') == 'merge':
        return run_merger(task, project, settings, wt, out)
    check = task.get('check_cmd') or getattr(project, 'check', None)
    stdout = ask_claude(task, project, settings, wt, prompt_for(task, branch, check, reused), out, 'executor')
    if out.status == 'done':
        try:
            listed = (structured(last_json(stdout) or {}) or {}).get('files') or []
            left = commit_leftovers(task, wt, listed if isinstance(listed, list) else [])
            if left:
                out.summary = (out.summary + f'\nNot committed (untracked, not listed): {", ".join(left[:20])}').strip()
            out.files = [f for f in git(wt, 'diff', '--name-only', f'{base}...HEAD').splitlines() if f]
        except GitError as e:
            write_log(log, f'T{task["id"]} commit', [], None, '', str(e))
            out.status, out.summary = 'failed', f'cannot commit the work: {e}'
    return out


# merge task: the queue rebases, the executor only edits conflicted files

def rebase_in_progress(wt):
    for name in ('rebase-merge', 'rebase-apply'):
        path = git(wt, 'rev-parse', '--git-path', name)
        if os.path.isdir(os.path.join(wt, path)):
            return True
    return False


def abort_leftover_rebase(wt):
    """A crash or a failed round in the middle of a rebase leaves the worktree mid-rebase; nothing runs on top of it."""
    if rebase_in_progress(wt):
        git_ok(wt, 'rebase', '--abort')


def rebase_step(wt, *args):
    """(went through, git's words) of one rebase command; the editor is never opened."""
    try:
        git(wt, '-c', 'core.editor=true', 'rebase', *args)
        return True, ''
    except GitError as e:
        return False, str(e)


def unmerged(wt):
    return [f for f in git(wt, 'diff', '--name-only', '--diff-filter=U').splitlines() if f]


def has_markers(path):
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            return any(line.startswith(CONFLICT_MARKERS) or line.rstrip('\r\n') == '=======' for line in f)
    except (FileNotFoundError, IsADirectoryError):
        return False


def merger_prompt(task, base, files, round_no):
    parts = [f'Task T{task["id"]}: {task.get("title") or ""}'.rstrip()]
    if task.get('brief'):
        parts.append(task['brief'])
    parts.append('\n'.join([
        'Rules:',
        f'- The queue is rebasing this branch onto {base}; the rebase stopped on conflicts (round {round_no} of at '
        f'most {MERGE_ROUNDS}). Conflicted files:',
        *[f'  - {f}' for f in files],
        '',
        '- Edit these files so the specs of both sides hold, and leave no conflict marker lines (lines that start '
        'with `<<<<<<< `, `=======`, `>>>>>>> ` or `||||||| `).',
        '- Do not run git commands that change history or the index state of the rebase: no commit, add, rebase, '
        'merge, reset, checkout or push. The queue stages the files and continues the rebase after you.',
        '- If a decision of the owner is needed, do not guess: answer with status "question" and put the question '
        'in "question".',
        '- Answer with status "done" and a short summary when every conflict is resolved, or "failed" with the reason '
        'when it cannot be done.']))
    return '\n\n'.join(parts)


def run_merger(task, project, settings, wt, out):
    """Rebases the branch onto the base; conflicts go to `claude -p` for at most MERGE_ROUNDS rounds. Any outcome but
    done aborts the rebase, so the worktree is clean and the queue can start the merge again from scratch."""
    tag = f'T{task["id"]} merge'
    try:
        abort_leftover_rebase(wt)
        base = base_ref(project, fetch=True)
        ok, said = rebase_step(wt, base)
        rounds = 0
        while not ok:
            files = unmerged(wt)
            if not files:
                if rebase_in_progress(wt) and git_ok(wt, 'diff', '--cached', '--quiet'):
                    ok, said = rebase_step(wt, '--skip')   # the resolution left this commit empty
                    if ok or unmerged(wt):
                        continue
                return merge_failed(out, wt, tag, f'git rebase {base} stopped without conflicts: {said}')
            if rounds == MERGE_ROUNDS:
                return merge_failed(out, wt, tag, f'conflicts remain after {MERGE_ROUNDS} rounds: {", ".join(files)}')
            rounds += 1
            ask_claude(task, project, settings, wt, merger_prompt(task, base, files, rounds), out,
                       f'merger round {rounds}')
            if out.status != 'done':
                abort_leftover_rebase(wt)
                return out
            left = [f for f in files if has_markers(os.path.join(wt, f))]
            if left:
                return merge_failed(out, wt, tag, f'conflict markers left in: {", ".join(left)}')
            git(wt, 'add', '-A', '--', *files)
            ok, said = rebase_step(wt, '--continue')
        out.status = 'done'
        if not rounds:
            out.summary = f'rebased onto {base} without conflicts'
        out.files = [f for f in git(wt, 'diff', '--name-only', f'{base}...HEAD').splitlines() if f]
    except GitError as e:
        return merge_failed(out, wt, tag, f'cannot rebase: {e}')
    return out


def merge_failed(out, wt, tag, why):
    try:
        abort_leftover_rebase(wt)
    except GitError:
        pass
    write_log(out.log, tag, [], None, '', why)
    out.status, out.summary = 'failed', why
    return out


def run_check(task, project, settings, worktree, cmd=None):
    """(ok, last lines of the output) of a check run through the hub in the worktree: cmd, else the task's check,
    else the project's. A failure's text starts with "check exited <code>: <cmd>"."""
    cmd = cmd or task.get('check_cmd') or getattr(project, 'check', None)
    if not cmd:
        return True, ''
    argv = [settings.agenthub, 'run', '--session', f'task-{task["id"]}', '--wait', hub_wait(settings), '--shell', cmd]
    bound = process_bound(settings)
    try:
        code, stdout, stderr, timed_out = run_bounded(argv, worktree, bound, env=task_env(task), tid=task['id'])
    except OSError as e:
        return False, f'cannot start the check: {e}'
    write_log(log_path(task, settings), f'T{task["id"]} check{" (timed out)" if timed_out else ""}',
              argv, code, stdout, stderr)
    text = tail('\n'.join(part.rstrip('\n') for part in (stdout, stderr) if part))
    if timed_out:
        return False, f'check timed out after {bound}s (hub queue and run): {cmd}\n{text}'.rstrip()
    if code != 0:
        return False, f'check exited {code}: {cmd}\n{text}'.rstrip()
    return True, text


def end_session(task, settings):
    """Ends the task's hub session; the hub may not know it (already ended, or never registered)."""
    try:
        subprocess.run([settings.agenthub, 'session', 'end', f'task-{task["id"]}'], capture_output=True,
                       timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        pass
