"""Landing a finished task's branch per its project's mode, one landing at a time per repository.

'branch' keeps the branch for the owner; 'push' rebases the task worktree onto the remote base, runs the project
check through the hub and pushes HEAD to the base. A rebase conflict is aborted and reported with its files, so a
merger worker can resolve it in the same worktree and the landing can run again."""
import fcntl
import hashlib
import os
import signal
import subprocess
from dataclasses import dataclass, field

GIT_TIMEOUT = 300       # fetch and push go over the network: never wait on them forever
TAIL_LINES = 40


@dataclass
class MergeOutcome:
    status: str          # 'merged' | 'conflict' | 'check_failed' | 'kept'
    detail: str = ''
    files: list = field(default_factory=list)


class GitError(Exception):
    pass


def merge_task(task, project, settings):
    with repo_lock(settings.state_dir, project.path):
        wt = task['worktree']
        abort_leftover_rebase(wt)
        if project.mode == 'branch':
            return kept(task, project, wt)
        if project.mode != 'push':
            return MergeOutcome('check_failed', f'unknown merge mode {project.mode!r} for {project.path}')
        try:
            return land(task, project, settings, wt)
        except GitError as e:
            return MergeOutcome('check_failed', str(e))


class repo_lock:
    """flock on <state_dir>/locks/<sha1 of the repo path>.lock; separate opens also exclude threads of one process."""

    def __init__(self, state_dir, repo):
        key = hashlib.sha1(os.path.realpath(repo).encode()).hexdigest()
        self.path = os.path.join(state_dir, 'locks', f'{key}.lock')

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        os.close(self.fd)   # closing the only descriptor releases the lock


def land(task, project, settings, wt):
    ref = f'{project.remote}/{project.base}'
    for attempt in (1, 2):
        git(wt, 'fetch', project.remote, project.base, timeout=GIT_TIMEOUT)
        onto = git(wt, 'rev-parse', ref).stdout.strip()
        res = git(wt, 'rebase', ref, check=False)
        if res.returncode != 0:
            files = git(wt, 'diff', '--name-only', '--diff-filter=U').stdout.split()
            git(wt, 'rebase', '--abort', check=False)
            if not files:
                raise GitError(f'git rebase {ref} failed in {wt}:\n{tail(res.stdout + res.stderr)}')
            return MergeOutcome('conflict', f'rebase onto {ref} conflicts in {len(files)} file(s)', files)
        if project.check:
            ok, out = run_check(task, project.check, settings, wt)
            if not ok:
                return MergeOutcome('check_failed', out)
        push = git(wt, 'push', '--porcelain', project.remote, f'HEAD:refs/heads/{project.base}',
                   check=False, timeout=GIT_TIMEOUT)
        if push.returncode == 0:
            head = git(wt, 'rev-parse', 'HEAD').stdout.strip()
            return MergeOutcome('merged', f'{ref} {onto}..{head}')   # the task's commits, as they landed
        if not rejected_as_stale(push.stdout + push.stderr):
            raise GitError(f'git push to {ref} failed:\n{tail(push.stdout + push.stderr)}')
    return MergeOutcome('conflict', f'{ref} moved again while landing; push rejected twice')


def rejected_as_stale(out):
    return '[rejected]' in out and ('non-fast-forward' in out or 'fetch first' in out)


def run_check(task, cmd, settings, wt):
    argv = [settings.agenthub, 'run', '--session', f'task-{task["id"]}', '--shell', cmd]
    proc = subprocess.Popen(argv, cwd=wt, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, errors='replace', start_new_session=True)
    try:
        out, _ = proc.communicate(timeout=settings.task_timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        out, _ = proc.communicate()
        return False, f'check timed out after {settings.task_timeout}s: {cmd}\n{tail(out)}'
    if proc.returncode != 0:
        return False, f'check exited {proc.returncode}: {cmd}\n{tail(out)}'
    return True, tail(out)


def kept(task, project, wt):
    branch = task.get('branch') or git(wt, 'rev-parse', '--abbrev-ref', 'HEAD').stdout.strip()
    base = f'{project.remote}/{project.base}'
    if git(wt, 'rev-parse', '--verify', '--quiet', base, check=False).returncode != 0:
        base = project.base
    log = git(wt, 'log', '--oneline', f'{base}..{branch}', check=False).stdout.strip()
    n = len(log.splitlines()) if log else 0
    detail = f'branch {branch} kept for the owner: {n} commit(s) ahead of {base}'
    return MergeOutcome('kept', detail + (f'\n{log}' if log else ''))


def abort_leftover_rebase(wt):
    """A crash in the middle of an earlier landing leaves the worktree mid-rebase; nothing can run on top of it."""
    for name in ('rebase-merge', 'rebase-apply'):
        path = git(wt, 'rev-parse', '--git-path', name).stdout.strip()
        if os.path.isdir(os.path.join(wt, path)):
            git(wt, 'rebase', '--abort', check=False)
            return


def git(wt, *args, check=True, timeout=60):
    env = dict(os.environ, GIT_TERMINAL_PROMPT='0', GIT_EDITOR='true')
    try:
        res = subprocess.run(['git', *args], cwd=wt, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                             text=True, errors='replace', timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise GitError(f'git {" ".join(args)} timed out after {timeout}s in {wt}') from e
    if check and res.returncode != 0:
        raise GitError(f'git {" ".join(args)} failed in {wt}:\n{tail(res.stdout + res.stderr)}')
    return res


def tail(text, n=TAIL_LINES):
    return '\n'.join(text.rstrip('\n').splitlines()[-n:])
