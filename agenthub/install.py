"""Installs the systemd user units (slices, socket, services) and the `agenthub` command, and removes them."""
import glob
import os
import shlex
import shutil
import sys

from . import config as configmod
from . import extras
from . import history
from . import system
from .config import CLASSES


def unit_dir(runtime):
    if runtime:
        return os.path.join(system.runtime_dir(), 'systemd', 'user')
    base = os.environ.get('XDG_CONFIG_HOME') or os.path.expanduser('~/.config')
    return os.path.join(base, 'systemd', 'user')


def unit_quote(text):
    """One word for a unit file: quoted, and `%` kept literal instead of a systemd specifier."""
    return '"' + text.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%') + '"'


def memory_max(cfg):
    """Hard limit of the agent slice: budget + 10 %, kept 512 MiB under the RAM, never below the budget."""
    return max(cfg.agent_budget, min(int(cfg.agent_budget * 1.1), cfg.total_ram - (512 << 20)))


def tasks_config():
    """The task queue's config file; the queue's service starts only when it exists."""
    from .tasks.settings import default_path
    return os.path.abspath(default_path())


def tasks_unit(pfx):
    return f'{pfx}-tasks.service'


def units(pfx, cfg, python=sys.executable, root=system.ROOT, tasks_toml=None, path=None):
    """{file name: content} for every unit agenthub needs; numbers come from the config at install time."""
    tasks_toml = tasks_toml or tasks_config()
    path = os.environ.get('PATH', '') if path is None else path
    # the hub moves the quota with the desktop's load; this one holds while the hub is not there
    quota = f'CPUQuota={cfg.cpu_limit * (os.cpu_count() or 1) * 100:.0f}%\n' if cfg.cpu_limit < 1 else ''
    out = {
        system.root_slice(pfx): (
            '[Unit]\nDescription=agenthub: agent work\n\n'
            f'[Slice]\nCPUWeight={cfg.cpu_weight}\n{quota}MemoryHigh={cfg.agent_budget}\n'
            f'MemoryMax={memory_max(cfg)}\nIOWeight={cfg.cpu_weight}\n'),
    }
    for cls in CLASSES:
        spec = cfg.classes[cls]
        low = f'MemoryLow={spec.memory_low}\n' if spec.memory_low else ''
        out[system.class_slice(pfx, cls)] = (
            f'[Unit]\nDescription=agenthub: class {cls}\n\n[Slice]\nCPUWeight={spec.cpu_weight}\n{low}'
            f'IOWeight={spec.cpu_weight}\n')
    env = f'Environment={unit_quote("PYTHONPATH=" + root)} AGENTHUB_PREFIX={pfx}\n'
    if os.environ.get('AGENTHUB_CONFIG'):
        env += f'Environment={unit_quote("AGENTHUB_CONFIG=" + os.environ["AGENTHUB_CONFIG"])}\n'
    out[f'{pfx}.socket'] = (
        '[Unit]\nDescription=agenthub socket\n\n'
        f'[Socket]\nListenStream=%t/{pfx}.sock\nSocketMode=0600\nRemoveOnStop=yes\n\n[Install]\nWantedBy=sockets.target\n')
    out[f'{pfx}.service'] = (
        f'[Unit]\nDescription=agenthub: load hub for agent sessions\nRequires={pfx}.socket\nAfter={pfx}.socket\n\n'
        f'[Service]\nType=notify\nNotifyAccess=main\nExecStart={unit_quote(python)} -P -m agenthub hub\n'
        f'ExecStopPost={unit_quote(python)} -P -m agenthub thaw\n{env}'
        'WatchdogSec=30\nRestart=on-failure\nRestartSec=1\nRestartPreventExitStatus=78\n'
        'MemoryMax=256M\nCPUWeight=200\n\n[Install]\nWantedBy=default.target\n')
    # the dispatcher of the task queue: lives long, starts executors through the hub; exit 78 = another one serves
    tasks_env = env + f'Environment={unit_quote("AGENTHUB_TASKS_CONFIG=" + tasks_toml)}\n'
    if path:   # the user manager's PATH rarely has ~/.local/bin; executors need the PATH their owner uses
        tasks_env += f'Environment={unit_quote("PATH=" + path)}\n'
    out[tasks_unit(pfx)] = (
        f'[Unit]\nDescription=agenthub: task queue dispatcher\nWants={pfx}.socket\nAfter={pfx}.socket\n'
        f'ConditionPathExists={tasks_toml.replace("%", "%%")}\n\n'
        f'[Service]\nType=simple\nExecStart={unit_quote(python)} -P -m agenthub tasks serve\n{tasks_env}'
        'Restart=on-failure\nRestartSec=10\nRestartPreventExitStatus=78\n'
        # SIGTERM to the dispatcher only: it stops its executors itself (60 s grace + 20 s) and queues their tasks
        'KillMode=mixed\nTimeoutStopSec=120\n\n'
        '[Install]\nWantedBy=default.target\n')
    return out


def desktop_dropins(pfx, cfg):
    """{path under the unit directory: content}: memory protection for the desktop slices, the desktop reserve
    each (they share what their parents protect). It counts only once root gave the parents protection too
    (`agenthub root-extras`); until then it changes nothing."""
    if not cfg.desktop_reserve:
        return {}
    return {os.path.join(f'{s}.d', f'50-{pfx}.conf'): f'[Slice]\nMemoryLow={cfg.desktop_reserve}\n'
            for s in extras.DESKTOP}


def remove_dropins(directory, pfx):
    for s in extras.DESKTOP:
        try:
            os.unlink(os.path.join(directory, f'{s}.d', f'50-{pfx}.conf'))
            os.rmdir(os.path.join(directory, f'{s}.d'))
        except OSError:   # not there, or the directory holds other drop-ins
            pass


def wrapper_path():
    return os.path.expanduser('~/.local/bin/agenthub')


def install(runtime=False):
    pfx = system.prefix()
    cfg = configmod.load()
    directory = unit_dir(runtime)
    os.makedirs(directory, exist_ok=True)
    for name, text in units(pfx, cfg).items():
        with open(os.path.join(directory, name), 'w') as f:
            f.write(text)
    remove_dropins(directory, pfx)   # a reserve of 0 now: nothing stays from an earlier install
    for name, text in desktop_dropins(pfx, cfg).items():
        os.makedirs(os.path.dirname(os.path.join(directory, name)), exist_ok=True)
        with open(os.path.join(directory, name), 'w') as f:
            f.write(text)
    if not runtime:
        path = wrapper_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as f:
            f.write(f'#!/bin/sh\nexec {shlex.join(system.self_command())} "$@"\n')
        os.chmod(path, 0o755)
    system.systemctl('daemon-reload', check=True)
    system.systemctl('enable' if not runtime else 'start', *(['--now'] if not runtime else []), f'{pfx}.socket',
                     check=True)
    if not runtime and not cfg.idle_exit:   # never idle: the hub is there from login on, before any session
        system.systemctl('enable', '--now', f'{pfx}.service')
    # a runtime install (the integration tests) never starts the queue: it would take the owner's real tasks
    queue = not runtime and os.path.exists(tasks_config())
    if not runtime:
        system.systemctl('enable', *(['--now'] if queue else []), tasks_unit(pfx))
    print(f'installed {len(units(pfx, cfg))} units in {directory}; socket {system.socket_path(pfx)}')
    print(f'agent budget {configmod.format_size(cfg.agent_budget)}, desktop reserve '
          f'{configmod.format_size(cfg.desktop_reserve)} (config: {cfg.source})')
    for line in extras.report(cfg):
        print(line)
    if not runtime:
        print(f'task queue: {tasks_unit(pfx)} ' + ('started' if queue else f'starts once {tasks_config()} exists '
                                                    f'(then `systemctl --user start {tasks_unit(pfx)}`)'))
    return 0


def uninstall(runtime=False):
    pfx = system.prefix()
    directory = unit_dir(runtime)
    system.systemctl('stop', tasks_unit(pfx))   # apart: a unit an older install never wrote fails only its own call
    system.systemctl('stop', f'{pfx}.socket', f'{pfx}.service')
    if not runtime:
        system.systemctl('disable', f'{pfx}.socket', f'{pfx}.service')
        system.systemctl('disable', tasks_unit(pfx))
    removed = 0
    for name in [system.root_slice(pfx), *(system.class_slice(pfx, c) for c in CLASSES), f'{pfx}.socket',
                 f'{pfx}.service', tasks_unit(pfx)]:
        try:
            os.unlink(os.path.join(directory, name))
            removed += 1
        except FileNotFoundError:
            pass
    remove_dropins(directory, pfx)
    if not runtime and os.path.exists(wrapper_path()):
        os.unlink(wrapper_path())
    shutil.rmtree(system.state_dir(pfx), ignore_errors=True)
    try:
        os.unlink(system.socket_path(pfx) + '.pid')   # a stopped hub leaves it; nothing reads a stale one
    except FileNotFoundError:
        pass
    system.systemctl('daemon-reload')
    system.systemctl('reset-failed', f'{pfx}.socket', f'{pfx}.service', tasks_unit(pfx))
    base = system.Cgroups(pfx).base
    # run scopes and fail-open `-direct-` scopes alike: stopping a slice would kill them
    running = sorted(os.path.basename(d) for d in glob.glob(os.path.join(base, '*.slice', '*.scope'))
                     if system.populated(d))
    if running:
        print(f'removed {removed} units from {directory}; {", ".join(running)} keep going, '
              'their slices go when they end')
    else:
        # stopping a slice stops everything in it, so only once nothing runs there
        system.systemctl('stop', *(system.class_slice(pfx, c) for c in CLASSES), system.root_slice(pfx))
        print(f'removed {removed} units from {directory}')
    if os.path.exists(history.default_path(pfx)):
        print(f'kept the learned estimates in {history.default_path(pfx)}; delete the file to forget them')
    if not runtime and extras.installed():
        print('the root extras stay in /etc; `agenthub root-extras --undo` prints the script that removes them')
    return 0
