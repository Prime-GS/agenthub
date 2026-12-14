"""One task, one executor: headless `claude -p` in the task's own git worktree, started through the hub.

The worktree lives inside the project (`<repo>/.agenthub/worktrees/T<id>`, hidden by `.git/info/exclude`) on the
branch `agenthub/T<id>-<slug>`. The executor answers by a JSON schema (done, question or failed); the hub may shed
the run (exit 75) or refuse it (69, or 2 for an unknown kind). The full stdout and stderr of every attempt go to
`<state_dir>/logs/T<id>.log`.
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
LIVE = set()                 # executors and checks running now, so a stopping dispatcher can end them
LIVE_LOCK = threading.Lock()
GIT_TIMEOUT = 120
FETCH_TIMEOUT = 300
KILL_GRACE = 10
TAIL_LINES = 40
# a longer prompt goes through stdin: one argv string is capped at 128 KiB by the kernel
ARGV_PROMPT_MAX = 100_000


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
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, f'T{task["id"]}.log')


def write_log(path, title, argv, code, out, err):
    stamp = datetime.datetime.now().astimezone().isoformat(timespec='seconds')
    shown = ' '.join(a if len(a) < 200 else a[:200] + '…' for a in argv)
    with open(path, 'a', encoding='utf-8') as f:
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
    return bool(path) and os.path.isdir(path) and git_ok(path, 'rev-parse', '--is-inside-work-tree')


def ensure_worktree(task, project):
    """(worktree, branch, base ref): the task's worktree when it is still there, else a new one."""
    repo = project.path
    exclude_worktrees(repo)
    wt = task.get('worktree')
    if not is_worktree(wt):
        wt = os.path.join(repo, '.agenthub', 'worktrees', f'T{task["id"]}')
    if is_worktree(wt):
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


def run_bounded(argv, cwd, timeout, stdin=None, env=None):
    """(exit code, stdout, stderr, timed out); on timeout the whole process group is stopped."""
    proc = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors='replace',
                            start_new_session=True, env=env)
    with LIVE_LOCK:
        LIVE.add(proc)
    try:
        return bounded(proc, stdin, timeout)
    finally:
        with LIVE_LOCK:
            LIVE.discard(proc)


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


def stop_all():
    """SIGTERM to the process group of every executor and check still running (the dispatcher is stopping)."""
    with LIVE_LOCK:
        procs = list(LIVE)
    for proc in procs:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    return len(procs)


def remove_worktree(task, project):
    """After the task landed: its worktree and branch go (best effort). Only a worktree this queue made is touched."""
    wt, branch = task.get('worktree'), task.get('branch')
    root = os.path.join(os.path.realpath(project.path), '.agenthub', 'worktrees') + os.sep
    if not wt or not os.path.realpath(wt).startswith(root):
        return False
    try:
        git(project.path, 'worktree', 'remove', '--force', wt)
        if branch and branch.startswith('agenthub/'):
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
    if res.get('api_error_status') == 429:
        return True
    failed = res.get('is_error') or res.get('subtype', 'success') != 'success'
    return bool(failed and LIMIT_TEXT.search(str(res.get('result') or '')))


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


def run_executor(task, project, settings):
    log = log_path(task, settings)
    reused = is_worktree(task.get('worktree'))
    try:
        wt, branch, base = ensure_worktree(task, project)
    except (GitError, OSError) as e:
        write_log(log, f'T{task["id"]} worktree', [], None, '', str(e))
        return Outcome('failed', f'cannot prepare the worktree: {e}', log=log)
    out = Outcome('failed', branch=branch, worktree=wt, log=log)
    check = task.get('check_cmd') or getattr(project, 'check', None)
    text = prompt_for(task, branch, check, reused)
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
    argv = [settings.agenthub, 'run', '--session', f'task-{task["id"]}', '--kind', 'agent', '--', *claude]
    try:
        code, stdout, stderr, timed_out = run_bounded(argv, wt, settings.task_timeout, stdin, task_env(task))
    except OSError as e:
        write_log(log, f'T{task["id"]} executor', argv, None, '', str(e))
        out.summary = f'cannot start the executor: {e}'
        return out
    write_log(log, f'T{task["id"]} executor{" (timed out)" if timed_out else ""}', argv, code, stdout, stderr)
    if timed_out:
        out.status, out.summary = 'timeout', f'no answer in {settings.task_timeout}s; stopped'
        return out
    out.status, out.summary, out.question, out.usage, out.reset_at = read_result(code, stdout or '', stderr or '')
    if out.status == 'done':
        try:
            listed = (structured(last_json(stdout or '') or {}) or {}).get('files') or []
            left = commit_leftovers(task, wt, listed if isinstance(listed, list) else [])
            if left:
                out.summary = (out.summary + f'\nNot committed (untracked, not listed): {", ".join(left[:20])}').strip()
            out.files = [f for f in git(wt, 'diff', '--name-only', f'{base}...HEAD').splitlines() if f]
        except GitError as e:
            write_log(log, f'T{task["id"]} commit', [], None, '', str(e))
            out.status, out.summary = 'failed', f'cannot commit the work: {e}'
    return out


def run_check(task, project, settings, worktree):
    """(ok, last lines of the output) of the task's check, run through the hub in the worktree."""
    cmd = task.get('check_cmd') or getattr(project, 'check', None)
    if not cmd:
        return True, ''
    argv = [settings.agenthub, 'run', '--session', f'task-{task["id"]}', '--shell', cmd]
    try:
        code, stdout, stderr, timed_out = run_bounded(argv, worktree, settings.task_timeout, env=task_env(task))
    except OSError as e:
        return False, f'cannot start the check: {e}'
    write_log(log_path(task, settings), f'T{task["id"]} check{" (timed out)" if timed_out else ""}',
              argv, code, stdout, stderr)
    text = tail('\n'.join(part.rstrip('\n') for part in (stdout, stderr) if part))
    if timed_out:
        return False, (text + f'\nthe check took longer than {settings.task_timeout}s; stopped').lstrip()
    return code == 0, text


def end_session(task, settings):
    """Ends the task's hub session; the hub may not know it (already ended, or never registered)."""
    try:
        subprocess.run([settings.agenthub, 'session', 'end', f'task-{task["id"]}'], capture_output=True,
                       timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        pass
