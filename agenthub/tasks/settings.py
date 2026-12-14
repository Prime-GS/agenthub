"""Task queue settings: ~/.config/agenthub/tasks.toml, kept apart from the hub's config that every hook reads."""
import os
import tomllib
from dataclasses import dataclass, field

from ..config import ConfigError, expect, parse_duration

MODES = ('branch', 'push')
DEFAULT_MAX_RUNNING = 4
TASK_KEYS = ('max_running', 'task_timeout', 'fail_window', 'fail_limit', 'claude', 'agenthub', 'state_dir')
PROJECT_KEYS = ('path', 'base', 'remote', 'mode', 'check', 'agent', 'model', 'effort', 'priority')


@dataclass
class Project:
    path: str
    base: str = 'main'
    remote: str | None = 'origin'
    mode: str = 'branch'
    check: str | None = None
    agent: str | None = None
    model: str | None = None
    effort: str | None = None
    priority: int = 0


@dataclass
class TaskSettings:
    max_running: int = DEFAULT_MAX_RUNNING
    task_timeout: float = 45 * 60.0
    fail_window: int = 10
    fail_limit: int = 3
    claude: str = 'claude'
    agenthub: str = 'agenthub'
    state_dir: str = ''
    projects: list = field(default_factory=list)
    source: str = '(defaults)'

    def project_for(self, path):
        """The configured project whose repo contains `path`, else a default Project for the git root of `path`."""
        path = os.path.realpath(path)
        best = None
        for project in self.projects:
            if path == project.path or path.startswith(project.path.rstrip('/') + '/'):
                if best is None or len(project.path) > len(best.path):
                    best = project
        if best is not None:
            return best
        root = git_root(path)
        if root is None:
            raise ConfigError(f'{path}: not inside a git repository')
        return Project(path=root)


def git_root(path):
    """The nearest directory at or above `path` that holds `.git` (a directory, or a file in a worktree)."""
    while True:
        if os.path.exists(os.path.join(path, '.git')):
            return path
        parent = os.path.dirname(path)
        if parent == path:
            return None
        path = parent


def default_path():
    explicit = os.environ.get('AGENTHUB_TASKS_CONFIG')
    if explicit:
        return explicit
    base = os.environ.get('XDG_CONFIG_HOME') or os.path.expanduser('~/.config')
    return os.path.join(base, 'agenthub', 'tasks.toml')


def default_state_dir():
    base = os.environ.get('XDG_STATE_HOME') or os.path.expanduser('~/.local/state')
    return os.path.join(base, 'agenthub', 'tasks')


def hub_agents_pool():
    """Size of the hub's `agents` pool; any trouble with the hub's config means the default."""
    try:
        from .. import config
        return config.load().pools.get('agents', DEFAULT_MAX_RUNNING)
    except Exception:
        return DEFAULT_MAX_RUNNING


def load_settings(path=None):
    """Settings from `path` (default: $AGENTHUB_TASKS_CONFIG or ~/.config/agenthub/tasks.toml); no file = defaults."""
    path = path or default_path()
    try:
        with open(path, 'rb') as f:
            data = tomllib.load(f)
        source = path
    except FileNotFoundError:
        data, source = {}, '(defaults)'
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f'{path}: {e}') from e
    except OSError as e:
        raise ConfigError(f'{path}: {e.strerror}') from e
    return build_settings(data, source)


def _known(table, keys, where):
    unknown = sorted(set(table) - set(keys))
    if unknown:
        raise ConfigError(f'{where}.{unknown[0]}: unknown key, expected one of {", ".join(keys)}')


def _count(value, where, low=1):
    if expect(value, int, where, 'a whole number') < low:
        raise ConfigError(f'{where}: expected at least {low}, got {value}')
    return value


def _text(value, where, what='a string'):
    return None if value is None else expect(value, str, where, what)


def build_settings(data, source='(defaults)'):
    unknown = sorted(set(data) - {'tasks', 'projects'})
    if unknown:
        raise ConfigError(f'{source}: {unknown[0]}: unknown section, expected [tasks] or [[projects]]')
    tasks = expect(data.get('tasks', {}), dict, f'{source}: [tasks]', 'a table')
    _known(tasks, TASK_KEYS, f'{source}: tasks')
    at = f'{source}: tasks'
    state_dir = expect(tasks.get('state_dir', default_state_dir()), str, f'{at}.state_dir', 'a path')
    settings = TaskSettings(
        max_running=_count(tasks['max_running'], f'{at}.max_running') if 'max_running' in tasks else hub_agents_pool(),
        task_timeout=parse_duration(tasks.get('task_timeout', '45m'), f'{at}.task_timeout'),
        fail_window=_count(tasks.get('fail_window', 10), f'{at}.fail_window'),
        fail_limit=_count(tasks.get('fail_limit', 3), f'{at}.fail_limit'),
        claude=expect(tasks.get('claude', 'claude'), str, f'{at}.claude', 'a command'),
        agenthub=expect(tasks.get('agenthub', 'agenthub'), str, f'{at}.agenthub', 'a command'),
        state_dir=os.path.abspath(os.path.expanduser(state_dir)),
        source=source,
    )
    if settings.task_timeout <= 0:
        raise ConfigError(f'{at}.task_timeout: expected a duration above zero')
    for i, rule in enumerate(expect(data.get('projects', []), list, f'{source}: projects', 'a list of [[projects]]')):
        at = f'{source}: projects[{i}]'
        rule = expect(rule, dict, at, 'a table')
        _known(rule, PROJECT_KEYS, at)
        if 'path' not in rule:
            raise ConfigError(f'{at}.path: missing; a project needs the path of its repository')
        path = os.path.realpath(os.path.expanduser(expect(rule['path'], str, f'{at}.path', 'a path')))
        remote = rule.get('remote', 'origin')
        if remote in ('', False):
            remote = None
        mode = rule.get('mode', 'branch')
        if mode not in MODES:
            raise ConfigError(f'{at}.mode: expected one of {", ".join(MODES)}, got {mode!r}')
        if mode == 'push' and remote is None:
            raise ConfigError(f'{at}.remote: mode "push" needs a remote')
        settings.projects.append(Project(
            path=path,
            base=expect(rule.get('base', 'main'), str, f'{at}.base', 'a branch name'),
            remote=_text(remote, f'{at}.remote', 'a remote name, or "" for none'),
            mode=mode,
            check=_text(rule.get('check'), f'{at}.check', 'a shell command'),
            agent=_text(rule.get('agent'), f'{at}.agent'),
            model=_text(rule.get('model'), f'{at}.model'),
            effort=_text(rule.get('effort'), f'{at}.effort'),
            priority=expect(rule.get('priority', 0), int, f'{at}.priority', 'an integer'),
        ))
    return settings
