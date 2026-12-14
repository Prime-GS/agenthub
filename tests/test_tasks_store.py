import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from agenthub.config import ConfigError
from agenthub.tasks import settings as ts
from agenthub.tasks.store import Store


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, 'state', 'tasks.db'))

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, title='t', **f):
        return self.store.add(project='/repo', title=title, brief='do it', **f)

    def test_the_database_is_the_owners_only(self):
        self.assertEqual(os.stat(self.store.path).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(os.path.dirname(self.store.path)).st_mode & 0o777, 0o700)


class StoreTest(StoreCase):
    def test_add_defaults_and_json_fields(self):
        tid = self.add(deps=[], result=None)
        task = self.store.get(tid)
        self.assertEqual((task['state'], task['kind'], task['attempts'], task['max_attempts'], task['priority']),
                         ('queued', 'work', 0, 2, 0))
        self.assertEqual(task['deps'], [])
        self.store.update(tid, result={'summary': 's'}, files=['a.py'])
        task = self.store.get(tid)
        self.assertEqual((task['result'], task['files']), ({'summary': 's'}, ['a.py']))
        self.assertIsNone(self.store.get(999))
        with self.assertRaises(ValueError):
            self.store.add(project='/repo', title='t', brief='b', nosuch=1)
        with self.assertRaises(ValueError):
            self.store.add(project='/repo', title='t', brief='')

    def test_state_machine_and_events(self):
        tid = self.add()
        self.assertTrue(self.store.transition(tid, 'queued', 'running', attempts=1, branch='task/1'))
        self.assertFalse(self.store.transition(tid, 'queued', 'running'))
        self.assertTrue(self.store.transition(tid, ('running', 'merging'), 'merging'))
        self.assertTrue(self.store.transition(tid, 'merging', 'done', files=['x']))
        task = self.store.get(tid)
        self.assertEqual((task['state'], task['attempts'], task['branch'], task['files']), ('done', 1, 'task/1', ['x']))
        changes = [e['detail'] for e in self.store.events(tid) if e['what'] == 'state']
        self.assertEqual(changes, ['queued -> running', 'running -> merging', 'merging -> done'])
        with self.assertRaises(ValueError):
            self.store.transition(tid, 'done', 'nowhere')
        self.store.event(tid, 'note', 'hello')
        self.assertEqual(self.store.events(tid)[-1]['detail'], 'hello')

    def test_ready_orders_by_priority_then_age_and_waits_for_deps(self):
        low = self.add('low')
        high = self.add('high', priority=5)
        later_low = self.add('later low')
        child = self.add('child', deps=[low], priority=9)
        later = self.add('not yet', not_before=time.time() + 3600, priority=9)
        self.assertEqual([t['id'] for t in self.store.ready(10)], [high, low, later_low])
        self.assertEqual([t['id'] for t in self.store.ready(1)], [high])
        self.assertEqual(self.store.ready(0), [])
        self.store.transition(low, 'queued', 'running')
        self.assertNotIn(child, [t['id'] for t in self.store.ready(10)])
        self.store.transition(low, 'running', 'failed')
        self.assertNotIn(child, [t['id'] for t in self.store.ready(10)])
        self.store.update(low, state='done')
        self.assertEqual(self.store.ready(10)[0]['id'], child)
        self.assertNotIn(later, [t['id'] for t in self.store.ready(10)])

    def test_cas_race_has_one_winner(self):
        for _ in range(5):
            tid = self.add()
            barrier = threading.Barrier(8)
            wins = []

            def take():
                barrier.wait()
                wins.append(self.store.transition(tid, 'queued', 'running'))

            threads = [threading.Thread(target=take) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(wins.count(True), 1)
            self.assertEqual(len([e for e in self.store.events(tid) if e['what'] == 'state']), 1)

    def test_answer_only_from_needs_owner(self):
        tid = self.add()
        self.assertFalse(self.store.answer(tid, 'yes'))
        self.store.transition(tid, 'queued', 'running')
        self.store.transition(tid, 'running', 'needs_owner', question='which db?')
        self.assertTrue(self.store.answer(tid, 'sqlite'))
        task = self.store.get(tid)
        self.assertEqual(task['state'], 'queued')
        self.assertIsNone(task['question'])
        self.assertEqual(task['brief'], "do it\n\nOwner's answer: sqlite")
        self.assertFalse(self.store.answer(tid, 'again'))

    def test_cancel_any_non_terminal(self):
        for state in ('queued', 'running', 'merging', 'needs_owner'):
            tid = self.add()
            if state != 'queued':
                self.store.update(tid, state=state)
            self.assertTrue(self.store.cancel(tid), state)
            self.assertEqual(self.store.get(tid)['state'], 'cancelled')
        for state in ('done', 'failed', 'cancelled'):
            tid = self.add()
            self.store.update(tid, state=state)
            self.assertFalse(self.store.cancel(tid), state)
            self.assertEqual(self.store.get(tid)['state'], state)
        self.assertFalse(self.store.cancel(999))

    def test_recent_outcomes_newest_work_first(self):
        a, b, c, m = self.add(), self.add(), self.add(), self.add(kind='merge')
        self.store.update(a, state='done')
        self.store.update(b, state='failed')
        self.store.update(m, state='failed')
        self.store.update(c, state='cancelled')
        self.assertEqual(self.store.recent_outcomes(10), ['failed', 'done'])
        self.assertEqual(self.store.recent_outcomes(1), ['failed'])
        dep = self.add()
        self.store.update(dep, state='failed', result={'reason': f'dependency T{b} failed', 'dependency': b})
        bad = self.add()
        self.store.update(bad, state='failed', result='not json')
        self.assertEqual(self.store.recent_outcomes(10), ['failed', 'failed', 'done'])   # the dependent is left out

    def test_list_and_meta(self):
        a = self.add()
        self.store.add(project='/other', title='o', brief='b')
        self.assertEqual([t['id'] for t in self.store.list(project='/repo')], [a])
        self.assertEqual(len(self.store.list(state='queued')), 2)
        self.assertEqual(self.store.meta_get('paused', 'no'), 'no')
        self.store.meta_set('paused', 'by hand')
        self.store.meta_set('paused', 'again')
        self.assertEqual(self.store.meta_get('paused'), 'again')
        self.store.meta_set('paused', None)
        self.assertIsNone(self.store.meta_get('paused'))

    def test_second_process_view_shares_the_file(self):
        tid = self.add()
        other = Store(self.store.path)
        self.assertTrue(other.transition(tid, 'queued', 'running'))
        self.assertEqual(self.store.get(tid)['state'], 'running')


class SettingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = mock.patch.dict(os.environ, {'AGENTHUB_CONFIG': os.path.join(self.tmp.name, 'nohub.toml'),
                                                'XDG_STATE_HOME': os.path.join(self.tmp.name, 'xdg')})
        self.env.start()
        self.addCleanup(self.env.stop)

    def write(self, text):
        path = os.path.join(self.tmp.name, 'tasks.toml')
        with open(path, 'w') as f:
            f.write(text)
        return path

    def test_defaults_when_file_missing(self):
        s = ts.load_settings(os.path.join(self.tmp.name, 'missing.toml'))
        self.assertEqual((s.max_running, s.task_timeout, s.fail_window, s.fail_limit, s.claude, s.agenthub),
                         (4, 2700.0, 10, 3, 'claude', 'agenthub'))
        self.assertEqual(s.state_dir, os.path.join(self.tmp.name, 'xdg', 'agenthub', 'tasks'))
        self.assertEqual(s.projects, [])

    def test_max_running_from_hub_agents_pool(self):
        with open(os.environ['AGENTHUB_CONFIG'], 'w') as f:
            f.write('[pools]\nagents = 2\n')
        self.assertEqual(ts.load_settings(self.write('')).max_running, 2)
        with open(os.environ['AGENTHUB_CONFIG'], 'w') as f:
            f.write('[pools\n')
        self.assertEqual(ts.load_settings(self.write('')).max_running, 4)

    def test_env_path_and_projects(self):
        repo = os.path.join(self.tmp.name, 'repo')
        os.makedirs(os.path.join(repo, '.git'))
        os.makedirs(os.path.join(repo, 'src', 'deep'))
        path = self.write(f'[tasks]\nmax_running = 3\ntask_timeout = "10m"\nstate_dir = "{self.tmp.name}/st"\n'
                          f'[[projects]]\npath = "{repo}"\nmode = "push"\ncheck = "make test"\npriority = 2\n'
                          f'[[projects]]\npath = "{self.tmp.name}/solo"\nremote = ""\n')
        with mock.patch.dict(os.environ, {'AGENTHUB_TASKS_CONFIG': path}):
            s = ts.load_settings()
        self.assertEqual((s.max_running, s.task_timeout, s.state_dir), (3, 600.0, f'{self.tmp.name}/st'))
        p = s.project_for(os.path.join(repo, 'src', 'deep'))
        self.assertEqual((p.path, p.mode, p.check, p.priority, p.base, p.remote),
                         (os.path.realpath(repo), 'push', 'make test', 2, 'main', 'origin'))
        self.assertIsNone(s.projects[1].remote)
        other = os.path.join(self.tmp.name, 'other')
        os.makedirs(os.path.join(other, '.git'))
        os.makedirs(os.path.join(other, 'pkg'))
        d = s.project_for(os.path.join(other, 'pkg'))
        self.assertEqual((d.path, d.mode, d.remote), (os.path.realpath(other), 'branch', 'origin'))

    def test_errors_name_the_key(self):
        cases = {
            '[tasks]\nmax_running = 0\n': 'tasks.max_running',
            '[tasks]\ntask_timeout = "soon"\n': 'tasks.task_timeout',
            '[tasks]\nfail_limit = "3"\n': 'tasks.fail_limit',
            '[tasks]\nmax_runing = 2\n': 'tasks.max_runing',
            '[[projects]]\nbase = "main"\n': 'projects[0].path',
            '[[projects]]\npath = "/r"\nmode = "pr"\n': 'projects[0].mode',
            '[[projects]]\npath = "/r"\nmode = "push"\nremote = ""\n': 'projects[0].remote',
            '[[projects]]\npath = "/r"\npriority = "high"\n': 'projects[0].priority',
            '[[projects]]\npath = "/r"\nchek = "x"\n': 'projects[0].chek',
            '[task]\n': 'task',
            '[tasks\n': 'tasks.toml',
        }
        for text, key in cases.items():
            with self.assertRaises(ConfigError, msg=text) as e:
                ts.load_settings(self.write(text))
            self.assertIn(key, str(e.exception), text)

    def test_project_for_outside_git(self):
        s = ts.build_settings({'tasks': {'max_running': 1}})
        with mock.patch.object(ts, 'git_root', return_value=None):
            with self.assertRaises(ConfigError):
                s.project_for(self.tmp.name)


if __name__ == '__main__':
    unittest.main()
