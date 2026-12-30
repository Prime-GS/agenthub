import os
import tempfile
import unittest
from unittest import mock

from agenthub import config as c
from agenthub import install
from agenthub.install import unit_quote, units

GIB = 1 << 30


class UnitsTest(unittest.TestCase):
    def test_slices_carry_class_weights_and_budget(self):
        cfg = c.build({'machine': {'desktop_reserve': '2G'}}, 8 * GIB)
        out = units('agenthubtest', cfg, python='/usr/bin/python3', root='/src/agenthub')
        self.assertEqual(sorted(out), ['agenthubtest-p0.slice', 'agenthubtest-p1.slice', 'agenthubtest-p2.slice',
                                       'agenthubtest-p3.slice', 'agenthubtest-tasks.service', 'agenthubtest.service',
                                       'agenthubtest.slice', 'agenthubtest.socket'])
        self.assertIn(f'MemoryHigh={6 * GIB}\nMemoryMax={int(6 * GIB * 1.1)}\nIOWeight=80\n', out['agenthubtest.slice'])
        # budget × 1.1 would pass the RAM: capped 512 MiB under it
        capped = units('agenthubtest', c.build({'machine': {'desktop_reserve': '600M'}}, 8 * GIB))
        self.assertIn(f'MemoryMax={8 * GIB - (512 << 20)}\n', capped['agenthubtest.slice'])
        # a reserve under 512 MiB: the cap would fall below the budget, so the budget wins
        tiny = units('agenthubtest', c.build({'machine': {'desktop_reserve': '256M'}}, 8 * GIB))
        budget = 8 * GIB - (256 << 20)
        self.assertIn(f'MemoryHigh={budget}\nMemoryMax={budget}\n', tiny['agenthubtest.slice'])
        self.assertIn('CPUWeight=1000\nMemoryLow=2147483648\nIOWeight=1000\n', out['agenthubtest-p0.slice'])
        self.assertIn('CPUWeight=25\nIOWeight=25\n', out['agenthubtest-p3.slice'])   # disk weights follow CPU ones
        self.assertIn('ListenStream=%t/agenthubtest.sock\nSocketMode=0600', out['agenthubtest.socket'])
        self.assertIn('RestartPreventExitStatus=78', out['agenthubtest.service'])

    def test_cpu_limit_becomes_a_quota_of_the_agent_slice(self):
        self.assertNotIn('CPUQuota', units('agenthubtest', c.build({}, 8 * GIB))['agenthubtest.slice'])
        with mock.patch('os.cpu_count', return_value=18):
            out = units('agenthubtest', c.build({'machine': {'cpu_limit': '80%'}}, 8 * GIB))
        self.assertIn('CPUQuota=1440%\n', out['agenthubtest.slice'])
        self.assertNotIn('CPUQuota', out['agenthubtest-p1.slice'])

    def test_paths_are_quoted_for_systemd(self):
        self.assertEqual(unit_quote('/a b/%h "q"'), '"/a b/%%h \\"q\\""')
        out = units('agenthubtest', c.build({}, 8 * GIB), python='/opt/py 3/python3', root='/src/my repo')
        self.assertIn('ExecStart="/opt/py 3/python3" -P -m agenthub hub', out['agenthubtest.service'])
        self.assertIn('ExecStopPost="/opt/py 3/python3" -P -m agenthub thaw', out['agenthubtest.service'])
        self.assertIn('Environment="PYTHONPATH=/src/my repo" AGENTHUB_PREFIX=agenthubtest', out['agenthubtest.service'])


    def test_tasks_service_runs_the_dispatcher(self):
        out = units('agenthubtest', c.build({}, 8 * GIB), python='/opt/py 3/python3', root='/src/my repo',
                    tasks_toml='/cfg/100%/tasks.toml')
        unit = out['agenthubtest-tasks.service']
        self.assertIn('Type=simple\nExecStart="/opt/py 3/python3" -P -m agenthub tasks serve\n', unit)
        self.assertIn('Environment="PYTHONPATH=/src/my repo" AGENTHUB_PREFIX=agenthubtest\n', unit)
        self.assertIn('Environment="AGENTHUB_TASKS_CONFIG=/cfg/100%%/tasks.toml"\n', unit)
        self.assertIn('ConditionPathExists=/cfg/100%%/tasks.toml\n', unit)   # boots without a queue skip it
        self.assertIn('KillMode=mixed\nTimeoutStopSec=120\n', unit)   # the dispatcher stops its executors itself
        with_path = units('agenthubtest', c.build({}, 8 * GIB), path='/home/u/.local/bin:/usr/bin')
        self.assertIn('Environment="PATH=/home/u/.local/bin:/usr/bin"\n', with_path['agenthubtest-tasks.service'])
        self.assertNotIn('"PATH=', with_path['agenthubtest.service'])   # the hub itself keeps the manager's PATH
        self.assertIn('Restart=on-failure\n', unit)
        self.assertIn('RestartPreventExitStatus=78\n', unit)                 # a second dispatcher: no restart loop
        self.assertIn('After=agenthubtest.socket\n', unit)
        self.assertIn('[Install]\nWantedBy=default.target\n', unit)


class InstallTest(unittest.TestCase):
    """install/uninstall with systemctl recorded: the tasks service is enabled, and started only with its config."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.calls = []
        env = {'XDG_CONFIG_HOME': os.path.join(self.dir, 'config'), 'XDG_RUNTIME_DIR': os.path.join(self.dir, 'run'),
               'AGENTHUB_PREFIX': 'agenthubtest', 'AGENTHUB_CONFIG': os.path.join(self.dir, 'none.toml'),
               'AGENTHUB_TASKS_CONFIG': os.path.join(self.dir, 'tasks.toml'), 'HOME': self.dir}
        for p in (mock.patch.dict(os.environ, env),
                  mock.patch.object(install.system, 'systemctl', side_effect=lambda *a, **k: self.calls.append(a)),
                  mock.patch.object(install.extras, 'report', return_value=[]),
                  mock.patch.object(install.extras, 'installed', return_value=False),
                  mock.patch.object(install.system, 'Cgroups',
                                    return_value=mock.Mock(base=os.path.join(self.dir, 'cg'))),
                  mock.patch('builtins.print')):
            p.start()
            self.addCleanup(p.stop)

    def unit(self):
        return os.path.join(self.dir, 'config', 'systemd', 'user', 'agenthubtest-tasks.service')

    def test_enabled_but_not_started_without_config(self):
        install.install()
        self.assertTrue(os.path.exists(self.unit()))
        self.assertIn(('enable', 'agenthubtest-tasks.service'), self.calls)
        self.assertNotIn(('enable', '--now', 'agenthubtest-tasks.service'), self.calls)

    def test_started_when_config_exists(self):
        open(os.environ['AGENTHUB_TASKS_CONFIG'], 'w').close()
        install.install()
        self.assertIn(('enable', '--now', 'agenthubtest-tasks.service'), self.calls)

    def test_runtime_install_never_starts_the_queue(self):
        open(os.environ['AGENTHUB_TASKS_CONFIG'], 'w').close()
        install.install(runtime=True)
        self.assertFalse([a for a in self.calls if 'agenthubtest-tasks.service' in a])

    def test_uninstall_removes_it(self):
        install.install()
        self.calls.clear()
        install.uninstall()
        self.assertFalse(os.path.exists(self.unit()))
        self.assertIn(('stop', 'agenthubtest-tasks.service'), self.calls)
        self.assertIn(('disable', 'agenthubtest-tasks.service'), self.calls)


if __name__ == '__main__':
    unittest.main()
