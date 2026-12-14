import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

from agenthub.__main__ import main
from agenthub.tasks.store import Store


class TaskCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = self.tmp.name
        self.repo = os.path.join(root, 'proj')
        os.makedirs(os.path.join(self.repo, '.git'))
        os.makedirs(os.path.join(self.repo, 'sub'))
        self.state = os.path.join(root, 'state')
        conf = os.path.join(root, 'tasks.toml')
        with open(conf, 'w') as f:
            f.write(f'[tasks]\nmax_running = 2\nstate_dir = "{self.state}"\n'
                    f'[[projects]]\npath = "{self.repo}"\npriority = 3\n')
        env = mock.patch.dict(os.environ, {'AGENTHUB_TASKS_CONFIG': conf,
                                           'AGENTHUB_CONFIG': os.path.join(root, 'nohub.toml')})
        env.start()
        self.addCleanup(env.stop)

    @property
    def store(self):
        return Store(os.path.join(self.state, 'tasks.db'))

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def add(self, *extra, title='Fix it'):
        code, out, err = self.run_cli('task', 'add', '--project', os.path.join(self.repo, 'sub'), '--title', title,
                                      '--brief', 'Do the thing', *extra)
        self.assertEqual(code, 0, err)
        return int(out.strip())

    def test_add_ls_show(self):
        a = self.add()
        b = self.add('--after', str(a), '--priority', '7', '--check', 'make test', '--agent', 'claude',
                     '--model', 'opus', '--effort', 'high', title='Second')
        task = self.store.get(b)
        self.assertEqual((task['project'], task['deps'], task['priority'], task['check_cmd'], task['effort']),
                         (os.path.realpath(self.repo), [a], 7, 'make test', 'high'))
        self.assertEqual(self.store.get(a)['priority'], 3)
        code, out, _ = self.run_cli('task', 'ls')
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), [f'   {a}  queued       proj  Fix it', f'   {b}  queued       proj  Second'])
        self.assertEqual(self.run_cli('task', 'ls', '--project', 'proj')[1].count('\n'), 2)
        self.assertEqual(self.run_cli('task', 'ls', '--project', self.repo)[1].count('\n'), 2)
        self.assertEqual(self.run_cli('task', 'ls', '--project', 'other')[1], '')
        self.assertEqual(self.run_cli('task', 'ls', '--state', 'done')[1], '')
        code, out, _ = self.run_cli('task', 'show', str(b))
        self.assertEqual(code, 0)
        self.assertIn('title: Second', out)
        self.assertIn(f'deps: [{a}]', out)
        self.assertIn('  Do the thing', out)
        self.assertIn('added', out.split('events:')[1])
        self.assertEqual(self.run_cli('task', 'show', '99')[0], 1)

    def test_show_prints_a_kept_branch(self):
        a = self.add()
        self.store.update(a, state='done', branch='agenthub/T1-fix-it',
                          result={'summary': 's', 'kept': '2 commit(s) ahead'})
        code, out, _ = self.run_cli('task', 'show', str(a))
        self.assertEqual(code, 0)
        self.assertIn('kept: branch agenthub/T1-fix-it waits for the owner: 2 commit(s) ahead', out)

    def test_add_input_errors(self):
        brief = os.path.join(self.tmp.name, 'brief.md')
        with open(brief, 'w') as f:
            f.write('From a file\n')
        code, out, _ = self.run_cli('task', 'add', '--project', self.repo, '--title', 'F', '--brief-file', brief)
        self.assertEqual(code, 0)
        self.assertEqual(self.store.get(int(out))['brief'], 'From a file\n')
        bad = [
            ('--project', self.repo, '--title', 'T'),
            ('--project', self.repo, '--title', 'T', '--brief', 'x', '--brief-file', brief),
            ('--project', self.repo, '--brief', 'x'),
            ('--project', os.path.join(self.tmp.name, 'nope'), '--title', 'T', '--brief', 'x'),
            ('--project', self.repo, '--title', 'T', '--brief', 'x', '--after', '42'),
            ('--project', self.repo, '--title', 'T', '--brief', 'x', '--after', '1,x'),
            ('--project', self.repo, '--title', 'T', '--brief', '   '),
        ]
        for argv in bad:
            code, _, err = self.run_cli('task', 'add', *argv)
            self.assertEqual(code, 2, argv)
            self.assertTrue(err.startswith('agenthub: '), err)
        self.assertEqual(len(self.store.list()), 1)

    def test_add_from_jsonl_checks_every_line_first(self):
        first = self.add()
        good = os.path.join(self.tmp.name, 'good.jsonl')
        with open(good, 'w') as f:
            f.write(json.dumps({'project': self.repo, 'title': 'A', 'brief': 'a', 'after': [first]}) + '\n\n')
            f.write(json.dumps({'project': 'proj', 'title': 'B', 'brief': 'b', 'priority': 1}) + '\n')
        bad = os.path.join(self.tmp.name, 'bad.jsonl')
        with open(bad, 'w') as f:
            f.write(json.dumps({'project': self.repo, 'title': 'A', 'brief': 'a'}) + '\n')
            f.write(json.dumps({'project': self.repo, 'title': 'B', 'brief': 'b', 'prio': 1}) + '\n')
        code, _, err = self.run_cli('task', 'add', '--from', bad)
        self.assertEqual(code, 2)
        self.assertIn('bad.jsonl:2', err)
        self.assertEqual(len(self.store.list()), 1)
        self.assertEqual(self.run_cli('task', 'add', '--from', good, '--title', 'x')[0], 2)
        code, out, err = self.run_cli('task', 'add', '--from', good)
        self.assertEqual(code, 0, err)
        a, b = map(int, out.split())
        self.assertEqual(self.store.get(a)['deps'], [first])
        self.assertEqual((self.store.get(b)['title'], self.store.get(b)['priority']), ('B', 1))

    def test_add_from_jsonl_links_parts_by_key(self):
        def batch(name, *lines):
            path = os.path.join(self.tmp.name, name)
            with open(path, 'w') as f:
                f.writelines(json.dumps(line) + '\n' for line in lines)
            return self.run_cli('task', 'add', '--from', path)
        line = lambda title, **kw: dict(project=self.repo, title=title, brief=title.lower(), **kw)
        code, out, err = batch('parts.jsonl', line('Contract', key='contract'), line('Front', after=['contract']),
                               line('Back', key='back', after='contract'), line('Glue', after=['contract', 'back']))
        self.assertEqual(code, 0, err)
        contract, front, back, glue = map(int, out.split())
        self.assertEqual([self.store.get(t)['deps'] for t in (contract, front, back, glue)],
                         [[], [contract], [contract], [contract, back]])
        for name, lines, why in (
                ('later.jsonl', [line('A', after=['b']), line('B', key='b')], "got ['b']"),       # earlier lines only
                ('twice.jsonl', [line('A', key='a'), line('B', key='a')], "key 'a' is used"),
                ('other.jsonl', [line('A', after=['contract'])], "got ['contract']")):           # keys live in one file
            code, _, err = batch(name, *lines)
            self.assertEqual(code, 2, name)
            self.assertIn(why, err)
        self.assertEqual(len(self.store.list()), 4)
        self.assertEqual(self.run_cli('task', 'add', '--project', self.repo, '--title', 'x', '--brief', 'y')[0], 0)

    def test_answer_cancel_inbox(self):
        tid = self.add()
        failed = self.add(title='Broken')
        self.assertEqual(self.run_cli('task', 'answer', str(tid), 'too', 'early')[0], 1)
        store = self.store
        store.transition(tid, 'queued', 'running')
        store.transition(tid, 'running', 'needs_owner', question='Which port?')
        store.transition(failed, 'queued', 'failed', result={'reason': 'check failed'})
        code, out, _ = self.run_cli('task', 'inbox')
        self.assertEqual(code, 0)
        self.assertIn('question: Which port?', out)
        self.assertIn('reason: check failed', out)
        self.assertEqual(self.run_cli('task', 'answer', str(tid), 'use', '8080')[0], 0)
        self.assertEqual(self.store.get(tid)['state'], 'queued')
        self.assertTrue(self.store.get(tid)['brief'].endswith("Owner's answer: use 8080"))
        self.assertEqual(self.run_cli('task', 'cancel', str(tid))[0], 0)
        code, _, err = self.run_cli('task', 'cancel', str(tid))
        self.assertEqual(code, 1)
        self.assertIn('already cancelled', err)
        self.assertNotIn('Which port', self.run_cli('task', 'inbox')[1])

    def test_pause_resume(self):
        self.assertEqual(self.run_cli('task', 'pause')[0], 0)
        self.assertEqual(self.store.meta_get('paused'), 'paused by hand')
        self.store.meta_set('paused_until', '123')
        self.assertEqual(self.run_cli('task', 'resume')[0], 0)
        self.assertIsNone(self.store.meta_get('paused'))
        self.assertIsNone(self.store.meta_get('paused_until'))

    def test_serve_without_dispatcher(self):
        with mock.patch.dict(sys.modules, {'agenthub.tasks.dispatcher': None}):
            code, _, err = self.run_cli('tasks', 'serve')
        self.assertEqual(code, 1)
        self.assertIn('dispatcher', err)

    def test_serve_calls_dispatcher(self):
        calls = []

        class Dispatcher:
            def __init__(self, store, settings):
                calls.append((store.path, settings.max_running))

            def serve(self):
                return 0

        fake = mock.Mock(Dispatcher=Dispatcher)
        with mock.patch.dict(sys.modules, {'agenthub.tasks.dispatcher': fake}):
            self.assertEqual(self.run_cli('tasks', 'serve')[0], 0)
        self.assertEqual(calls, [(os.path.join(self.state, 'tasks.db'), 2)])

    def test_bad_settings_exit_2(self):
        with open(os.environ['AGENTHUB_TASKS_CONFIG'], 'w') as f:
            f.write('[tasks]\nmax_running = "many"\n')
        code, _, err = self.run_cli('task', 'ls')
        self.assertEqual(code, 2)
        self.assertIn('tasks.max_running', err)


if __name__ == '__main__':
    unittest.main()
