import fcntl
import itertools
import os
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from agenthub.tasks import dispatcher as dmod
from agenthub.tasks.dispatcher import Dispatcher, notify

TERMINAL = ('done', 'failed', 'cancelled')


class FakeStore:
    """The store contract in memory: compare-and-set transitions, events, meta strings, JSON fields as objects."""

    def __init__(self):
        self.lock = threading.Lock()
        self.tasks, self.log, self.meta = {}, [], {}
        self.ids, self.seq = itertools.count(1), itertools.count(1)

    def add(self, **f):
        with self.lock:
            tid = next(self.ids)
            task = dict(id=tid, project=f['project'], title=f['title'], brief=f['brief'], deps=f.get('deps', []),
                        check_cmd=None, agent=None, model=None, effort=None, priority=0, state='queued', attempts=0,
                        max_attempts=2, branch=None, worktree=None, result=None, question=None, answer=None,
                        kind='work', parent=None, not_before=None, files=None, created=next(self.seq))
            task.update(f)
            task['updated'] = next(self.seq)
            self.tasks[tid] = task
            return tid

    def get(self, tid):
        with self.lock:
            t = self.tasks.get(tid)
            return dict(t) if t else None

    def list(self, state=None, project=None):
        with self.lock:
            return [dict(t) for t in self.tasks.values()
                    if (state is None or t['state'] == state) and (project is None or t['project'] == project)]

    def ready(self, limit):
        with self.lock:
            done = {i for i, t in self.tasks.items() if t['state'] == 'done'}
            queued = sorted((t for t in self.tasks.values() if t['state'] == 'queued'),
                            key=lambda t: (-t['priority'], t['created']))
            return [dict(t) for t in queued if all(d in done for d in t['deps'])][:max(limit, 0)]

    def transition(self, tid, frm, to, **f):
        frm = (frm,) if isinstance(frm, str) else tuple(frm)
        with self.lock:
            t = self.tasks.get(tid)
            if t is None or t['state'] not in frm:
                return False
            self.log.append((tid, 'state', f'{t["state"]} -> {to}'))
            t.update(f, state=to, updated=next(self.seq))
            return True

    def update(self, tid, **f):
        with self.lock:
            self.tasks[tid].update(f, updated=next(self.seq))

    def event(self, tid, what, detail=''):
        with self.lock:
            self.log.append((tid, what, detail))

    def events(self, tid):
        with self.lock:
            return [dict(what=w, detail=d) for i, w, d in self.log if i == tid]

    def answer(self, tid, text):
        return self.transition(tid, 'needs_owner', 'queued', question=None, answer=text)

    def cancel(self, tid):
        return self.transition(tid, ('queued', 'running', 'merging', 'needs_owner'), 'cancelled')

    def recent_outcomes(self, n):
        with self.lock:
            done = sorted((t for t in self.tasks.values() if t['kind'] == 'work' and t['state'] in ('done', 'failed')
                           and 'dependency' not in (t['result'] or {})), key=lambda t: -t['updated'])
            return [t['state'] for t in done[:n]]

    def meta_get(self, key, default=None):
        return self.meta.get(key, default)

    def meta_set(self, key, value):
        if value is None:
            self.meta.pop(key, None)
        else:
            self.meta[key] = str(value)


def read(path):
    with open(path) as f:
        return f.read()


def outcome(status, summary='', **kw):
    base = dict(status=status, summary=summary, question=None, branch=None, worktree=None, reset_at=None, log='',
                files=[], usage=None)
    base.update(kw)
    return SimpleNamespace(**base)


class Script:
    """Fake runner/checker/merger: answers per task title from a list, the last answer repeating."""

    def __init__(self, default, **by_title):
        self.default, self.by_title, self.calls = default, {k: list(v) for k, v in by_title.items()}, []
        self.gate = None

    def pick(self, task):
        self.calls.append(task['id'])
        if self.gate is not None:
            self.gate.wait(5)
        answers = self.by_title.get(task['title'])
        if not answers:
            return self.default(task) if callable(self.default) else self.default
        out = answers.pop(0) if len(answers) > 1 else answers[0]
        return out(task) if callable(out) else out


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        which = mock.patch.object(dmod.shutil, 'which', return_value=None)   # no desktop popups from tests
        which.start()
        self.addCleanup(which.stop)
        self.now = 1_000_000.0
        self.store = FakeStore()
        self.project = SimpleNamespace(path='/work/app', base='main', remote='origin', mode='push', check=None)
        self.settings = SimpleNamespace(max_running=2, task_timeout=60, fail_window=10, fail_limit=3,
                                        state_dir=os.path.join(self.dir, 'state'),
                                        project_for=lambda path: self.project)
        self.runs = Script(lambda t: outcome('done', f'did {t["title"]}', branch=f'agenthub/T{t["id"]}',
                                             worktree=f'/wt/T{t["id"]}', files=['a.py']))
        self.checks = Script((True, 'ok'))
        self.merges = Script(SimpleNamespace(status='merged', detail='origin/main abc', files=[]))
        self.ended, self.cleaned, self.kept, self.killed, self.hub_stopped = [], [], [], [], []
        self.d = Dispatcher(self.store, self.settings, runner=lambda t, p, s: self.runs.pick(t),
                            checker=lambda t, p, s, wt: self.checks.pick(t),
                            merger=lambda t, p, s: self.merges.pick(t),
                            ender=lambda t, s: self.ended.append(t['id']), clock=lambda: self.now,
                            stopper=lambda: 0, cleaner=self.clean, killer=lambda tid: self.killed.append(tid) or 1,
                            hub_stopper=lambda t, s: self.hub_stopped.append(t['id']) or 0)

    def clean(self, task, project, keep_branch=False):
        (self.kept if keep_branch else self.cleaned).append(task['id'])

    def add(self, title, **f):
        return self.store.add(project='/work/app', title=title, brief=f'do {title}', **f)

    def step(self):
        started = self.d.tick()
        self.assertTrue(self.d.wait(5))
        return started

    def state(self, tid):
        return self.store.get(tid)['state']

    def inbox(self):
        path = os.path.join(self.settings.state_dir, 'inbox.md')
        return read(path) if os.path.exists(path) else ''


class TickTest(Base):
    def test_starts_up_to_max_running(self):
        ids = [self.add(f't{i}') for i in range(5)]
        self.runs.gate = threading.Event()
        self.assertEqual(self.d.tick(), ids[:2])
        self.assertEqual(self.d.tick(), [])   # both slots taken
        self.assertEqual([self.state(i) for i in ids], ['running', 'running', 'queued', 'queued', 'queued'])
        self.runs.gate.set()
        self.assertTrue(self.d.wait(5))
        self.assertEqual(self.step(), ids[2:4])
        self.assertEqual([self.state(i) for i in ids[:4]], ['done'] * 4)

    def test_deps_wait_for_done(self):
        a = self.add('a')
        b = self.add('b', deps=[a])
        self.assertEqual(self.step(), [a])
        self.assertEqual(self.state(b), 'queued')
        self.assertEqual(self.step(), [b])
        self.assertEqual(self.state(b), 'done')

    def test_done_path_stores_result_and_ends_session(self):
        a = self.add('a')
        self.step()
        t = self.store.get(a)
        self.assertEqual((t['state'], t['branch'], t['worktree'], t['files']), ('done', 'agenthub/T1', '/wt/T1', ['a.py']))
        self.assertEqual(t['result']['summary'], 'did a')
        self.assertEqual(t['result']['merge'], 'origin/main abc')
        self.assertEqual(self.ended, [a])
        self.assertIn('running -> merging', [d for _, w, d in self.store.log if w == 'state'])

    def test_cancelled_while_running_keeps_cancelled(self):
        a = self.add('a')
        self.runs.gate = threading.Event()
        self.d.tick()
        self.store.cancel(a)
        self.runs.gate.set()
        self.d.wait(5)
        self.assertEqual(self.state(a), 'cancelled')
        self.assertEqual(self.merges.calls, [])


class OutcomeTest(Base):
    def test_check_failure_retries_with_tail_then_fails(self):
        a = self.add('a')
        self.checks.by_title['a'] = [(False, 'assert 1 == 2')]
        self.step()
        t = self.store.get(a)
        self.assertEqual((t['state'], t['attempts']), ('queued', 1))
        self.assertIn('Attempt 1 failed: check failed', t['brief'])
        self.assertIn('assert 1 == 2', t['brief'])
        self.step()
        t = self.store.get(a)
        self.assertEqual((t['state'], t['attempts']), ('failed', 2))
        self.assertIn('T1 failed', self.inbox())
        self.assertEqual(self.merges.calls, [])

    def test_failed_and_timeout_spend_attempts(self):
        a = self.add('a', max_attempts=3)
        self.runs.by_title['a'] = [outcome('failed', 'broke', log='line1\nline2'), outcome('timeout', 'slow'),
                                   outcome('failed', 'again')]
        self.step()
        self.assertIn('failed: broke', self.store.get(a)['brief'])
        self.assertIn('line2', self.store.get(a)['brief'])
        self.step()
        self.assertIn('timeout: slow', self.store.get(a)['brief'])
        self.step()
        self.assertEqual((self.state(a), self.store.get(a)['attempts']), ('failed', 3))
        self.assertEqual(self.store.get(a)['result']['reason'], 'failed: again')

    def test_executor_exception_is_a_failure(self):
        a = self.add('a', max_attempts=1)
        self.runs.by_title['a'] = [lambda t: 1 / 0]
        self.step()
        self.assertEqual(self.state(a), 'failed')
        self.assertIn('ZeroDivisionError', self.store.get(a)['result']['reason'])

    def test_question_goes_to_owner(self):
        a = self.add('a')
        self.runs.by_title['a'] = [outcome('question', 'stuck', question='which port?')]
        self.step()
        t = self.store.get(a)
        self.assertEqual((t['state'], t['question'], t['attempts']), ('needs_owner', 'which port?', 0))
        self.assertIn('T1 asks', self.inbox())
        self.assertIn('which port?', self.inbox())
        self.assertEqual(os.stat(os.path.join(self.settings.state_dir, 'inbox.md')).st_mode & 0o777, 0o600)
        self.assertEqual(self.ended, [a])

    def test_limit_pauses_until_reset_then_resumes(self):
        a, b = self.add('a'), self.add('b')
        self.settings.max_running = 1
        self.runs.by_title['a'] = [outcome('limit', 'usage limit', reset_at=self.now + 600), outcome('done', 'ok')]
        self.step()
        self.assertEqual((self.state(a), self.store.get(a)['attempts']), ('queued', 0))
        self.assertEqual(self.store.meta_get('paused_until'), f'{self.now + 600:.0f}')
        self.assertIn('usage limit', self.inbox())
        self.assertEqual(self.step(), [])   # nothing new before the reset
        self.now += 601
        self.assertEqual(self.step(), [a])
        self.assertIsNone(self.store.meta_get('paused_until'))
        self.assertEqual(self.state(a), 'done')
        self.assertEqual(self.step(), [b])

    def test_limit_without_reset_pauses_thirty_minutes(self):
        self.add('a')
        self.runs.by_title['a'] = [outcome('limit', 'rate limited')]
        self.step()
        self.assertEqual(self.store.meta_get('paused_until'), f'{self.now + 1800:.0f}')

    def test_limit_with_a_past_reset_still_pauses_a_minute(self):
        self.add('a')
        self.runs.by_title['a'] = [outcome('limit', 'usage limit', reset_at=self.now - 3600)]
        self.step()
        self.assertEqual(self.store.meta_get('paused_until'), f'{self.now + 60:.0f}')   # no tight loop

    def test_shed_requeues_without_attempt(self):
        a = self.add('a')
        self.runs.by_title['a'] = [outcome('shed', 'exit 75'), outcome('done', 'ok')]
        self.step()
        self.assertEqual((self.state(a), self.store.get(a)['attempts']), ('queued', 0))
        self.assertIsNone(self.store.meta_get('paused_until'))
        self.step()
        self.assertEqual(self.state(a), 'done')

    def test_refused_fails_and_pauses(self):
        a, b = self.add('a'), self.add('b')
        self.settings.max_running = 1
        self.runs.by_title['a'] = [outcome('refused', 'unknown_kind agent')]
        self.step()
        self.assertEqual(self.state(a), 'failed')
        self.assertIn('unknown_kind agent', self.store.meta_get('paused'))
        self.assertIn('tasks paused', self.inbox())
        self.assertEqual(self.step(), [])
        self.assertEqual(self.state(b), 'queued')

    def test_kept_branch_is_done_and_keeps_the_branch(self):
        a = self.add('a')
        b = self.add('b', deps=[a])
        self.settings.max_running = 1
        self.merges.by_title['a'] = [SimpleNamespace(status='kept', detail='2 commit(s) ahead', files=[])]
        self.step()
        t = self.store.get(a)
        self.assertEqual((t['state'], t['question'], t['result']['kept']), ('done', None, '2 commit(s) ahead'))
        self.assertIn('T1 branch ready: agenthub/T1 (a): 2 commit(s) ahead', self.inbox())
        self.assertEqual((self.kept, self.cleaned), ([a], []))   # worktree goes, branch stays for the owner
        self.assertEqual(self.ended, [a])
        self.assertEqual(self.step(), [b])   # a dependent starts; no loop through the owner
        self.assertEqual(len(self.merges.calls), 2)

    def test_landing_check_failed_takes_failed_path(self):
        a = self.add('a')
        self.merges.by_title['a'] = [SimpleNamespace(status='check_failed', detail='check exited 1: make test\nboom',
                                                     files=[]),
                                     SimpleNamespace(status='merged', detail='origin/main def', files=[])]
        self.step()
        t = self.store.get(a)
        self.assertEqual((t['state'], t['attempts']), ('queued', 1))
        self.assertIn('boom', t['brief'])
        self.step()
        self.assertEqual(self.state(a), 'done')

    def test_landing_check_shed_lands_again_without_attempt(self):
        a = self.add('a')
        self.merges.by_title['a'] = [SimpleNamespace(status='check_failed', detail='check exited 75: make test',
                                                     files=[]),
                                     SimpleNamespace(status='merged', detail='origin/main def', files=[])]
        self.step()
        self.assertEqual((self.state(a), self.store.get(a)['attempts']), ('merging', 0))
        self.now += 59
        self.step()
        self.assertEqual(len(self.merges.calls), 1)   # backs off: not landed again within a minute
        self.now += 1
        self.step()
        self.assertEqual(self.state(a), 'done')
        self.assertEqual(len(self.runs.calls), 1)

    def test_push_race_lands_again_then_asks_owner(self):
        a = self.add('a')
        race = SimpleNamespace(status='conflict', detail='origin/main moved again', files=[])
        self.merges.by_title['a'] = [race]
        self.step()
        self.assertEqual(self.state(a), 'merging')
        self.step()
        self.assertEqual(len(self.merges.calls), 1)   # backs off after a race
        self.now += 60
        self.step()
        self.assertEqual(self.state(a), 'merging')
        self.now += 60
        self.step()
        t = self.store.get(a)
        self.assertEqual(t['state'], 'needs_owner')
        self.assertIn('moving base 3 times', t['question'])
        self.assertEqual(len(self.merges.calls), 3)
        self.assertEqual([x for x in self.store.list() if x['kind'] == 'merge'], [])

    def test_unknown_project_fails(self):
        a = self.add('a')

        def gone(path):
            raise KeyError(path)
        self.settings.project_for = gone
        self.step()
        self.assertEqual(self.state(a), 'failed')
        self.assertIn('no project config', self.store.get(a)['result']['reason'])


class DependencyTest(Base):
    def test_failed_or_cancelled_dependency_fails_dependents_without_quality_stop(self):
        self.settings.fail_limit = 2
        a = self.add('a', max_attempts=1)
        b = self.add('b', deps=[a])
        c = self.add('c', deps=[b])
        x = self.add('x')
        y = self.add('y', deps=[x])
        self.store.cancel(x)
        self.runs.by_title['a'] = [outcome('failed', 'broke')]
        self.settings.max_running = 1
        self.step()
        self.assertEqual(self.state(a), 'failed')
        self.assertEqual(self.store.get(y)['result']['reason'], f'dependency T{x} cancelled')
        self.step()
        self.assertEqual([self.state(i) for i in (b, c)], ['failed', 'failed'])
        self.assertEqual(self.store.get(b)['result']['reason'], f'dependency T{a} failed')
        self.assertEqual(self.store.get(c)['result']['reason'], f'dependency T{b} failed')   # same tick, chained
        self.assertIn(f'T{b} failed: b: dependency T{a} failed', self.inbox())
        self.assertIsNone(self.store.meta_get('paused'))   # one real failure, not four
        self.assertEqual(self.runs.calls, [a])
        self.assertEqual(self.ended, [a])


class CancelTest(Base):
    def test_cancel_stops_the_executor_then_removes_the_worktree_once(self):
        a = self.add('a')
        self.runs.gate = threading.Event()
        self.d.tick()
        self.store.update(a, worktree='/wt/T1')
        self.store.cancel(a)
        self.d.tick()
        self.d.tick()
        self.assertEqual(self.killed, [a, a])   # every tick while the step holds it
        self.assertEqual(self.cleaned, [])      # not while the executor may still write there
        self.assertEqual([w for i, w, _ in self.store.log if i == a].count('cancel'), 1)
        self.runs.gate.set()
        self.assertTrue(self.d.wait(5))
        self.step()
        self.step()
        self.assertEqual(self.cleaned, [a])
        t = self.store.get(a)
        self.assertEqual((t['state'], t['worktree']), ('cancelled', None))
        self.assertEqual(self.merges.calls, [])
        self.assertEqual(self.killed, [a, a])

    def test_cancelled_parent_waits_for_its_merge_task_and_merge_task_keeps_the_worktree(self):
        a = self.add('a')
        self.merges.by_title['a'] = [SimpleNamespace(status='conflict', detail='c', files=['a.py'])]
        self.step()
        m = [t for t in self.store.list() if t['kind'] == 'merge'][0]
        self.store.cancel(a)
        self.runs.gate = threading.Event()
        self.d.tick()   # the merge task runs in the parent's worktree
        self.assertEqual(self.cleaned, [])
        self.store.cancel(m['id'])
        self.d.tick()
        self.assertEqual(self.killed, [m['id']])
        self.runs.gate.set()
        self.assertTrue(self.d.wait(5))
        self.step()
        self.assertEqual(self.cleaned, [a])   # the parent's worktree, once; the merge task's is the same one
        self.assertIsNone(self.store.get(a)['worktree'])
        self.assertEqual(self.store.get(m['id'])['worktree'], '/wt/T1')


class LandingRaceTest(Base):
    def test_no_second_merge_task_while_one_is_open(self):
        a = self.add('a')
        self.merges.by_title['a'] = [SimpleNamespace(status='conflict', detail='c', files=['a.py'])]
        self.step()
        self.assertEqual(len([t for t in self.store.list() if t['kind'] == 'merge']), 1)
        self.d.open_merge_task(self.store.get(a), self.project, 'c', ['a.py'])
        self.assertEqual(len([t for t in self.store.list() if t['kind'] == 'merge']), 1)
        self.assertIn('still open', [d for i, w, d in self.store.log if i == a and w == 'conflict'][-1])

    def test_resume_rereads_merge_tasks_after_the_busy_check(self):
        a = self.add('a')
        self.store.transition(a, 'queued', 'merging', worktree='/wt/T1', branch='agenthub/T1')
        plain = self.store.list

        def stale(state=None, project=None):   # a worker opens a merge task right after the list was read
            out = plain(state, project)
            if state == 'merging' and not [t for t in plain() if t['kind'] == 'merge']:
                self.store.add(project='/work/app', title=f'merge T{a}', brief='m', kind='merge', parent=a)
            return out
        self.store.list = stale
        m = a + 1
        self.assertEqual(self.d.tick(), [m])   # the merge task starts; the parent is not landed beside it
        self.assertTrue(self.d.wait(5))
        self.assertEqual(self.merges.calls, [])
        self.assertEqual(self.state(a), 'merging')
        self.store.list = plain
        self.step()
        self.assertEqual((self.merges.calls, self.state(a)), ([a], 'done'))


class WorkerDeathTest(Base):
    def test_a_dead_worker_puts_its_task_back(self):
        a = self.add('a')

        def locked(*args):
            raise sqlite3.OperationalError('database is locked')
        self.d.checked = locked
        self.step()
        t = self.store.get(a)
        self.assertEqual((t['state'], t['attempts']), ('queued', 0))
        whats = [w for i, w, _ in self.store.log if i == a]
        self.assertIn('error', whats)
        self.assertIn('requeued', whats)

    def test_a_task_that_keeps_killing_its_worker_fails(self):
        a = self.add('a')

        def broken(*args):
            raise KeyError('bug')
        self.d.checked = broken
        for _ in range(3):
            self.step()
        t = self.store.get(a)
        self.assertEqual(t['state'], 'failed')
        self.assertIn('died 3 times', t['result']['reason'])
        self.assertEqual(self.step(), [])   # no fourth start


class QualityTest(Base):
    def test_too_many_failures_pause(self):
        self.settings.fail_limit = 2
        ids = [self.add(f't{i}', max_attempts=1) for i in range(4)]
        self.runs.default = outcome('failed', 'broke')
        self.step()
        self.assertEqual(self.store.meta_get('paused'), '2 of the last 10 tasks failed')
        self.assertIn('tasks paused', self.inbox())
        self.assertEqual(self.step(), [])
        self.assertEqual([self.state(i) for i in ids[2:]], ['queued', 'queued'])
        self.store.meta_set('paused', None)   # `agenthub task resume`
        self.runs.default = outcome('done', 'fine', worktree='/wt', branch='b')
        self.step()
        self.assertIsNone(self.store.meta_get('paused'))   # a success after the resume does not pause again


class ConflictTest(Base):
    def git(self, *args):
        subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', *args], cwd=self.repo,
                       check=True, capture_output=True)

    def test_conflict_opens_merge_task_then_lands_original(self):
        self.repo = os.path.join(self.dir, 'repo')
        os.makedirs(self.repo)
        self.git('init', '-q', '-b', 'main')
        with open(os.path.join(self.repo, 'a.py'), 'w') as f:
            f.write('x = 1\n')
        self.git('add', 'a.py')
        self.git('commit', '-qm', 'base')
        self.git('checkout', '-qb', 'agenthub/T1')
        with open(os.path.join(self.repo, 'a.py'), 'w') as f:
            f.write('x = 2\n')
        self.git('commit', '-qam', 'first task')
        self.project.path = self.repo

        first, second = self.add('first'), self.add('second')
        self.settings.max_running = 1
        self.step()
        self.assertEqual(self.state(first), 'done')
        self.merges.by_title['second'] = [SimpleNamespace(status='conflict', detail='conflicts in 1 file(s)',
                                                          files=['a.py']),
                                          SimpleNamespace(status='merged', detail='origin/main fff', files=[])]
        self.step()
        self.assertEqual(self.state(second), 'merging')
        child = [t for t in self.store.list() if t['kind'] == 'merge']
        self.assertEqual(len(child), 1)
        m = child[0]
        self.assertEqual((m['title'], m['parent'], m['project'], m['worktree'], m['branch']),
                         ('merge T2', second, '/work/app', '/wt/T2', 'agenthub/T2'))
        self.assertIn('do second', m['brief'])
        self.assertIn('did second', m['brief'])
        self.assertIn('Landed before: T1: first', m['brief'])
        self.assertIn('+x = 2', m['brief'])        # the earlier task's diff of the shared file
        self.assertIn('The queue rebases the branch onto origin/main', m['brief'])
        self.assertIn('the files with conflicts: a.py', m['brief'])
        self.assertIn('Do not run git commands', m['brief'])
        self.assertIn('the queue finishes the rebase and lands the branch', m['brief'])
        self.assertIn('conflict', [w for i, w, _ in self.store.log if i == second])

        self.assertEqual(self.step(), [m['id']])   # the merge task runs; the original waits
        self.assertEqual(self.state(m['id']), 'done')
        self.assertEqual(self.state(second), 'merging')
        self.assertEqual(self.merges.calls.count(m['id']), 0)   # a merge task is not landed itself
        self.step()
        self.assertEqual(self.state(second), 'done')
        self.assertEqual(sorted(self.cleaned), [first, second, m['id']])   # landed: worktrees go, merger's too

    def test_brief_shows_every_commit_a_landed_task_added(self):
        self.repo = os.path.join(self.dir, 'repo')
        os.makedirs(self.repo)
        self.git('init', '-q', '-b', 'main')
        path = os.path.join(self.repo, 'a.py')
        for n, text in enumerate(('x = 1\n', 'x = 1\ny = 2\n', 'x = 1\ny = 2\nz = 3\n')):
            with open(path, 'w') as f:
                f.write(text)
            self.git('add', 'a.py')
            self.git('commit', '-qm', f'commit {n}')
        rev = lambda r: subprocess.run(['git', 'rev-parse', r], cwd=self.repo, capture_output=True,
                                       text=True).stdout.strip()
        text = dmod.changes(self.repo, 'agenthub/T1-gone', ['a.py'], f'origin/main {rev("HEAD~2")}..{rev("HEAD")}')
        self.assertIn('commit 1', text)
        self.assertIn('commit 2', text)
        self.assertIn('+y = 2', text)
        self.assertIn('+z = 3', text)
        self.assertNotIn('commit 0', text.splitlines())   # the subject line; a hash may start with 0

    def test_failed_merge_task_fails_original(self):
        a = self.add('a')
        self.merges.by_title['a'] = [SimpleNamespace(status='conflict', detail='c', files=['a.py'])]
        self.step()
        m = [t for t in self.store.list() if t['kind'] == 'merge'][0]
        self.runs.by_title[m['title']] = [outcome('failed', 'cannot resolve')]
        self.store.update(m['id'], max_attempts=1)
        self.step()
        self.assertEqual(self.state(m['id']), 'failed')
        self.step()
        self.assertEqual(self.state(a), 'failed')
        self.assertIn(f'merge task T{m["id"]} ended failed', self.store.get(a)['result']['reason'])


class DaemonTest(Base):
    def test_recover_requeues_running_and_relands_merging(self):
        a, b = self.add('a'), self.add('b')
        self.store.transition(a, 'queued', 'running')
        self.store.transition(b, 'queued', 'merging', worktree='/wt/T2', branch='agenthub/T2')
        self.assertEqual(self.d.recover(), [a])
        self.assertEqual(self.hub_stopped, [a])   # its hub runs from before the restart are stopped first
        self.assertEqual((self.state(a), self.store.get(a)['attempts']), ('queued', 0))
        self.assertEqual(self.state(b), 'merging')
        self.step()
        self.assertEqual((self.state(a), self.state(b)), ('done', 'done'))
        self.assertEqual(self.runs.calls, [a])

    def test_serve_runs_recovery_and_stops(self):
        a = self.add('a')
        self.store.transition(a, 'queued', 'running')
        self.d.stopping.set()
        result = []
        t = threading.Thread(target=lambda: result.append(self.d.serve(interval=0.01, grace=1)))
        t.start()
        t.join(5)
        self.assertEqual(result, [0])
        self.assertEqual(self.state(a), 'queued')

    def test_second_instance_exits(self):
        os.makedirs(self.settings.state_dir)
        fd = os.open(os.path.join(self.settings.state_dir, 'dispatcher.lock'), os.O_RDWR | os.O_CREAT)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with mock.patch('sys.stderr') as err:
            self.assertEqual(self.d.serve(interval=0.01), 78)
        self.assertIn('another dispatcher', ''.join(c.args[0] for c in err.write.call_args_list))

    def test_shutdown_requeues_what_does_not_finish(self):
        a = self.add('a')
        self.runs.gate = threading.Event()
        stopped = []
        self.d.stopper = lambda: stopped.append('executors')
        self.d.tick()
        self.d.shutdown(0.05, kill_wait=0.05)
        self.assertEqual(stopped, ['executors'])   # what outlives the grace is stopped, not left running
        self.assertEqual((self.state(a), self.store.get(a)['attempts']), ('queued', 0))
        self.runs.gate.set()   # the late outcome finds the task gone from 'running' and changes nothing
        self.assertTrue(self.d.wait(5))
        self.assertEqual(self.state(a), 'queued')
        self.assertEqual(self.merges.calls, [])

    def test_executor_stopped_with_the_dispatcher_queues_again_without_attempt(self):
        a = self.add('a')
        self.runs.gate = threading.Event()
        self.runs.by_title['a'] = [outcome('failed', 'killed by SIGTERM')]
        self.d.tick()
        self.d.stopping.set()
        self.runs.gate.set()
        self.assertTrue(self.d.wait(5))
        self.assertEqual((self.state(a), self.store.get(a)['attempts']), ('queued', 0))
        self.assertIn('interrupted', [w for i, w, _ in self.store.log if i == a])

    def test_stopping_takes_nothing_new(self):
        self.add('a')
        self.d.stopping.set()
        self.assertEqual(self.d.tick(), [])


class NotifyTest(unittest.TestCase):
    def test_writes_dated_line(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(dmod.shutil, 'which', return_value=None):
            notify(d, 'T3 asks', 'which\nport?', clock=lambda: 0)
            text = read(os.path.join(d, 'inbox.md'))
        self.assertRegex(text, r'^- \d{4}-\d\d-\d\d \d\d:\d\d T3 asks: which port\?\n$')

    def test_never_raises(self):
        with tempfile.TemporaryDirectory() as d:
            blocker = os.path.join(d, 'file')
            open(blocker, 'w').close()
            script = os.path.join(d, 'notify-send')
            with open(script, 'w') as f:
                f.write('#!/bin/sh\nexit 3\n')
            os.chmod(script, 0o755)
            with mock.patch.object(dmod.shutil, 'which', return_value=script):
                notify(os.path.join(blocker, 'state'), 'x', 'y')   # the state dir cannot be made
            with mock.patch.object(dmod.shutil, 'which', return_value=os.path.join(d, 'missing')):
                notify(d, 'x', 'y')
            with mock.patch.object(dmod.subprocess, 'run', side_effect=subprocess.TimeoutExpired('n', 5)), \
                    mock.patch.object(dmod.shutil, 'which', return_value=script):
                notify(d, 'x', 'y')


if __name__ == '__main__':
    unittest.main()
