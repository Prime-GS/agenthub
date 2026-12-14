"""The task daemon (`agenthub tasks serve`): takes ready tasks from the store, runs each through executor, check and
landing in a worker thread, and turns every outcome into the next state.

Memory and CPU are not decided here: executors and checks go through the load hub (`agenthub run --kind agent`) and
wait in its queue. The dispatcher only caps how many executors run at once and stops taking new tasks while paused
(by hand, after a usage limit until it resets, or after too many failures)."""
import fcntl
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
from types import SimpleNamespace

TICK = 5                     # seconds between two looks at the queue
LIMIT_PAUSE = 1800           # pause after a usage limit whose reset time is unknown
LIMIT_MIN_PAUSE = 60         # a reset time already past (clock skew, stale text) still pauses this long
STOP_GRACE = 60              # on SIGTERM: how long running steps may finish before their tasks go back to the queue
KILL_WAIT = 20               # then: how long the stopped executors get to exit
LOG_TAIL = 60                # lines of a failed attempt's log carried into the next attempt's brief
DIFF_LINES = 400             # lines of another task's diff in a merge brief
GIT_TIMEOUT = 30
CRASH_LIMIT = 3              # worker threads dying on one task before it fails
RACE_RETRIES = 3             # landings lost to a moving base before the owner is asked
LAND_BACKOFF = 60            # seconds before a landing shed by the hub or lost to a push race is tried again
INBOX_TEXT = 500             # characters of one inbox line's text
TERMINAL = ('done', 'failed', 'cancelled')
SHED = re.compile(r'\bexit(?:ed)?(?: code| status)?:? 75\b')
SPAN = re.compile(r'\b([0-9a-f]{7,40})\.\.([0-9a-f]{7,40})\b')   # the commits a landed task added to the base


class Dispatcher:
    def __init__(self, store, settings, runner=None, checker=None, merger=None, ender=None, clock=time.time,
                 stopper=None, cleaner=None, killer=None, hub_stopper=None):
        if None in (runner, checker, ender, stopper, cleaner, killer, hub_stopper):
            from . import runner as runmod   # imported on use: tests pass fakes and need no executor
            runner = runner or runmod.run_executor
            checker = checker or runmod.run_check
            ender = ender or runmod.end_session
            stopper = stopper or runmod.stop_all
            cleaner = cleaner or runmod.remove_worktree
            killer = killer or runmod.stop_task
            hub_stopper = hub_stopper or runmod.stop_hub_runs
        if merger is None:
            from .merge import merge_task
            merger = merge_task
        self.store, self.settings = store, settings
        self.runner, self.checker, self.merger, self.ender, self.clock = runner, checker, merger, ender, clock
        self.stopper, self.cleaner, self.killer, self.hub_stopper = stopper, cleaner, killer, hub_stopper
        self.lock = threading.Lock()
        self.busy = {}             # task id -> (step, thread); step 'run' counts against max_running
        self.races = {}            # task id -> landings lost to a moving base
        self.crashes = {}          # task id -> worker threads that died on it
        self.land_after = {}       # task id -> clock time before which its landing is not tried again
        self.killed = set()        # cancelled tasks whose executor was told to stop
        self.stopping = threading.Event()

    # ---- one step of the loop

    def tick(self):
        """Land what waits for landing, then start ready tasks up to max_running unless paused; ids started."""
        if self.stopping.is_set():
            return []
        tasks = self.store.list()
        self.fail_orphans(tasks)
        self.reap_cancelled(tasks)
        self.resume_landings()
        if self.paused():
            return []
        started = []
        free = self.settings.max_running - self.running()
        for task in self.store.ready(max(free, 0)):
            if not self.store.transition(task['id'], 'queued', 'running'):
                continue   # cancelled or taken between the read and now
            task = self.store.get(task['id'])
            self.spawn(task['id'], 'run', self.work, task)
            started.append(task['id'])
        return started

    def fail_orphans(self, tasks):
        """Queued tasks whose dependency ended failed or cancelled can never start: they fail, without counting
        toward the quality stop."""
        state = {t['id']: t['state'] for t in tasks}
        for t in sorted(tasks, key=lambda t: t['id']):
            if t['state'] != 'queued':
                continue
            dead = next((d for d in t.get('deps') or [] if state.get(d) in ('failed', 'cancelled')), None)
            if dead is None:
                continue
            if self.fail(t, 'queued', f'dependency T{dead} {state[dead]}', dependency=dead):
                state[t['id']] = 'failed'   # its own dependents fail in the same tick

    def reap_cancelled(self, tasks):
        """Cancelled tasks: an executor still running for one is stopped; once nothing holds it, its worktree goes."""
        for t in tasks:
            if t['state'] != 'cancelled':
                continue
            tid = t['id']
            with self.lock:
                step = self.busy.get(tid, (None,))[0]
            if step == 'run':
                try:
                    stopped = self.killer(tid)
                except Exception as e:
                    stopped = None
                    self.note(tid, 'error', f'stopping the executor failed: {e!r}')
                if tid not in self.killed:
                    self.killed.add(tid)
                    self.note(tid, 'cancel', f'executor told to stop ({stopped} process(es))')
                continue
            if step is not None or not t.get('worktree') or t.get('kind') == 'merge':
                continue   # a merge task's worktree is its parent's
            if any(o['id'] != tid and o.get('worktree') == t['worktree'] and o['state'] not in TERMINAL
                   for o in tasks):
                continue   # a merge task still works there
            try:
                self.cleaner(t, self.settings.project_for(t['project']))
            except Exception as e:
                self.note(tid, 'error', f'removing the worktree failed: {e!r}')
            self.store.update(tid, worktree=None)
            self.killed.discard(tid)

    def running(self):
        with self.lock:
            return sum(1 for step, _ in self.busy.values() if step == 'run')

    def paused(self):
        if self.store.meta_get('paused'):
            return True
        until = self.store.meta_get('paused_until')
        if until is None:
            return False
        try:
            if self.clock() < float(until):
                return True
        except ValueError:
            pass
        self.store.meta_set('paused_until', None)
        return False

    def spawn(self, tid, step, fn, *args):
        def body():
            try:
                fn(*args)
            except Exception:   # a bug or a locked store must not leave the task held by a dead thread
                trace = traceback.format_exc(limit=5)
                self.note(tid, 'error', trace)
                self.crashes[tid] = self.crashes.get(tid, 0) + 1
                try:
                    if self.crashes[tid] >= CRASH_LIMIT:   # the same bug again: stop looping on this task
                        task = self.store.get(tid)
                        if task and task['state'] == 'running':
                            self.fail(task, 'running', f'its worker thread died {CRASH_LIMIT} times: '
                                                       f'{first_line(trace.strip().splitlines()[-1])}')
                    elif self.store.transition(tid, 'running', 'queued'):
                        self.note(tid, 'requeued', 'its worker thread died; queued again, no attempt spent')
                except Exception:
                    pass   # still 'running': the next start of the dispatcher queues it again
            finally:
                with self.lock:
                    self.busy.pop(tid, None)
        thread = threading.Thread(target=body, name=f'task-{tid}-{step}', daemon=True)
        with self.lock:
            self.busy[tid] = (step, thread)
        thread.start()

    def wait(self, timeout=None):
        """Join the worker threads started so far (tests, shutdown); True when none is left."""
        end = None if timeout is None else time.monotonic() + timeout
        while True:
            with self.lock:
                threads = [t for _, t in self.busy.values()]
            if not threads:
                return True
            for t in threads:
                t.join(None if end is None else max(0, end - time.monotonic()))
            if end is not None and time.monotonic() >= end:
                with self.lock:
                    return not self.busy

    # ---- executor

    def work(self, task):
        tid = task['id']
        project = self.project(task)
        if project is None:
            return
        try:
            out = self.runner(task, project, self.settings)
        except Exception as e:
            out = SimpleNamespace(status='failed', summary=f'executor crashed: {e!r}', log=traceback.format_exc())
        status = getattr(out, 'status', 'failed')
        summary = getattr(out, 'summary', '') or ''
        self.note(tid, 'outcome', f'{status}: {first_line(summary)}')
        if self.stopping.is_set() and status not in ('done', 'question', 'limit'):
            self.interrupted(task, 'running')   # stopped with the dispatcher: not the task's failure
            return
        if status == 'done':
            self.checked(task, project, out)
        elif status == 'question':
            question = getattr(out, 'question', None) or summary or 'the executor asked without a question'
            if self.store.transition(tid, 'running', 'needs_owner', question=question):
                self.notify(f'T{tid} asks', f'{task["title"]}: {question}')
            self.end(task)
        elif status == 'limit':
            reset = getattr(out, 'reset_at', None) or self.clock() + LIMIT_PAUSE
            reset = max(float(reset), self.clock() + LIMIT_MIN_PAUSE)   # never a tight loop of limited runs
            self.store.transition(tid, 'running', 'queued')
            self.store.meta_set('paused_until', f'{float(reset):.0f}')
            self.notify('usage limit', f'T{tid} back in the queue; new tasks wait until '
                                       f'{time.strftime("%Y-%m-%d %H:%M", time.localtime(float(reset)))}')
            self.end(task)
        elif status == 'shed':
            self.store.transition(tid, 'running', 'queued')
            self.end(task)
        elif status == 'refused':
            reason = f'the hub refused the executor: {summary}'
            self.fail(task, 'running', reason)
            self.store.meta_set('paused', f'T{tid}: {reason}')
            self.notify('tasks paused', f'T{tid}: {reason}; fix the hub config, then `agenthub task resume`')
        else:   # failed, timeout, or a status this version does not know
            self.retry(task, 'running', f'{status}: {summary}', getattr(out, 'log', '') or '')

    def checked(self, task, project, out):
        tid = task['id']
        worktree = getattr(out, 'worktree', None) or task.get('worktree')
        try:
            ok, tail = self.checker(task, project, self.settings, worktree)
        except Exception as e:
            ok, tail = False, f'check crashed: {e!r}'
        if not ok and self.stopping.is_set():
            self.interrupted(task, 'running')
            return
        if not ok:
            self.retry(task, 'running', 'check failed', tail or '')
            return
        result = dict(task.get('result') or {}, summary=getattr(out, 'summary', '') or '',
                      usage=getattr(out, 'usage', None))
        fields = dict(files=list(getattr(out, 'files', None) or []), result=result, worktree=worktree,
                      branch=getattr(out, 'branch', None) or task.get('branch'))
        if task.get('kind') == 'merge':   # its parent lands the branch once this one is done
            self.store.transition(tid, 'running', 'done', **fields)
            self.end(task)
            return
        if not self.store.transition(tid, 'running', 'merging', **fields):
            self.end(task)
            return
        if not self.stopping.is_set():
            with self.lock:
                if tid in self.busy:
                    self.busy[tid] = ('merge', self.busy[tid][1])   # the executor slot is free again
            self.land(self.store.get(tid))

    # ---- landing

    def resume_landings(self):
        """Tasks in 'merging' that nothing works on: land them again, or wait for their merge task."""
        for t in self.store.list(state='merging'):
            tid = t['id']
            if self.clock() < self.land_after.get(tid, 0):
                continue   # shed or lost a race a moment ago: give the hub and the base some time
            with self.lock:
                if tid in self.busy:
                    continue
            # read after the busy check: a worker changes state and opens merge tasks before it leaves
            fresh = self.store.get(tid)
            if not fresh or fresh['state'] != 'merging':
                continue
            mine = self.merge_children(fresh)
            if any(c['state'] not in TERMINAL for c in mine):
                continue
            if mine and mine[-1]['state'] != 'done':
                last = mine[-1]
                self.fail(fresh, 'merging', f'merge task T{last["id"]} ended {last["state"]}')
                continue
            self.spawn(tid, 'merge', self.land, fresh)

    def merge_children(self, task):
        return sorted((t for t in self.store.list(project=task['project'])
                       if t.get('kind') == 'merge' and t.get('parent') == task['id']), key=lambda t: t['id'])

    def land(self, task):
        tid = task['id']
        project = self.project(task, 'merging')
        if project is None:
            return
        try:
            out = self.merger(task, project, self.settings)
        except Exception as e:
            out = SimpleNamespace(status='check_failed', detail=f'landing crashed: {e!r}', files=[])
        status, detail = getattr(out, 'status', 'check_failed'), getattr(out, 'detail', '') or ''
        files = list(getattr(out, 'files', None) or [])
        self.note(tid, 'merge', f'{status}: {detail}')
        if self.stopping.is_set() and status not in ('merged', 'kept'):
            return   # stays 'merging': the next start lands it again
        self.land_after.pop(tid, None)   # set again below when this landing is to wait
        if status in ('merged', 'kept'):
            self.races.pop(tid, None)
        if status == 'merged':
            result = dict(task.get('result') or {}, merge=detail)
            if self.store.transition(tid, 'merging', 'done', result=result):
                self.clean(task, project)
            self.end(task)
        elif status == 'kept':   # mode 'branch': the branch is the result, the owner merges it
            result = dict(task.get('result') or {}, kept=detail)
            if self.store.transition(tid, 'merging', 'done', result=result):
                self.notify(f'T{tid} branch ready', f'{task.get("branch")} ({task["title"]}): {detail}')
                self.clean(task, project, keep_branch=True)
            self.end(task)
        elif status == 'conflict' and not files:
            # the base moved under two pushes in a row: no conflict to resolve, land again on a later tick
            self.races[tid] = self.races.get(tid, 0) + 1
            self.land_after[tid] = self.clock() + LAND_BACKOFF
            if self.races[tid] >= RACE_RETRIES:
                self.races.pop(tid, None)
                question = f'landing lost to a moving base {RACE_RETRIES} times: {detail}'
                if self.store.transition(tid, 'merging', 'needs_owner', question=question):
                    self.notify(f'T{tid} not landed', f'{task["title"]}: {question}')
                self.end(task)
        elif status == 'conflict':
            self.open_merge_task(task, project, detail, files)
        elif SHED.search(detail):
            # the hub shed the check: stays 'merging', lands again after LAND_BACKOFF, no attempt spent
            self.land_after[tid] = self.clock() + LAND_BACKOFF
        else:
            self.retry(task, 'merging', f'landing check failed: {first_line(detail)}', detail)

    def open_merge_task(self, task, project, detail, files):
        tid = task['id']
        earlier = self.merge_children(task)
        live = [t['id'] for t in earlier if t['state'] not in TERMINAL]
        if live:
            self.note(tid, 'conflict', f'merge task T{live[0]} still open; no second one')
            return
        if len(earlier) >= (task.get('max_attempts') or 2):
            self.fail(task, 'merging', f'conflict persists after {len(earlier)} merge task(s): {detail}')
            return
        child = self.store.add(project=task['project'], title=f'merge T{tid}', kind='merge', parent=tid,
                               brief=self.merge_brief(task, project, files), worktree=task.get('worktree'),
                               branch=task.get('branch'), priority=task.get('priority') or 0,
                               check_cmd=task.get('check_cmd'), agent=task.get('agent'), model=task.get('model'),
                               effort=task.get('effort'))
        self.note(tid, 'conflict', f'{", ".join(files)} -> merge task T{child}')

    def merge_brief(self, task, project, files):
        base = f'{project.remote}/{project.base}'
        parts = [
            f'Task T{task["id"]} ("{task["title"]}") is done on branch {task.get("branch")}, but it does not rebase '
            f'cleanly onto {base}. The queue rebases the branch onto {base} in this worktree and stops at the '
            f'conflicts; the files with conflicts: {", ".join(files)}.',
            'Resolve the conflicts in these files so the specs of this task and of every task below both hold: '
            'keep what each of them needs, drop nothing either one relies on. Do not run git commands (no add, '
            'commit, rebase or push): the queue finishes the rebase and lands the branch after you.',
            f'## T{task["id"]}: {task["title"]}\n\nBrief:\n{task["brief"]}\n\n'
            f'Summary: {(task.get("result") or {}).get("summary") or "(none)"}',
        ]
        touched = set(files)
        for d in self.store.list(state='done', project=task['project']):
            if d['id'] == task['id'] or d.get('kind') != 'work' or not touched & set(d.get('files') or []):
                continue
            parts.append(f'## Landed before: T{d["id"]}: {d["title"]}\n\nBrief:\n{d["brief"]}\n\n'
                         f'Summary: {(d.get("result") or {}).get("summary") or "(none)"}\n\n'
                         f'Changes:\n```\n{changes(project.path, d.get("branch"), sorted(touched & set(d["files"])), (d.get("result") or {}).get("merge"))}'
                         '\n```')
        return '\n\n'.join(parts)

    # ---- shared outcome handling

    def retry(self, task, frm, summary, log):
        """A failed attempt: again with the failure in the brief while attempts remain, else failed."""
        tid = task['id']
        attempts = (task.get('attempts') or 0) + 1
        if attempts < (task.get('max_attempts') or 2):
            brief = (f'{task["brief"]}\n\nAttempt {attempts} failed: {summary}\n'
                     f'Log tail:\n```\n{tail(log, LOG_TAIL)}\n```')
            self.store.transition(tid, frm, 'queued', attempts=attempts, brief=brief)
            self.end(task)
        else:
            self.fail(task, frm, summary, attempts=attempts)

    def interrupted(self, task, frm):
        if self.store.transition(task['id'], frm, 'queued'):
            self.note(task['id'], 'interrupted', 'the dispatcher stopped while it ran; queued again, no attempt spent')
        self.end(task)

    def clean(self, task, project, keep_branch=False):
        extra = {'keep_branch': True} if keep_branch else {}
        for t in [task] + self.merge_children(task):   # a merge task works in its parent's worktree
            try:
                self.cleaner(t, project, **extra)
            except Exception as e:
                self.note(task['id'], 'error', f'removing the worktree failed: {e!r}')

    def fail(self, task, frm, reason, dependency=None, **fields):
        """The task fails; True when this call moved it. A failure for a dependency (its id in result) is not the
        task's own: it ends no hub session and does not count toward the quality stop."""
        tid = task['id']
        result = dict(task.get('result') or {}, reason=reason)
        if dependency is not None:
            result['dependency'] = dependency
        moved = self.store.transition(tid, frm, 'failed', result=result, **fields)
        if moved:
            self.note(tid, 'reason', reason)
            self.notify(f'T{tid} failed', f'{task["title"]}: {first_line(reason)}')
        if dependency is not None:
            return moved
        self.end(task)
        if task.get('kind', 'work') == 'work':
            self.quality()
        return moved

    def quality(self):
        """After a work task failed: too many failures among the latest outcomes stop new tasks until the owner
        resumes. Checked on failures only, so a resume is not undone by the next success."""
        window, limit = self.settings.fail_window, self.settings.fail_limit
        failed = self.store.recent_outcomes(window).count('failed')
        if failed >= limit and not self.store.meta_get('paused'):
            reason = f'{failed} of the last {window} tasks failed'
            self.store.meta_set('paused', reason)
            self.notify('tasks paused', f'{reason}; look at `agenthub task inbox`, then `agenthub task resume`')

    def project(self, task, frm='running'):
        try:
            return self.settings.project_for(task['project'])
        except Exception as e:
            self.fail(task, frm, f'no project config for {task["project"]}: {e}')
            return None

    def end(self, task):
        try:
            self.ender(task, self.settings)
        except Exception as e:
            self.note(task['id'], 'error', f'ending the hub session failed: {e!r}')

    def note(self, tid, what, detail):
        try:
            self.store.event(tid, what, detail)
        except Exception:
            pass

    def notify(self, title, text):
        notify(self.settings.state_dir, title, text, self.clock)

    # ---- daemon

    def recover(self):
        """After a crash or a stop: executors died with the old process, so their tasks queue again (attempt not
        spent; the worktree is reused). A hub run of such a task may outlive the old process in its own scope: it is
        stopped first, so two executors never share the worktree. 'merging' stays: the next tick lands it again or
        waits for its merge task."""
        back = []
        for t in self.store.list(state='running'):
            try:
                stopped = self.hub_stopper(t, self.settings)
                if stopped:
                    self.note(t['id'], 'recovered', f'stopped {stopped} hub run(s) left from before the restart')
            except Exception as e:
                self.note(t['id'], 'error', f'stopping its old hub runs failed: {e!r}')
            if self.store.transition(t['id'], 'running', 'queued'):
                self.note(t['id'], 'recovered', 'the dispatcher restarted while it ran')
                back.append(t['id'])
        return back

    def serve(self, interval=TICK, grace=STOP_GRACE):
        os.makedirs(self.settings.state_dir, mode=0o700, exist_ok=True)
        path = os.path.join(self.settings.state_dir, 'dispatcher.lock')
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            print(f'agenthub tasks: another dispatcher already serves this queue (lock {path})', file=sys.stderr)
            return 78
        try:
            if threading.current_thread() is threading.main_thread():
                for sig in (signal.SIGTERM, signal.SIGINT):
                    signal.signal(sig, lambda *_: self.stopping.set())
            self.recover()
            while not self.stopping.is_set():
                try:
                    self.tick()
                except Exception:   # the store busy or a bug in one tick: log it, keep serving
                    traceback.print_exc()
                self.stopping.wait(interval)
            self.shutdown(grace)
            return 0
        finally:
            os.close(fd)

    def shutdown(self, grace, kill_wait=KILL_WAIT):
        """Let running steps finish for `grace` seconds, then stop the executors and checks still running; their
        tasks go back to the queue without spending an attempt."""
        self.stopping.set()
        if self.wait(grace):
            return
        try:
            self.stopper()
        except Exception:
            traceback.print_exc()
        if self.wait(kill_wait):
            return
        with self.lock:
            left = [(tid, step) for tid, (step, _) in self.busy.items()]
        for tid, step in left:
            if step == 'run' and self.store.transition(tid, 'running', 'queued'):
                self.note(tid, 'interrupted', 'the dispatcher stopped while it ran')


def notify(state_dir, title, text, clock=time.time):
    """A dated line in <state_dir>/inbox.md and a desktop notification when notify-send is there; never raises."""
    flat = ' '.join(str(text).split())
    if len(flat) > INBOX_TEXT:
        flat = flat[:INBOX_TEXT - 1] + '…'
    try:
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        stamp = time.strftime('%Y-%m-%d %H:%M', time.localtime(clock()))
        inbox = os.open(os.path.join(state_dir, 'inbox.md'), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(inbox, 'a') as f:
            f.write(f'- {stamp} {title}: {flat}\n')
    except Exception:
        pass
    try:
        exe = shutil.which('notify-send')
        if exe:
            subprocess.run([exe, '--app-name=agenthub', f'agenthub: {title}', flat], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
    except Exception:
        pass


def changes(repo, branch, files, landed=None):
    """The commits a landed task added (`old..new` from its landing, else its branch tip) with their diff of
    `files`, at most DIFF_LINES lines."""
    span = SPAN.search(landed or '')
    if span:
        rev, log_cmd, diff_cmd = f'{span[1]}..{span[2]}', ['log', '--stat', '--format=commit %H%n%s'], ['diff']
    elif branch and not branch.startswith('-'):
        rev, log_cmd, diff_cmd = branch, ['show', '--stat', '--format=commit %H%n%s'], ['show', '--format=']
    else:
        return '(no branch recorded)'
    try:
        stat = subprocess.run(['git', '-C', repo, *log_cmd, rev, '--'],
                              capture_output=True, text=True, errors='replace', timeout=GIT_TIMEOUT,
                              stdin=subprocess.DEVNULL)
        diff = subprocess.run(['git', '-C', repo, *diff_cmd, rev, '--', *files],
                              capture_output=True, text=True, errors='replace', timeout=GIT_TIMEOUT,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f'(git {rev} failed: {e})'
    if stat.returncode != 0:
        return f'({rev} not found: {first_line(stat.stderr)})'
    lines = (stat.stdout.rstrip('\n') + '\n\n' + diff.stdout).splitlines()
    if len(lines) > DIFF_LINES:
        lines = lines[:DIFF_LINES] + [f'… {len(lines) - DIFF_LINES} more lines']
    return '\n'.join(lines)


def tail(text, n):
    return '\n'.join(str(text).rstrip('\n').splitlines()[-n:])


def first_line(text):
    lines = str(text or '').strip().splitlines()
    return lines[0] if lines else ''
