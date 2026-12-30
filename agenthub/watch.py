"""Priority over running work: every process an agent started is watched, whoever launched it and however it is named.

When work of a higher class starts, running work of lower classes is frozen in place (cgroup freezer). The higher class gets
the CPU it takes; what it leaves goes to frozen runs that fit in it, the highest class first. When it ends, the next
class goes on at once from the point where it stopped. Memory of a frozen run stays taken.

Not SIGSTOP: an agent's shell notices a stopped child, reports the command as failed (exit 147) and moves on. A
frozen cgroup looks to the parent like a slow command. So a working run is first given a scope of its own in the
slice of its class, which also gives it the CPU weight of that class.

A run is found by the session marker the integrations export (`AGENTHUB_SESSION`): it is inherited, so background jobs
and wrappers are seen too, while the agents themselves, their hooks and MCP servers do not carry it. A session without
the integration is found as well: everything under the shell its agent process starts for a tool call."""
import json
import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass, field

from . import system
from .config import CLASSES

log = logging.getLogger('agenthub')
EVERY = 0.5            # seconds between two looks
WORKING = 0.5          # cores: a run that takes this much is at work
TOUCH = 0.05           # cores: below this a run costs nothing and is left alone (idle servers, waiting shells)
IDLE_AFTER = 3.0       # a run without work for this long no longer holds others back
SETTLE = 2.0           # after a freeze: measure what the higher class really takes before handing out the rest
BACKOFF = 10.0         # a run frozen because the CPU was full is not tried again before this
FULL = 0.9             # share of the CPU handed out; above it the lowest runs are frozen
FLOOR = 0.2            # share of the cores agent work keeps however busy the desktop is
SPARE = 0.03           # share of the cores kept free under the cap: the desktop's bursts between two looks go there
EASE = 0.2             # how much of a fall in the desktop's load is handed to agents per look
PERIOD = 100_000       # microseconds: the period of the CPU quota
TELL_AFTER = 30.0      # a run frozen this long in all is mentioned to its session when it ends
MARKER = b'AGENTHUB_SESSION='
AGENTS = {'claude', 'codex'}
TOOL_SHELL = b'/shell-snapshots/'   # in the command line of the shell Claude Code starts for a Bash call
TICKS = os.sysconf('SC_CLK_TCK')
PAGE = os.sysconf('SC_PAGE_SIZE')


@dataclass
class Tree:
    """One command of an agent with everything under it."""
    key: tuple                    # (pid, start time) of its top process
    session: str
    cls: str = 'p2'
    cwd: str = ''
    started: int = 0
    members: dict = field(default_factory=dict)   # pid → start time
    cores: float = 0.0
    rss: int = 0
    protected: bool = False


@dataclass
class Memory:
    """What the arbiter remembers about a run between looks."""
    need: float = 0.0
    worked: float | None = None   # when it last took WORKING cores
    frozen_at: float | None = None
    frozen_for: float = 0.0
    not_before: float = 0.0


class Arbiter:
    """Who runs and who is frozen. Pure: gets measured runs, returns the keys to freeze and to thaw."""

    def __init__(self, cpus, share=1.0):
        self.cpus = cpus
        self.share = share            # the machine's cap: work is handed out below it
        self.known = {}
        self.settled = 0.0

    def frozen(self, key):
        return key in self.known and self.known[key].frozen_at is not None

    def step(self, now, runs, busy):
        """`runs`: Trees with `cls`, `cores`, `started`; `busy`: cores the whole machine uses."""
        live = {r.key: r for r in runs}
        for key in [k for k in self.known if k not in live]:
            del self.known[key]
        arrived = []
        for r in runs:
            m = self.known.setdefault(r.key, Memory())
            if m.frozen_at is None and r.cores >= WORKING:
                if m.worked is None:
                    arrived.append(r)
                m.worked = now
                m.need = max(r.cores, m.need * 0.95)
        limit = FULL * self.share * self.cpus
        working = [r for r in runs if not self.frozen(r.key) and self.known[r.key].worked is not None
                   and now - self.known[r.key].worked <= IDLE_AFTER]
        movable = [r for r in runs if not r.protected and not self.frozen(r.key) and r.cores >= TOUCH]
        freeze = []
        if arrived:
            top = min(rank(r) for r in arrived)
            freeze = [r for r in movable if rank(r) > top]
        elif busy > limit and working:
            top = min(rank(r) for r in working)
            over = max(busy - limit, 1.0)
            for r in sorted(movable, key=lambda r: (rank(r), r.started), reverse=True):
                if rank(r) <= top or over <= 0:
                    break
                freeze.append(r)
                over -= r.cores
                self.known[r.key].not_before = now + BACKOFF
        if freeze:
            for r in freeze:
                m = self.known[r.key]
                m.frozen_at, m.need = now, max(m.need, r.cores)
            self.settled = now + SETTLE
        return [r.key for r in freeze], self.thaw(now, live, working, limit - busy)

    def thaw(self, now, live, working, free):
        """The highest class with work goes on whole and at once; a lower one only into the CPU that is left."""
        held = sorted((live[k] for k, m in self.known.items() if m.frozen_at is not None and m.frozen_at < now),
                      key=lambda r: (rank(r), r.started))
        if not held:
            return []
        top = min([rank(r) for r in working if not self.frozen(r.key)] + [rank(held[0])])
        out = []
        for r in held:
            m = self.known[r.key]
            need = max(m.need, WORKING)
            if rank(r) > top and (now < self.settled or now < m.not_before or need > free):
                continue
            free -= need
            m.frozen_for += now - m.frozen_at
            m.frozen_at, m.worked = None, now
            out.append(r.key)
        if out:
            self.settled = max(self.settled, now + 2 * EVERY)   # let the thawed ones show what they take
        return out


class Cap:
    """Keeps the whole machine under a share of its cores: agent work gets that share minus what everything else takes.
    Written straight into the agent slice's `cpu.max`, so nothing is stopped, only slowed."""

    def __init__(self, share, directory, cpus=None, clock=time.monotonic, stat='/proc/stat'):
        self.cpus = cpus or os.cpu_count() or 1
        self.total = share * self.cpus
        self.floor = FLOOR * self.cpus
        self.directory = directory
        self.clock = clock
        self.stat = stat
        self.last = None              # (time, all ticks, idle ticks, the slice's CPU microseconds)
        self.others = 0.0             # cores used outside the agent slice, smoothed
        self.wrote = None

    def step(self, busy, agents):
        """The cores agent work may take now. Others' growth counts at once, their fall slowly: no swinging."""
        others = max(0.0, busy - agents)
        self.others = others if others > self.others else self.others + (others - self.others) * EASE
        return max(self.floor, self.total - SPARE * self.cpus - self.others)

    def tick(self):
        with open(self.stat) as f:
            v = [int(x) for x in f.readline().split()[1:9]]
        used = system.cpu_usage_usec(self.directory)
        if used is None:              # the slice exists only while something runs in it
            self.last = None
            return
        now, before = self.clock(), self.last
        self.last = (now, sum(v), v[3] + v[4], used)
        if before is None or now <= before[0] or self.last[1] <= before[1]:
            return
        busy = (1 - (self.last[2] - before[2]) / (self.last[1] - before[1])) * self.cpus
        self.write(self.step(busy, max(0, used - before[3]) / 1e6 / (now - before[0])))

    def write(self, cores):
        text = f'{int(cores * PERIOD)} {PERIOD}'
        path = os.path.join(self.directory, 'cpu.max')
        try:
            with open(path) as f:
                if f.read().split() == text.split():
                    return
            with open(path, 'w') as f:
                f.write(text)
            self.wrote = cores
        except OSError as e:
            log.debug('no CPU cap yet: %s', e)

    def close(self):
        """Without the hub the plain share holds, the same as in the slice's unit."""
        if self.wrote is not None:
            self.write(self.total)


def rank(run):
    return CLASSES.index(run.cls)


def frozen_path(state):
    return os.path.join(state, 'frozen.json')


def set_frozen(directory, on):
    try:
        with open(os.path.join(directory, 'cgroup.freeze'), 'w') as f:
            f.write('1' if on else '0')
        return True
    except OSError:
        return False   # the run ended


def thaw_all(state):
    """Continues everything a hub left frozen: at its start, at its end and from the unit's ExecStopPost."""
    try:
        with open(frozen_path(state)) as f:
            count = sum(set_frozen(d, False) for d in json.load(f))
        os.unlink(frozen_path(state))
    except (OSError, ValueError):
        return 0
    return count


def cgroup_of(pid):
    try:
        with open(f'/proc/{pid}/cgroup') as f:
            path = f.read().strip().split('::', 1)[-1]
    except OSError:
        return None
    return os.path.join(system.CGROUP_ROOT, path.lstrip('/')) if path != '/' else None


def pids_in(directory):
    """The processes of a cgroup without children; None when it has child cgroups or is gone."""
    try:
        if any(e.is_dir() for e in os.scandir(directory)):
            return None
        with open(os.path.join(directory, 'cgroup.procs')) as f:
            return {int(line) for line in f}
    except OSError:
        return None


def adopt(unit, slice_name, pids):
    """Asks systemd to put running processes into a new scope of their own (a few ms); False when it refuses."""
    argv = ['busctl', '--user', 'call', 'org.freedesktop.systemd1', '/org/freedesktop/systemd1',
            'org.freedesktop.systemd1.Manager', 'StartTransientUnit', 'ssa(sv)a(sa(sv))', unit, 'fail', '3',
            'PIDs', 'au', str(len(pids)), *map(str, pids), 'Slice', 's', slice_name,
            'CollectMode', 's', 'inactive-or-failed', '0']
    try:
        return subprocess.run(argv, capture_output=True, timeout=2).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


class Watcher:
    def __init__(self, cfg, state, sessions, pfx='agenthub', tell=None, clock=time.monotonic, cpus=None):
        self.cfg = cfg
        self.state = state
        self.pfx = pfx
        self.adopted = 0              # numbers the scopes
        self.sessions = sessions      # the scheduler's {id: Session}
        self.tell = tell or (lambda sid, line: None)
        self.clock = clock
        self.arbiter = Arbiter(cpus or os.cpu_count() or 1, cfg.cpu_limit)
        self.never = [re.compile(p) for p in cfg.never_freeze]
        self.marks = {}               # (pid, start, comm) → session id or None
        self.used = {}                # (pid, start) → CPU ticks at the last look
        self.looked = None
        self.machine = None
        self.runs = {}
        self.stopped = set()          # the frozen cgroup directories, exactly what is on disk
        self.agents = {}              # pid → (command name, folder) of every agent process found
        self.shells = {}              # (pid, start) → is it an agent's shell for one tool call
        self.frozen_total = {}        # key → (session, command, seconds): for the word at the end

    # reading /proc

    def table(self):
        """{pid: (ppid, start, comm, state, ticks, rss)} of this user's processes."""
        out, uid = {}, os.getuid()
        for name in os.listdir('/proc'):
            if not name.isdigit():
                continue
            try:
                with open(f'/proc/{name}/stat') as f:
                    if os.fstat(f.fileno()).st_uid != uid:
                        continue
                    head, tail = f.read().rsplit(')', 1)
            except OSError:
                continue
            t = tail.split()
            out[int(name)] = (int(t[1]), int(t[19]), head.split('(', 1)[1], t[0], int(t[11]) + int(t[12]),
                              int(t[21]) * PAGE)
        return out

    def mark(self, pid, start, comm, uptime):
        key = (pid, start, comm)
        if self.marks.get(key):
            return self.marks[key]
        young = uptime - start / TICKS < 5   # between fork and exec it still shows its parent's environment
        if key in self.marks and not young:
            return None
        try:
            with open(f'/proc/{pid}/environ', 'rb') as f:
                found = next((v[len(MARKER):].decode(errors='replace') for v in f.read().split(b'\0')
                              if v.startswith(MARKER)), None)
        except OSError:
            found = None
        self.marks[key] = found
        return found

    def look(self):
        """The runs of all agents now, with the cores each took since the last look, and the machine's busy cores."""
        table, now = self.table(), self.clock()
        with open('/proc/uptime') as f:
            uptime = float(f.read().split()[0])
        with open('/proc/stat') as f:
            v = [int(x) for x in f.readline().split()[1:9]]
        machine = (sum(v), v[3] + v[4])
        agents = {pid for pid, p in table.items() if p[2] in AGENTS}
        agents |= {s.pid for s in self.sessions.values() if s.pid in table}
        above = set()                 # everything over an agent (a tmux server, a terminal) is never touched
        for pid in agents:
            pid = table[pid][0]
            while pid in table and pid not in above:
                above.add(pid)
                pid = table[pid][0]
        self.agents = {}
        for pid in agents:
            try:
                self.agents[pid] = (table[pid][2], os.readlink(f'/proc/{pid}/cwd'))
            except OSError:
                pass
        by_pid = {s.pid: s.id for s in self.sessions.values() if s.pid}
        runs, used = {}, {}
        span = now - self.looked if self.looked is not None else None
        for pid, (_, start, _, _, ticks, rss) in table.items():
            used[(pid, start)] = ticks
            top, session, up, below = None, None, pid, None
            while up in table and up not in agents:
                found = self.mark(up, table[up][1], table[up][2], uptime)
                if found:
                    top, session = up, found
                parent = table[up][0]
                if parent in agents and top is None and below is not None and self.tool_shell(up, table[up][1]):
                    top, session = below, by_pid.get(parent, f'pid-{parent}')
                below, up = up, parent
            if top is None or pid == os.getpid():
                continue
            key = (top, table[top][1])
            run = runs.get(key)
            if run is None:
                run = runs[key] = Tree(key, session, started=key[1])
                try:
                    run.cwd = os.readlink(f'/proc/{top}/cwd')
                except OSError:
                    pass
                run.cls = self.class_of(session, run.cwd)
            run.members[pid] = start
            run.rss += rss
            run.protected = run.protected or pid in above
            if span:
                run.cores += max(0, ticks - self.used.get((pid, start), 0)) / TICKS / span
        busy = 0.0
        if self.machine is not None and machine[0] > self.machine[0]:
            idle = (machine[1] - self.machine[1]) / (machine[0] - self.machine[0])
            busy = max(0.0, 1 - idle) * self.arbiter.cpus
        self.machine, self.looked, self.used = machine, now, used
        self.shells = {k: v for k, v in self.shells.items() if k in used}
        self.marks = {k: v for k, v in self.marks.items() if (k[0], k[1]) in used}
        return runs, busy

    def tool_shell(self, pid, start):
        key = (pid, start)
        if key not in self.shells:
            try:
                with open(f'/proc/{pid}/cmdline', 'rb') as f:
                    self.shells[key] = TOOL_SHELL in f.read()
            except OSError:
                return False
        return self.shells[key]

    def class_of(self, sid, cwd):
        """The class given to the session by hand, else the rule for the folder the command works in, else the
        session's own (a command in a temporary folder belongs to the project of its session)."""
        session = self.sessions.get(sid)
        if session is not None and session.override:
            return session.override
        cls, why = self.cfg.class_for_path(cwd)
        if why != 'default':
            return cls
        if session is not None:
            return session.cls
        pid = sid[4:] if sid.startswith('pid-') else ''
        folder = self.agents.get(int(pid), ('', ''))[1] if pid.isdigit() else ''
        return self.cfg.class_for_path(folder)[0] if folder else cls

    def unregistered(self):
        """Agent processes that never registered: their work is watched all the same."""
        known = {s.pid for s in self.sessions.values()}
        return [{'id': f'pid-{pid}', 'agent': name, 'pid': pid, 'cwd': cwd, 'class': self.cfg.class_for_path(cwd)[0],
                 'source': 'found in /proc'} for pid, (name, cwd) in sorted(self.agents.items()) if pid not in known]

    def command(self, pid):
        try:
            with open(f'/proc/{pid}/cmdline', 'rb') as f:
                return f.read().decode(errors='replace').replace('\0', ' ').strip()
        except OSError:
            return ''

    # acting

    def save(self, directories):
        self.stopped = set(directories)
        os.makedirs(self.state, mode=0o700, exist_ok=True)
        path = frozen_path(self.state)
        with open(path + '.tmp', 'w') as f:
            json.dump(sorted(self.stopped), f)
        os.replace(path + '.tmp', path)

    def own_cgroups(self, run):
        """The cgroups that hold only processes of this run. The rest of it, sitting in a shared cgroup (a terminal
        tab, the session's own), is moved to a new scope and counts from the next look on."""
        places = {}
        for pid in run.members:
            directory = cgroup_of(pid)
            if directory:
                places.setdefault(directory, []).append(pid)
        own, shared = [], []
        for directory, pids in places.items():
            inside = pids_in(directory)
            if inside is not None and inside <= set(run.members):
                own.append(directory)
            else:
                shared += pids
        if shared:
            self.adopted += 1
            unit = f'{self.pfx}-seen-{run.key[0]}-{os.getpid()}-{self.adopted}.scope'
            if not adopt(unit, system.class_slice(self.pfx, run.cls), shared):
                log.debug('no scope for run %s yet', run.key[0])
        return own

    def apply(self, runs):
        """Makes the frozen cgroups exactly those of the frozen runs. Written down before the freeze, so a crash in
        between still continues them; whatever no frozen run owns any more goes on, whoever its parent was."""
        want = set()
        for key, run in runs.items():
            if self.arbiter.frozen(key):
                want.update(self.own_cgroups(run))
            elif not run.protected and self.arbiter.known[key].worked is not None:
                self.own_cgroups(run)   # a scope in time: the freeze is then one write, and its class weight counts
        if want == self.stopped:
            return
        go_on, fresh = self.stopped - want, want - self.stopped
        self.save(want | self.stopped)
        for directory in go_on:
            set_frozen(directory, False)
        for directory in fresh:
            set_frozen(directory, True)
        self.save(want)

    def tick(self):
        runs, busy = self.look()
        for key, run in runs.items():
            if self.never and not run.protected and run.cores >= TOUCH and not self.arbiter.frozen(key):
                run.protected = any(p.search(self.command(pid)) for pid in run.members for p in self.never)
        freeze, thaw = self.arbiter.step(self.clock(), list(runs.values()), busy)
        self.runs = runs
        for key in thaw:
            self.frozen_total[key] = (runs[key].session, ' '.join(self.command(key[0]).split())[:80], self.arbiter.known[key].frozen_for)
        self.apply(runs)
        if freeze or thaw:
            log.info('priority: froze %d runs, continued %d; machine %.1f of %d cores', len(freeze), len(thaw), busy,
                     self.arbiter.cpus)
        for key in [k for k in self.frozen_total if k not in runs]:
            session, command, seconds = self.frozen_total.pop(key)
            if seconds >= TELL_AFTER and session in self.sessions:
                self.tell(session, f'agenthub: `{command}` ended; it had been frozen for {seconds:.0f} s in all for '
                                   'higher-priority work. If it failed on a timeout, that pause is the reason: rerun it.')

    def status(self):
        now, out = self.clock(), []
        for key, run in self.runs.items():
            m = self.arbiter.known.get(key)
            if m is None or not (m.frozen_at is not None or run.cores >= TOUCH):
                continue
            out.append({'pid': key[0], 'session': run.session, 'class': run.cls, 'cwd': run.cwd, 'rss': run.rss,
                        'cores': round(run.cores, 1), 'need': round(m.need, 1), 'processes': len(run.members),
                        'state': 'frozen' if m.frozen_at is not None else 'running',
                        'frozen_for': round(m.frozen_for + (now - m.frozen_at if m.frozen_at is not None else 0), 1),
                        'cmd': ' '.join(self.command(key[0]).split())[:200]})
        return sorted(out, key=lambda r: (r['class'], r['state'] == 'frozen', r['pid']))

    def close(self):
        self.stopped = set()
        return thaw_all(self.state)
