"""merge_task on real git repositories in a temp dir: a bare remote, a clone and one worktree per task.
The hub is a stub script that runs `run --shell CMD` with bash in its cwd."""
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from agenthub.tasks import runner
from agenthub.tasks.merge import merge_task, repo_lock

STUB_HUB = """#!/bin/bash
if [ "$1" = run ]; then
  shift
  while [ $# -gt 0 ]; do
    case "$1" in --shell) cmd="$2"; shift 2 ;; *) shift ;; esac
  done
  exec bash -c "$cmd"
fi
exit 0
"""
GITCONFIG = """[user]
\tname = Test
\temail = test@example.invalid
[init]
\tdefaultBranch = main
"""


def sh(cwd, *args):
    return subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class MergeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='agenthub-merge-')
        self.addCleanup(shutil.rmtree, self.tmp, True)
        gitconfig = os.path.join(self.tmp, 'gitconfig')
        with open(gitconfig, 'w') as f:
            f.write(GITCONFIG)
        env = mock.patch.dict(os.environ, {'GIT_CONFIG_GLOBAL': gitconfig, 'GIT_CONFIG_NOSYSTEM': '1'})
        env.start()
        self.addCleanup(env.stop)
        hub = os.path.join(self.tmp, 'agenthub-stub')
        with open(hub, 'w') as f:
            f.write(STUB_HUB)
        os.chmod(hub, 0o755)
        self.settings = SimpleNamespace(agenthub=hub, task_timeout=30, state_dir=os.path.join(self.tmp, 'state'))
        self.remote = os.path.join(self.tmp, 'remote.git')
        self.repo = os.path.join(self.tmp, 'repo')
        sh(self.tmp, 'init', '--bare', '-b', 'main', self.remote)
        sh(self.tmp, 'clone', self.remote, self.repo)
        self.write(self.repo, 'a.txt', 'one\ntwo\nthree\n')
        sh(self.repo, 'add', '.')
        sh(self.repo, 'commit', '-m', 'start')
        sh(self.repo, 'push', 'origin', 'main')
        self.project = SimpleNamespace(path=self.repo, base='main', remote='origin', mode='push', check=None)

    def write(self, d, name, text):
        with open(os.path.join(d, name), 'w') as f:
            f.write(text)

    def task(self, tid, edits):
        branch = f'agenthub/T{tid}-x'
        wt = os.path.join(self.repo, '.agenthub', 'worktrees', f'T{tid}')
        sh(self.repo, 'worktree', 'add', '-b', branch, wt, 'origin/main')
        for name, text in edits.items():
            self.write(wt, name, text)
        sh(wt, 'add', '.')
        sh(wt, 'commit', '-m', f'task {tid}')
        return {'id': tid, 'title': f'task {tid}', 'branch': branch, 'worktree': wt, 'check_cmd': None}

    def remote_main(self):
        return sh(self.tmp, '--git-dir', self.remote, 'rev-parse', 'main')

    def remote_file(self, name):
        return sh(self.tmp, '--git-dir', self.remote, 'show', f'main:{name}')

    def assert_clean(self, wt):
        self.assertEqual(sh(wt, 'status', '--porcelain'), '')
        for name in ('rebase-merge', 'rebase-apply'):
            self.assertFalse(os.path.exists(os.path.join(wt, sh(wt, 'rev-parse', '--git-path', name))))

    def test_branch_mode_keeps_the_branch(self):
        self.project.mode = 'branch'
        before = self.remote_main()
        t = self.task(1, {'b.txt': 'b\n'})
        out = merge_task(t, self.project, self.settings)
        self.assertEqual(out.status, 'kept')
        self.assertIn(t['branch'], out.detail)
        self.assertIn('1 commit(s) ahead of origin/main', out.detail)
        self.assertIn('task 1', out.detail)
        self.assertEqual(self.remote_main(), before)

    def test_push_clean_merges_and_advances_remote(self):
        self.project.check = 'test -f b.txt'
        t = self.task(1, {'b.txt': 'b\n'})
        before = self.remote_main()
        out = merge_task(t, self.project, self.settings)
        self.assertEqual(out.status, 'merged', out.detail)
        head = self.remote_main()
        self.assertEqual(out.detail, f'origin/main {before}..{head}')
        self.assertEqual(self.remote_file('b.txt'), 'b')

    def test_same_line_second_task_conflicts_and_worktree_is_clean(self):
        t1 = self.task(1, {'a.txt': 'one\nTWO by 1\nthree\n'})
        t2 = self.task(2, {'a.txt': 'one\nTWO by 2\nthree\n'})
        self.assertEqual(merge_task(t1, self.project, self.settings).status, 'merged')
        head2 = sh(t2['worktree'], 'rev-parse', 'HEAD')
        out = merge_task(t2, self.project, self.settings)
        self.assertEqual(out.status, 'conflict', out.detail)
        self.assertEqual(out.files, ['a.txt'])
        self.assert_clean(t2['worktree'])
        self.assertEqual(sh(t2['worktree'], 'rev-parse', 'HEAD'), head2)
        self.assertEqual(sh(t2['worktree'], 'rev-parse', '--abbrev-ref', 'HEAD'), t2['branch'])
        self.assertIn('TWO by 1', self.remote_file('a.txt'))

    def test_check_failure_keeps_remote_and_returns_tail(self):
        before = self.remote_main()
        self.project.check = 'for i in $(seq 1 100); do echo line $i; done; exit 3'
        t = self.task(1, {'b.txt': 'b\n'})
        out = merge_task(t, self.project, self.settings)
        self.assertEqual(out.status, 'check_failed')
        self.assertIn('exited 3', out.detail)
        self.assertIn('line 100', out.detail)
        self.assertIn('line 61', out.detail)
        self.assertNotIn('line 60\n', out.detail)
        self.assertEqual(self.remote_main(), before)

    def test_landing_check_is_a_live_logged_task_step(self):
        self.project.check = 'test "$AGENTHUB_TASK" = 1 && sleep 1'
        t = self.task(1, {'b.txt': 'b\n'})
        result, seen = [], set()
        th = threading.Thread(target=lambda: result.append(merge_task(t, self.project, self.settings)))
        th.start()
        while th.is_alive():
            seen.update(runner.LIVE.values())
            time.sleep(0.02)
        th.join()
        self.assertEqual(result[0].status, 'merged', result[0].detail)
        self.assertIn(1, seen)
        with open(os.path.join(self.settings.state_dir, 'logs', 'T1.log')) as f:
            self.assertIn('T1 check', f.read())

    def test_a_folder_that_is_not_a_queue_worktree_is_refused(self):
        before = self.remote_main()
        plain = os.path.join(self.repo, 'sub')
        os.makedirs(plain)
        self.write(plain, 'x.txt', 'owner work\n')
        t = {'id': 1, 'title': 'task 1', 'branch': 'main', 'worktree': plain, 'check_cmd': None}
        root = dict(t, worktree=self.repo)   # the owner's checkout itself is a worktree top, still not the queue's
        self.assertEqual(merge_task(root, self.project, self.settings).status, 'check_failed')
        for mode in ('push', 'branch'):
            with self.subTest(mode=mode):
                self.project.mode = mode
                out = merge_task(t, self.project, self.settings)
                self.assertEqual(out.status, 'check_failed')
                self.assertIn('not a queue worktree', out.detail)
        self.assertEqual(sh(self.repo, 'status', '--porcelain'), '?? sub/')
        self.assertEqual(self.remote_main(), before)

    def test_check_timeout(self):
        self.settings.task_timeout = 1
        self.project.check = 'echo started; sleep 20'
        t = self.task(1, {'b.txt': 'b\n'})
        started = time.monotonic()
        out = merge_task(t, self.project, self.settings)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(out.status, 'check_failed')
        self.assertIn('timed out', out.detail)

    def test_remote_moves_between_fetch_and_push_retries_once(self):
        other = os.path.join(self.tmp, 'other')
        sh(self.tmp, 'clone', self.remote, other)
        self.write(other, 'c.txt', 'c\n')
        sh(other, 'add', '.')
        sh(other, 'commit', '-m', 'landed meanwhile')
        marker = os.path.join(self.tmp, 'raced')
        # the first check pushes another commit, so the first push is stale; the second round lands
        self.project.check = (f'echo check >> {self.tmp}/checks; if [ ! -e {marker} ]; then touch {marker}; '
                              f'git -C {other} push -q origin main; fi')
        t = self.task(1, {'b.txt': 'b\n'})
        out = merge_task(t, self.project, self.settings)
        self.assertEqual(out.status, 'merged', out.detail)
        with open(os.path.join(self.tmp, 'checks')) as f:
            self.assertEqual(f.read().split(), ['check', 'check'])
        self.assertEqual(self.remote_file('b.txt'), 'b')
        self.assertEqual(self.remote_file('c.txt'), 'c')
        self.assertEqual(sh(self.tmp, '--git-dir', self.remote, 'log', '--format=%s', '-1', 'main'), 'task 1')

    def test_remote_moves_with_conflicting_change_returns_conflict(self):
        other = os.path.join(self.tmp, 'other')
        sh(self.tmp, 'clone', self.remote, other)
        self.write(other, 'a.txt', 'one\nTWO other\nthree\n')
        sh(other, 'commit', '-am', 'landed meanwhile')
        marker = os.path.join(self.tmp, 'raced')
        self.project.check = f'if [ ! -e {marker} ]; then touch {marker}; git -C {other} push -q origin main; fi'
        t = self.task(1, {'a.txt': 'one\nTWO mine\nthree\n'})
        out = merge_task(t, self.project, self.settings)
        self.assertEqual(out.status, 'conflict', out.detail)
        self.assertEqual(out.files, ['a.txt'])
        self.assert_clean(t['worktree'])

    def test_leftover_rebase_is_aborted_first(self):
        t = self.task(1, {'a.txt': 'one\nTWO mine\nthree\n'})
        wt = t['worktree']
        sh(self.repo, 'branch', 'elsewhere', 'origin/main')
        side = os.path.join(self.tmp, 'side')
        sh(self.repo, 'worktree', 'add', side, 'elsewhere')
        self.write(side, 'a.txt', 'one\nTWO elsewhere\nthree\n')
        sh(side, 'commit', '-am', 'elsewhere')
        crashed = subprocess.run(['git', 'rebase', 'elsewhere'], cwd=wt, capture_output=True)
        self.assertNotEqual(crashed.returncode, 0)
        self.assertTrue(os.path.isdir(os.path.join(wt, sh(wt, 'rev-parse', '--git-path', 'rebase-merge'))))
        out = merge_task(t, self.project, self.settings)
        self.assertEqual(out.status, 'merged', out.detail)
        self.assertIn('TWO mine', self.remote_file('a.txt'))
        self.assert_clean(wt)

    def test_lock_serializes_two_threads_on_one_repo(self):
        log = os.path.join(self.tmp, 'spans')
        self.project.check = f'echo start $(date +%s.%N) >> {log}; sleep 0.5; echo end $(date +%s.%N) >> {log}'
        tasks = [self.task(1, {'b.txt': 'b\n'}), self.task(2, {'c.txt': 'c\n'})]
        results = {}

        def go(t):
            results[t['id']] = merge_task(t, self.project, self.settings)

        threads = [threading.Thread(target=go, args=(t,)) for t in tasks]
        for th in threads:
            th.start()
        for th in threads:
            th.join(30)
        self.assertEqual({k: v.status for k, v in results.items()}, {1: 'merged', 2: 'merged'})
        with open(log) as f:
            marks = [line.split()[0] for line in f]
        self.assertEqual(marks, ['start', 'end', 'start', 'end'])
        self.assertEqual(self.remote_file('b.txt'), 'b')
        self.assertEqual(self.remote_file('c.txt'), 'c')

    def test_lock_file_is_per_repo_in_state_dir(self):
        a, b = repo_lock(self.settings.state_dir, self.repo), repo_lock(self.settings.state_dir, self.remote)
        self.assertNotEqual(a.path, b.path)
        self.assertEqual(os.path.dirname(a.path), os.path.join(self.settings.state_dir, 'locks'))
        with a:
            pass
        self.assertTrue(os.path.exists(a.path))


if __name__ == '__main__':
    unittest.main()
