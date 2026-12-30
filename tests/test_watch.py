"""Priority over running work: the decisions with made-up runs, then real processes (AGENTHUB_IT=1; this test's own children only)."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from agenthub import config as c, system, watch
from agenthub.scheduler import Session

M = 1 << 20


def tree(n, cls, cores, protected=False):
    return watch.Tree((n, n), 's', cls=cls, started=n, cores=cores, protected=protected)


class ArbiterTest(unittest.TestCase):
    def setUp(self):
        self.a = watch.Arbiter(10)

    def step(self, now, *runs):
        """Frozen runs take no CPU, like the real ones."""
        for r in runs:
            if self.a.frozen(r.key):
                r.cores = 0.0
        freeze, thaw = self.a.step(now, list(runs), sum(r.cores for r in runs))
        return [k[0] for k in freeze], [k[0] for k in thaw]

    def test_higher_work_freezes_all_lower_at_once_and_its_end_continues_them_at_once(self):
        self.assertEqual(self.step(0, tree(1, 'p2', 4), tree(2, 'p3', 4)), ([2], []))   # p3 yields to p2 as well
        self.assertEqual(self.step(1, tree(1, 'p2', 4), tree(2, 'p3', 0), tree(3, 'p1', 8)), ([1], []))
        self.assertEqual(self.step(1.5, tree(1, 'p2', 0), tree(2, 'p3', 0), tree(3, 'p1', 8)), ([], []))
        self.assertEqual(self.step(2, tree(1, 'p2', 0), tree(2, 'p3', 0)), ([], [1]))
        self.assertEqual(self.step(3.5, tree(1, 'p2', 4), tree(2, 'p3', 0)), ([], [2]))

    def test_the_rest_goes_to_the_next_class_first_and_only_what_fits(self):
        self.step(0, tree(1, 'p3', 2), tree(2, 'p2', 3), tree(3, 'p2', 6))
        self.step(1, tree(1, 'p3', 2), tree(2, 'p2', 3), tree(3, 'p2', 6), tree(4, 'p1', 4))
        again = [tree(1, 'p3', 0), tree(2, 'p2', 0), tree(3, 'p2', 0), tree(4, 'p1', 4)]
        self.assertEqual(self.step(2, *again), ([], []))          # still measuring the higher one
        self.assertEqual(self.step(3.1, *again), ([], [2, 1]))    # 9 - 4 = 5 cores: 3 + 2 fit, 6 does not

    def test_a_higher_run_that_grows_takes_the_cpu_back(self):
        self.step(0, tree(1, 'p2', 3), tree(2, 'p2', 3))
        self.step(1, tree(1, 'p2', 3), tree(2, 'p2', 3), tree(3, 'p1', 2))
        self.assertEqual(self.step(4, tree(1, 'p2', 0), tree(2, 'p2', 0), tree(3, 'p1', 2)), ([], [1, 2]))
        self.assertEqual(self.step(6, tree(1, 'p2', 2), tree(2, 'p2', 2), tree(3, 'p1', 6)), ([2], []))
        self.assertEqual(self.step(9, tree(1, 'p2', 2), tree(2, 'p2', 0), tree(3, 'p1', 2)), ([], []))   # backoff
        self.assertEqual(self.step(17, tree(1, 'p2', 2), tree(2, 'p2', 0), tree(3, 'p1', 2)), ([], [2]))

    def test_an_idle_higher_run_holds_nobody(self):
        self.step(0, tree(1, 'p2', 9))
        self.step(1, tree(1, 'p2', 9), tree(2, 'p1', 1))
        self.assertEqual(self.step(4.5, tree(1, 'p2', 0), tree(2, 'p1', 0)), ([], [1]))

    def test_same_class_protected_and_idle_runs_are_left_alone(self):
        runs = (tree(1, 'p1', 4), tree(2, 'p2', 4, protected=True), tree(3, 'p2', 0.01))
        self.step(0, *runs)
        self.assertEqual(self.step(1, *runs, tree(4, 'p1', 8)), ([], []))

    def test_under_a_cap_work_is_handed_out_below_it(self):
        self.a = watch.Arbiter(10, 0.8)   # room up to 7.2 cores
        self.step(0, tree(1, 'p2', 3))
        self.step(1, tree(1, 'p2', 3), tree(2, 'p1', 5))
        self.assertEqual(self.step(4, tree(1, 'p2', 0), tree(2, 'p1', 5)), ([], []))
        self.assertEqual(self.step(5, tree(1, 'p2', 0), tree(2, 'p1', 4)), ([], [1]))
        self.assertEqual(self.step(7, tree(1, 'p2', 2), tree(2, 'p1', 6)), ([1], []))

    def test_a_small_command_of_a_higher_class_freezes_nobody(self):
        self.assertEqual(self.step(0, tree(1, 'p2', 9), tree(2, 'p1', 0.2)), ([], []))


class CapTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix='agenthub-cap-')
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.now = 0.0
        self.cap = watch.Cap(0.8, self.dir, cpus=10, clock=lambda: self.now, stat=os.path.join(self.dir, 'stat'))
        self.all = self.idle = self.usec = 0

    def after(self, busy, agents, seconds=1):
        """One look after `seconds` in which the machine and the agent slice used so many cores."""
        self.now += seconds
        self.all += 1000 * seconds
        self.idle += int((10 - busy) * 100 * seconds)
        self.usec += int(agents * 1e6 * seconds)
        with open(os.path.join(self.dir, 'stat'), 'w') as f:
            f.write(f'cpu  {self.all - self.idle} 0 0 {self.idle} 0 0 0 0 0 0\n')
        with open(os.path.join(self.dir, 'cpu.stat'), 'w') as f:
            f.write(f'usage_usec {self.usec}\n')
        self.cap.tick()

    def quota(self):
        with open(os.path.join(self.dir, 'cpu.max')) as f:
            return round(int(f.read().split()[0]) / watch.PERIOD, 1)

    def test_agents_get_the_limit_minus_the_desktop(self):
        with open(os.path.join(self.dir, 'cpu.max'), 'w') as f:
            f.write('max 100000\n')
        self.after(9, 8)
        self.assertIsNone(self.cap.wrote)   # one look measures nothing
        self.after(9, 8)
        self.assertEqual(self.quota(), 6.7)
        self.after(10, 7)
        self.assertEqual(self.quota(), 4.7)   # the desktop grew: at once
        self.after(5, 5)
        self.assertEqual(self.quota(), 5.3)   # it went quiet: step by step
        self.after(10, 0)
        self.assertEqual(self.quota(), 2.0)   # never under the floor
        self.cap.close()
        self.assertEqual(self.quota(), 8.0)   # without a hub: the plain share

    def test_no_slice_no_cap(self):
        with open(os.path.join(self.dir, 'stat'), 'w') as f:
            f.write('cpu  1 0 0 1 0 0 0 0 0 0\n')
        self.cap.tick()
        self.cap.close()
        self.assertFalse(os.path.exists(os.path.join(self.dir, 'cpu.max')))


class Own(watch.Watcher):
    """Sees only the children of this test: the machine's real agents must not be touched."""

    def table(self):
        full, mine = super().table(), {os.getpid()}
        grew = True
        while grew:
            grew = {p for p, v in full.items() if v[0] in mine and p not in mine}
            mine |= grew
        return {p: v for p, v in full.items() if p in mine and p != os.getpid()}


BURN = 'import time\nend = time.time() + 20\nwhile time.time() < end: pass'


@unittest.skipUnless(os.environ.get('AGENTHUB_IT') == '1', 'needs the real user manager: AGENTHUB_IT=1')
class WatcherTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix='agenthub-watch-')
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.cfg = c.build({'priority': {'never': ['KEEP-ME']}}, 8000 * M)
        sessions = {s: Session(s, 'test', None, '/tmp', '', cls, 'test', override=cls)
                    for s, cls in (('hi', 'p1'), ('lo', 'p2'))}
        self.told = []
        self.w = Own(self.cfg, self.dir, sessions, pfx='agenthubtest', tell=lambda sid, line: self.told.append(sid), cpus=1000)
        self.addCleanup(self.w.close)

    def burn(self, session, *extra):
        """A shell with a child, pinned to one core with the others."""
        p = subprocess.Popen(['taskset', '-c', '0', 'sh', '-c', '"$0" -c "$1"; true', sys.executable, BURN, *extra],
                             env=dict(os.environ, AGENTHUB_SESSION=session), start_new_session=True)

        def end():
            try:
                os.killpg(p.pid, 9)
            except OSError:
                pass
            p.wait()
        self.addCleanup(end)
        return p, end

    def frozen(self, p):
        """Is every process of the run in a frozen cgroup?"""
        pids = [pid for pid, v in self.w.table().items() if pid == p.pid or v[0] == p.pid]
        return bool(pids) and all(system.read_keyed(os.path.join(watch.cgroup_of(pid), 'cgroup.events')).get('frozen')
                                  for pid in pids)

    def ticks(self, until, limit=8):
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            self.w.tick()
            if until():
                return True
            time.sleep(0.3)
        return False

    def test_freeze_continue_and_a_killed_hub(self):
        watch_working, watch.WORKING = watch.WORKING, 0.15   # the burners share one core
        self.addCleanup(setattr, watch, 'WORKING', watch_working)
        lo, _ = self.burn('lo')
        kept, _ = self.burn('lo', 'KEEP-ME')
        self.assertTrue(self.ticks(lambda: len([r for r in self.w.runs.values() if r.cores > 0.15]) == 2))
        self.w.arbiter.settled = float('inf')                 # no hand-out of the rest in this test
        hi, end_hi = self.burn('hi')
        self.assertTrue(self.ticks(lambda: self.frozen(lo)))
        self.assertFalse(self.frozen(kept))
        self.assertFalse(self.frozen(hi))
        self.assertEqual([p['state'] for p in self.w.status() if p['pid'] == lo.pid], ['frozen'])
        with open(watch.frozen_path(self.dir)) as f:
            self.assertEqual(json.load(f), [watch.cgroup_of(lo.pid)])
        end_hi()
        self.assertTrue(self.ticks(lambda: not self.frozen(lo), limit=2))
        self.assertIsNone(lo.poll())


class ConfigTest(unittest.TestCase):
    def test_priority_table(self):
        cfg = c.build({'priority': {'default_class': 'p3', 'freeze': False}}, 8000 * M)
        self.assertEqual((cfg.class_for_path('/nowhere')[0], cfg.freeze), ('p3', False))
        for bad in ({'default_class': 'p9'}, {'freeze': 'no'}, {'never': ['(']}, {'never': 'x'}):
            with self.assertRaises(c.ConfigError):
                c.build({'priority': bad}, 8000 * M)


if __name__ == '__main__':
    unittest.main()
