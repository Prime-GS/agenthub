"""The task runner against temp git repos, with the stub `claude` and `agenthub` from tests/stubs (no hub, no
network, no tokens)."""
import json
import os
import subprocess
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from agenthub.tasks import runner
from agenthub.tasks.dispatcher import SHED

STUBS = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'stubs')
CLAUDE = os.path.join(STUBS, 'claude')
AGENTHUB = os.path.join(STUBS, 'agenthub')


def sh(cwd, *args):
    return subprocess.run(['git', '-C', cwd, *args], check=True, capture_output=True, text=True).stdout.strip()


def make_repo(path):
    os.makedirs(path)
    sh(path, 'init', '-q', '-b', 'main')
    sh(path, 'config', 'user.name', 'test')
    sh(path, 'config', 'user.email', 'test@example.invalid')
    with open(os.path.join(path, 'README'), 'w') as f:
        f.write('first\nsecond\n')
    sh(path, 'add', 'README')
    sh(path, 'commit', '-q', '-m', 'init')
    return path


class RunnerCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        self.repo = make_repo(os.path.join(self.tmp, 'repo'))
        self.project = types.SimpleNamespace(path=self.repo, base='main', remote='origin', mode='branch', check=None,
                                             agent=None, model=None, effort=None)
        self.settings = types.SimpleNamespace(claude=CLAUDE, agenthub=AGENTHUB, task_timeout=30,
                                              state_dir=os.path.join(self.tmp, 'state'))
        self.calls = os.path.join(self.tmp, 'calls.jsonl')
        env = mock.patch.dict(os.environ, {'STUB_AGENTHUB_LOG': self.calls})
        env.start()
        self.addCleanup(env.stop)

    def task(self, tid=1, brief='', **kw):
        t = {'id': tid, 'project': self.repo, 'title': 'Add a file', 'brief': brief, 'check_cmd': None,
             'agent': None, 'model': None, 'effort': None, 'attempts': 0, 'branch': None, 'worktree': None}
        t.update(kw)
        return t

    def run_task(self, task):
        return runner.run_executor(task, self.project, self.settings)

    def hub_calls(self):
        with open(self.calls) as f:
            return [json.loads(line) for line in f]

    def log_text(self, out):
        with open(out.log) as f:
            return f.read()


class WorktreeTest(RunnerCase):
    def test_new_worktree_branch_and_exclude(self):
        out = self.run_task(self.task(brief='STUB:done a.txt hello'))
        wt = os.path.join(self.repo, '.agenthub', 'worktrees', 'T1')
        self.assertEqual((out.status, out.worktree, out.branch), ('done', wt, 'agenthub/T1-add-a-file'))
        self.assertEqual(sh(wt, 'rev-parse', '--abbrev-ref', 'HEAD'), 'agenthub/T1-add-a-file')
        self.assertEqual(sh(self.repo, 'status', '--porcelain'), '')   # the worktree is hidden from the repo
        with open(os.path.join(self.repo, '.git', 'info', 'exclude')) as f:
            self.assertEqual(f.read().splitlines().count('.agenthub/'), 1)
        self.assertEqual(out.files, ['a.txt'])
        self.assertEqual(out.log, os.path.join(self.settings.state_dir, 'logs', 'T1.log'))
        self.assertEqual(os.stat(out.log).st_mode & 0o777, 0o600)   # executor output stays the owner's
        self.assertEqual(os.stat(os.path.dirname(out.log)).st_mode & 0o777, 0o700)
        self.assertEqual(out.usage['total_cost_usd'], 0.01)

    def test_reuses_the_task_worktree(self):
        first = self.run_task(self.task(brief='STUB:done a.txt one'))
        again = self.run_task(self.task(brief='STUB:done a.txt two', worktree=first.worktree, branch=first.branch,
                                        attempts=1))
        self.assertEqual((again.worktree, again.branch), (first.worktree, first.branch))
        with open(os.path.join(again.worktree, 'a.txt')) as f:
            self.assertEqual(f.read(), 'one\ntwo\n')
        with open(os.path.join(self.repo, '.git', 'info', 'exclude')) as f:
            self.assertEqual(f.read().splitlines().count('.agenthub/'), 1)
        self.assertIn('continue from it', self.log_text(again))
        self.assertEqual(len(self.log_text(again).split('\n== ')), 2)   # both attempts in one log

    def test_existing_branch_without_worktree(self):
        first = self.run_task(self.task(brief='STUB:done a.txt one'))
        sh(self.repo, 'worktree', 'remove', '--force', first.worktree)
        again = self.run_task(self.task(brief='STUB:done a.txt two', branch=first.branch))
        self.assertEqual((again.status, again.branch), ('done', first.branch))
        with open(os.path.join(again.worktree, 'a.txt')) as f:
            self.assertEqual(f.read(), 'one\ntwo\n')

    def test_exclude_from_inside_a_worktree_goes_to_the_common_dir(self):
        out = self.run_task(self.task(brief='STUB:done a.txt one'))
        runner.exclude_worktrees(out.worktree)
        with open(os.path.join(self.repo, '.git', 'info', 'exclude')) as f:
            self.assertEqual(f.read().splitlines().count('.agenthub/'), 1)

    def test_push_mode_starts_from_the_fetched_remote_base(self):
        remote = os.path.join(self.tmp, 'remote.git')
        sh(self.tmp, 'init', '-q', '--bare', '-b', 'main', remote)
        sh(self.repo, 'remote', 'add', 'origin', remote)
        sh(self.repo, 'push', '-q', 'origin', 'main')
        other = os.path.join(self.tmp, 'other')
        sh(self.tmp, 'clone', '-q', remote, other)
        with open(os.path.join(other, 'remote.txt'), 'w') as f:
            f.write('from the remote\n')
        sh(other, 'add', 'remote.txt')
        sh(other, '-c', 'user.name=o', '-c', 'user.email=o@example.invalid', 'commit', '-q', '-m', 'remote work')
        sh(other, 'push', '-q', 'origin', 'main')
        self.project.mode = 'push'
        out = self.run_task(self.task(brief='STUB:done a.txt hello'))
        self.assertTrue(os.path.exists(os.path.join(out.worktree, 'remote.txt')))
        self.assertEqual(out.files, ['a.txt'])   # diffed against origin/main, not the older local main

    def test_a_plain_folder_inside_the_repo_is_not_a_worktree(self):
        plain = os.path.join(self.repo, 'docs')
        os.makedirs(plain)
        self.assertFalse(runner.is_worktree(plain))
        self.assertFalse(runner.is_worktree(os.path.join(self.tmp, 'missing')))
        out = self.run_task(self.task(brief='STUB:done a.txt hello', worktree=plain))
        self.assertEqual(out.worktree, os.path.join(self.repo, '.agenthub', 'worktrees', 'T1'))
        self.assertTrue(runner.is_worktree(out.worktree))
        self.assertFalse(os.path.exists(os.path.join(plain, 'a.txt')))
        self.assertEqual(sh(self.repo, 'rev-parse', '--abbrev-ref', 'HEAD'), 'main')

    def test_the_owners_checkout_and_other_worktrees_are_not_the_queues(self):
        other = os.path.join(self.tmp, 'mine')
        sh(self.repo, 'worktree', 'add', '-q', '-b', 'mine', other)
        for path in (self.repo, other):
            with self.subTest(path=path):
                self.assertTrue(runner.is_worktree(path))              # a worktree top, but not one the queue made
                self.assertFalse(runner.queue_worktree(path, self.project))
        with open(os.path.join(self.repo, 'README'), 'a') as f:
            f.write('owner edit\n')
        out = self.run_task(self.task(brief='STUB:done a.txt hello', worktree=self.repo))
        self.assertEqual(out.worktree, os.path.join(self.repo, '.agenthub', 'worktrees', 'T1'))
        self.assertEqual(sh(self.repo, 'status', '--porcelain'), 'M README')   # the owner's edit stays uncommitted
        self.assertEqual(sh(self.repo, 'log', '--oneline', '-1', '--format=%s'), 'init')

    def test_not_a_repo_fails_without_running(self):
        self.project.path = os.path.join(self.tmp, 'nowhere')
        os.makedirs(self.project.path)
        out = self.run_task(self.task(brief='STUB:done a.txt hello'))
        self.assertEqual(out.status, 'failed')
        self.assertIn('worktree', out.summary)
        self.assertFalse(os.path.exists(self.calls))


class ExecutorTest(RunnerCase):
    def test_hub_command_and_values_task_over_project(self):
        self.project.model, self.project.effort, self.project.agent = 'sonnet', 'high', None
        out = self.run_task(self.task(brief='STUB:done a.txt hi', model='opus', agent='coder'))
        self.assertEqual(out.status, 'done')
        call = self.hub_calls()[0]
        self.assertEqual(call[:8], ['run', '--session', 'task-1', '--kind', 'agent', '--wait', '30s', '--'])
        claude = call[8:]
        self.assertEqual(claude[:2], [CLAUDE, '-p'])
        for flag in (['--output-format', 'json'], ['--permission-mode', 'bypassPermissions'], ['--model', 'opus'],
                     ['--effort', 'high'], ['--agent', 'coder']):
            i = claude.index(flag[0])
            self.assertEqual(claude[i:i + 2], flag)
        schema = json.loads(claude[claude.index('--json-schema') + 1])
        self.assertEqual(schema['required'], ['status', 'summary'])
        prompt = claude[2]
        self.assertIn('Task T1: Add a file', prompt)
        self.assertIn('Stay on the current branch (agenthub/T1-add-a-file)', prompt)
        self.assertIn('status "question"', prompt)

    def test_check_named_in_the_prompt(self):
        self.project.check = 'make lint'
        out = self.run_task(self.task(brief='STUB:done a.txt hi', check_cmd='make test'))
        self.assertIn('run the check `make test`', self.log_text(out))

    def test_question(self):
        out = self.run_task(self.task(brief='STUB:question Which colour?'))
        self.assertEqual((out.status, out.question, out.files), ('question', 'Which colour?', []))

    def test_owner_answer_reaches_the_executor(self):
        brief = "STUB:question Which colour?\n\nOwner's answer: STUB:done colour.txt blue"
        out = self.run_task(self.task(brief=brief))
        self.assertEqual((out.status, out.files), ('done', ['colour.txt']))
        self.assertIn("Owner's answer: STUB:done colour.txt blue", self.log_text(out))

    def test_failed(self):
        out = self.run_task(self.task(brief='STUB:fail cannot find the module'))
        self.assertEqual((out.status, out.summary), ('failed', 'cannot find the module'))

    def test_limit_with_epoch(self):
        out = self.run_task(self.task(brief='STUB:limit 1900000000'))
        self.assertEqual((out.status, out.reset_at), ('limit', 1900000000.0))

    def test_timeout_stops_the_process_group(self):
        self.settings.task_timeout = 1
        started = time.monotonic()
        out = self.run_task(self.task(brief='STUB:sleep 20\nSTUB:done a.txt late'))
        self.assertEqual(out.status, 'timeout')
        self.assertLess(time.monotonic() - started, 10)
        self.assertFalse(os.path.exists(os.path.join(out.worktree, 'a.txt')))

    def test_shed_and_refused_by_the_hub(self):
        for code, status in ((75, 'shed'), (69, 'refused'), (2, 'refused')):
            with self.subTest(code=code), mock.patch.dict(os.environ, {'STUB_AGENTHUB_EXIT': str(code)}):
                out = self.run_task(self.task(brief='STUB:done a.txt hi'))
                self.assertEqual(out.status, status)
                self.assertIn(f'exit {code}', out.summary)
                self.assertIn('stub hub' if code != 2 else 'unknown kind', out.summary)

    def test_executor_exit_2_or_69_without_hub_words_is_a_failure(self):
        # Only the hub client's own line pauses the queue as a config problem; the executor's exit code does not.
        for code in (2, 69):
            with self.subTest(code=code):
                status = runner.read_result(code, '', 'error: bad option --foo\n')[0]
                self.assertEqual(status, 'failed')
        self.assertEqual(runner.read_result(2, '', "agenthub: unknown kind 'agent'\n")[0], 'refused')
        self.assertEqual(runner.read_result(2, '', "agenthub: unknown pool 'agents'\n")[0], 'refused')

    def test_uncommitted_work_is_committed(self):
        out = self.run_task(self.task(tid=5, title='Tidy up', brief='STUB:dirty b.txt left over'))
        self.assertEqual((out.status, out.files), ('done', ['b.txt']))
        self.assertEqual(sh(out.worktree, 'status', '--porcelain'), '')
        self.assertEqual(sh(out.worktree, 'log', '-1', '--format=%s'), 'T5: Tidy up')

    def test_answer_without_structured_output(self):
        out = self.run_task(self.task(brief='STUB:plain all good'))
        self.assertEqual((out.status, out.summary), ('done', 'all good'))

    def test_long_prompt_goes_through_stdin(self):
        brief = 'STUB:done a.txt long\n' + 'x' * (runner.ARGV_PROMPT_MAX + 10)
        out = self.run_task(self.task(brief=brief))
        self.assertEqual(out.status, 'done')
        self.assertEqual(self.hub_calls()[0][8:11], [CLAUDE, '-p', '--output-format'])


class ParseTest(unittest.TestCase):
    def test_last_json_object_on_stdout(self):
        out = 'noise\n{"a": 1}\nmore noise\n{"type": "result", "result": "x"}\n'
        self.assertEqual(runner.last_json(out), {'type': 'result', 'result': 'x'})
        self.assertIsNone(runner.last_json('no json here'))

    def test_limit_from_text_and_reset_times(self):
        now = time.time()
        status, _, _, _, reset = runner.read_result(1, json.dumps(
            {'is_error': True, 'subtype': 'success', 'result': "You've hit your usage limit · resets 3pm"}), '')
        self.assertEqual(status, 'limit')
        self.assertTrue(now < reset <= now + 86400)
        self.assertEqual(time.localtime(reset).tm_hour, 15)
        self.assertAlmostEqual(runner.reset_time('rate limit, try later', now), now + runner.LIMIT_WAIT)
        self.assertEqual(runner.reset_time('Claude AI usage limit reached|1900000000', now), 1900000000.0)

    def test_summary_mentioning_a_limit_is_not_a_limit(self):
        res = {'is_error': False, 'subtype': 'success', 'result': 'added a rate limit',
               'structured_output': {'status': 'done', 'summary': 'added a rate limit'}}
        self.assertEqual(runner.read_result(0, json.dumps(res), '')[0], 'done')

    def test_error_subtype_mentioning_a_rate_limit_is_a_failure(self):
        res = {'is_error': True, 'subtype': 'error_max_turns', 'result': 'stopped while adding a rate limit'}
        self.assertFalse(runner.is_limit(res))
        self.assertEqual(runner.read_result(1, json.dumps(res), '')[0], 'failed')
        self.assertTrue(runner.is_limit({'is_error': False, 'subtype': 'error_during_execution',
                                         'api_error_status': 429}))
        self.assertFalse(runner.is_limit({'is_error': False, 'subtype': 'success', 'result': 'usage limit reached'}))

    def test_error_without_structured_output_fails(self):
        res = {'is_error': True, 'subtype': 'error_max_turns', 'result': ''}
        status, summary, *_ = runner.read_result(1, json.dumps(res), '')
        self.assertEqual(status, 'failed')
        self.assertIn('error_max_turns', summary)


class CheckTest(RunnerCase):
    def setUp(self):
        super().setUp()
        self.wt = self.run_task(self.task(brief='STUB:done a.txt hi')).worktree

    def test_no_check(self):
        self.assertEqual(runner.run_check(self.task(), self.project, self.settings, self.wt), (True, ''))

    def test_task_check_wins_and_runs_in_the_worktree(self):
        self.project.check = 'exit 1'
        ok, tail = runner.run_check(self.task(check_cmd='cat a.txt'), self.project, self.settings, self.wt)
        self.assertEqual((ok, tail), (True, 'hi'))
        self.assertEqual(self.hub_calls()[-1], ['run', '--session', 'task-1', '--wait', '30s', '--shell', 'cat a.txt'])

    def test_given_command_beats_the_task_check(self):
        ok, tail = runner.run_check(self.task(check_cmd='exit 1'), self.project, self.settings, self.wt,
                                    cmd='cat a.txt')
        self.assertEqual((ok, tail), (True, 'hi'))

    def test_check_shed_by_the_hub_reads_as_shed(self):
        with mock.patch.dict(os.environ, {'STUB_AGENTHUB_EXIT': '75'}):
            ok, tail = runner.run_check(self.task(check_cmd='true'), self.project, self.settings, self.wt)
        self.assertFalse(ok)
        self.assertTrue(tail.startswith('check exited 75: true'))
        self.assertRegex(tail, SHED)

    def test_failing_check_returns_the_last_lines(self):
        self.project.check = 'seq 1 100; echo broken >&2; exit 3'
        ok, tail = runner.run_check(self.task(), self.project, self.settings, self.wt)
        self.assertFalse(ok)
        lines = tail.splitlines()
        self.assertEqual((len(lines), lines[0], lines[1], lines[-1]),
                         (41, 'check exited 3: seq 1 100; echo broken >&2; exit 3', '62', 'broken'))
        self.assertNotRegex(tail, SHED)

    def test_check_timeout(self):
        self.settings.task_timeout = 1
        ok, tail = runner.run_check(self.task(check_cmd='sleep 20'), self.project, self.settings, self.wt)
        self.assertFalse(ok)
        self.assertTrue(tail.startswith('check timed out after 2s'), tail)   # wait in the hub queue + run


class SessionTest(RunnerCase):
    def test_end_session(self):
        runner.end_session(self.task(tid=7), self.settings)
        self.assertEqual(self.hub_calls(), [['session', 'end', 'task-7']])

    def test_end_session_is_best_effort(self):
        self.settings.agenthub = os.path.join(self.tmp, 'missing')
        runner.end_session(self.task(), self.settings)


class CleanupAndStopTest(RunnerCase):
    def test_landed_worktree_and_branch_are_removed(self):
        out = self.run_task(self.task(brief='STUB:done a.txt hello'))
        task = self.task(worktree=out.worktree, branch=out.branch)
        self.assertTrue(runner.remove_worktree(task, self.project))
        self.assertFalse(os.path.exists(out.worktree))
        self.assertEqual(sh(self.repo, 'branch', '--list', out.branch), '')

    def test_a_worktree_the_queue_did_not_make_is_left_alone(self):
        other = os.path.join(self.tmp, 'elsewhere')
        sh(self.repo, 'worktree', 'add', '-q', '-b', 'mine', other)
        self.assertFalse(runner.remove_worktree(self.task(worktree=other, branch='mine'), self.project))
        self.assertTrue(os.path.isdir(other))
        self.assertEqual(sh(self.repo, 'branch', '--list', '--format=%(refname:short)', 'mine'), 'mine')

    def test_reused_worktree_tells_the_executor_to_continue(self):
        out = self.run_task(self.task(brief='STUB:dirty a.txt half'))
        again = self.run_task(self.task(brief='STUB:done a.txt rest', worktree=out.worktree))
        self.assertIn('An earlier attempt may have left work', self.log_text(again))

    def test_stop_all_ends_running_commands(self):
        result = []
        t = threading.Thread(target=lambda: result.append(runner.run_bounded(['sleep', '30'], self.tmp, 60)))
        started = time.monotonic()
        t.start()
        for _ in range(100):
            if runner.LIVE:
                break
            time.sleep(0.02)
        self.assertEqual(runner.stop_all(), 1)
        t.join(10)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(result[0][0], -15)   # SIGTERM
        self.assertEqual(runner.LIVE, {})

    def test_stop_task_ends_only_that_task(self):
        results = {}
        threads = [threading.Thread(target=lambda t=t: results.__setitem__(
            t, runner.run_bounded(['sleep', '30'], self.tmp, 60, tid=t))) for t in (1, 2)]
        for t in threads:
            t.start()
        for _ in range(200):
            if sorted(runner.LIVE.values()) == [1, 2]:
                break
            time.sleep(0.02)
        self.assertEqual(runner.stop_task(1), 1)
        threads[0].join(10)
        self.assertEqual(results[1][0], -15)
        self.assertEqual(list(runner.LIVE.values()), [2])
        self.assertEqual(runner.stop_task(3), 0)
        self.assertEqual(runner.stop_all(), 1)
        threads[1].join(10)
        self.assertEqual(results[2][0], -15)

    def test_keep_branch_removes_only_the_worktree(self):
        out = self.run_task(self.task(brief='STUB:done a.txt hello'))
        task = self.task(worktree=out.worktree, branch=out.branch)
        self.assertTrue(runner.remove_worktree(task, self.project, keep_branch=True))
        self.assertFalse(os.path.exists(out.worktree))
        self.assertEqual(sh(self.repo, 'branch', '--list', '--format=%(refname:short)', out.branch), out.branch)

    def test_stop_hub_runs_of_the_task_session(self):
        status = os.path.join(self.tmp, 'status.json')
        with open(status, 'w') as f:
            json.dump({'ok': True, 'runs': [{'id': 4, 'session': 'task-3'}, {'id': 5, 'session': 'task-30'},
                                            {'id': 6, 'session': 'live'}],
                       'queue': [{'id': 7, 'session': 'task-3', 'position': 1}]}, f)
        with mock.patch.dict(os.environ, {'STUB_AGENTHUB_STATUS': status}):
            self.assertEqual(runner.stop_hub_runs(self.task(tid=3), self.settings), 2)
        self.assertEqual(self.hub_calls(), [['status', '--json'],
                                            ['stop', '4', '--reason', 'task queue restarted'],
                                            ['stop', '7', '--reason', 'task queue restarted']])

    def test_stop_hub_runs_is_best_effort(self):
        self.assertEqual(runner.stop_hub_runs(self.task(), self.settings), 0)   # an empty status
        self.settings.agenthub = os.path.join(self.tmp, 'missing')
        self.assertEqual(runner.stop_hub_runs(self.task(), self.settings), 0)
        broken = os.path.join(self.tmp, 'broken.json')
        with open(broken, 'w') as f:
            f.write('not json')
        self.settings.agenthub = AGENTHUB
        with mock.patch.dict(os.environ, {'STUB_AGENTHUB_STATUS': broken}):
            self.assertEqual(runner.stop_hub_runs(self.task(), self.settings), 0)


class MergerTest(RunnerCase):
    """A merge task: the queue rebases; the stub merger only rewrites the conflicted files it is given."""

    def commit_on_main(self, name, text):
        with open(os.path.join(self.repo, name), 'w') as f:
            f.write(text)
        sh(self.repo, 'add', name)
        sh(self.repo, 'commit', '-q', '-m', f'main: {name}')

    def parent(self, *briefs):
        out = None
        for i, brief in enumerate(briefs):
            out = self.run_task(self.task(brief=brief, worktree=out and out.worktree, attempts=i))
        return out

    def merge(self, parent, brief='Keep both.', tid=2):
        return self.run_task(self.task(tid=tid, title='merge T1', kind='merge', brief=brief,
                                       worktree=parent.worktree, branch=parent.branch))

    def assert_clean(self, wt):
        self.assertEqual(sh(wt, 'status', '--porcelain'), '')
        self.assertFalse(runner.rebase_in_progress(wt))

    def claude_calls(self):
        return [c for c in self.hub_calls() if c[:1] == ['run'] and CLAUDE in c]

    def test_clean_rebase_does_not_ask_claude(self):
        parent = self.parent('STUB:done a.txt mine')
        self.commit_on_main('b.txt', 'base\n')
        before = len(self.claude_calls())
        out = self.merge(parent)
        self.assertEqual(out.status, 'done', out.summary)
        self.assertEqual(len(self.claude_calls()), before)
        self.assertEqual(out.files, ['a.txt'])
        self.assertEqual(sh(out.worktree, 'merge-base', 'HEAD', 'main'), sh(self.repo, 'rev-parse', 'main'))
        self.assert_clean(out.worktree)

    def test_conflict_resolved_by_the_merger_then_rebase_continues(self):
        parent = self.parent('STUB:conflict README mine')
        self.commit_on_main('README', 'theirs\nsecond\n')
        out = self.merge(parent)
        self.assertEqual(out.status, 'done', out.summary)
        self.assertEqual(out.files, ['README'])
        with open(os.path.join(out.worktree, 'README')) as f:
            self.assertEqual(sorted(f.read().splitlines()), ['mine', 'second', 'theirs'])
        self.assertEqual(sh(out.worktree, 'merge-base', 'HEAD', 'main'), sh(self.repo, 'rev-parse', 'main'))
        self.assertEqual(sh(out.worktree, 'rev-parse', '--abbrev-ref', 'HEAD'), parent.branch)
        self.assert_clean(out.worktree)
        log = self.log_text(out)
        self.assertIn('Conflicted files:\n  - README', log)
        self.assertIn('no commit, add, rebase', log)
        self.assertIn('T2 merger round 1', log)

    def test_new_conflicts_go_to_the_next_round(self):
        parent = self.parent('STUB:conflict README one', 'STUB:conflict README two')
        self.commit_on_main('README', 'theirs\nsecond\n')
        out = self.merge(parent)
        self.assertEqual(out.status, 'done', out.summary)
        self.assertIn('merger round 2', self.log_text(out))
        self.assert_clean(out.worktree)

    def test_rounds_are_capped(self):
        parent = self.parent('STUB:conflict README one', 'STUB:conflict README two')
        self.commit_on_main('README', 'theirs\nsecond\n')
        head = sh(parent.worktree, 'rev-parse', 'HEAD')
        with mock.patch.object(runner, 'MERGE_ROUNDS', 1):
            out = self.merge(parent)
        self.assertEqual(out.status, 'failed')
        self.assertIn('conflicts remain after 1 rounds: README', out.summary)
        self.assert_clean(out.worktree)
        self.assertEqual(sh(out.worktree, 'rev-parse', 'HEAD'), head)

    def test_any_answer_but_done_aborts_the_rebase(self):
        cases = (('MERGER:question Which side?', 'question', None), ('MERGER:fail too hard', 'failed', None),
                 ('MERGER:limit 1900000000', 'limit', None), ('MERGER:leave', 'failed', 'markers left in: README'),
                 ('Keep both.', 'shed', '75'))
        for i, (brief, status, words) in enumerate(cases):
            with self.subTest(brief=brief):
                self.setUp()
                parent = self.parent('STUB:conflict README mine')
                self.commit_on_main('README', 'theirs\nsecond\n')
                head = sh(parent.worktree, 'rev-parse', 'HEAD')
                env = {'STUB_AGENTHUB_EXIT': '75'} if status == 'shed' else {}
                with mock.patch.dict(os.environ, env):
                    out = self.merge(parent, brief=brief)
                self.assertEqual(out.status, status, out.summary)
                if words:
                    self.assertIn(words, out.summary)
                self.assert_clean(out.worktree)
                self.assertEqual(sh(out.worktree, 'rev-parse', 'HEAD'), head)

    def test_leftover_rebase_is_aborted_first(self):
        parent = self.parent('STUB:conflict README mine')
        self.commit_on_main('README', 'theirs\nsecond\n')
        crashed = subprocess.run(['git', '-C', parent.worktree, 'rebase', 'main'], capture_output=True)
        self.assertNotEqual(crashed.returncode, 0)
        self.assertTrue(runner.rebase_in_progress(parent.worktree))
        out = self.merge(parent)
        self.assertEqual(out.status, 'done', out.summary)
        self.assert_clean(out.worktree)

    def test_push_mode_rebases_onto_the_fetched_remote_base(self):
        remote = os.path.join(self.tmp, 'remote.git')
        sh(self.tmp, 'init', '-q', '--bare', '-b', 'main', remote)
        sh(self.repo, 'remote', 'add', 'origin', remote)
        sh(self.repo, 'push', '-q', 'origin', 'main')
        self.project.mode = 'push'
        parent = self.parent('STUB:conflict README mine')
        other = os.path.join(self.tmp, 'other')
        sh(self.tmp, 'clone', '-q', remote, other)
        with open(os.path.join(other, 'README'), 'w') as f:
            f.write('remote\nsecond\n')
        sh(other, '-c', 'user.name=o', '-c', 'user.email=o@example.invalid', 'commit', '-qam', 'remote work')
        sh(other, 'push', '-q', 'origin', 'main')
        out = self.merge(parent)
        self.assertEqual(out.status, 'done', out.summary)
        with open(os.path.join(out.worktree, 'README')) as f:
            self.assertEqual(sorted(f.read().splitlines()), ['mine', 'remote', 'second'])
        self.assertEqual(sh(out.worktree, 'merge-base', 'HEAD', 'origin/main'), sh(other, 'rev-parse', 'HEAD'))


class CommitTest(RunnerCase):
    def test_commit_takes_tracked_changes_and_listed_new_files_only(self):
        out = self.run_task(self.task(brief='STUB:plain nothing yet'))
        wt = out.worktree
        with open(os.path.join(wt, 'README'), 'a') as f:
            f.write('third\n')
        for name in ('new.txt', 'junk.pyc'):
            with open(os.path.join(wt, name), 'w') as f:
                f.write('x\n')
        left = runner.commit_leftovers(self.task(), wt, [os.path.join(wt, 'new.txt'), '../outside.txt', 'gone.txt'])
        self.assertEqual(left, ['junk.pyc'])
        self.assertEqual(sorted(sh(wt, 'show', '--name-only', '--format=', 'HEAD').split()), ['README', 'new.txt'])

    def test_nothing_to_commit_makes_no_commit(self):
        out = self.run_task(self.task(brief='STUB:plain nothing'))
        head = sh(out.worktree, 'rev-parse', 'HEAD')
        self.assertEqual(runner.commit_leftovers(self.task(), out.worktree), [])
        self.assertEqual(sh(out.worktree, 'rev-parse', 'HEAD'), head)

    def test_prompt_leaves_committing_to_the_queue(self):
        text = runner.prompt_for(self.task(), 'agenthub/T1-x', None)
        self.assertIn('Do not commit', text)
        self.assertIn('"files"', text)

    def test_executor_and_check_see_the_task_id(self):
        out = self.run_task(self.task(tid=5, brief='STUB:done a.txt hi'))
        ok, _ = runner.run_check(self.task(tid=5, check_cmd='test "$AGENTHUB_TASK" = 5'), self.project, self.settings,
                                 out.worktree)
        self.assertTrue(ok)


if __name__ == '__main__':
    unittest.main()
