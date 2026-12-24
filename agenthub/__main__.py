import argparse
import json
import os
import sys
import time

from . import __version__


def parser():
    p = argparse.ArgumentParser(prog='agenthub', description='Load hub for AI agent sessions on one Linux machine.')
    p.add_argument('--version', action='version', version=f'agenthub {__version__}')
    sub = p.add_subparsers(dest='command', required=True)

    run = sub.add_parser('run', help='run a heavy command through the hub')
    run.add_argument('--session', help='session id (default: $AGENTHUB_SESSION, else the calling shell)')
    run.add_argument('--estimate', help='expected peak memory, e.g. 2G (default: learned from past runs, '
                                        'else from kind rules)')
    run.add_argument('--kind', help='kind name from the config (default: matched from the command line)')
    run.add_argument('--pool', action='append', metavar='NAME',
                     help='take one unit of this pool while running; repeatable (default: the kind\'s pools)')
    run.add_argument('--wait', help='longest time to wait in the queue, e.g. 10m (default: no limit)')
    run.add_argument('--shell', help='run this command line with bash -c instead of argv')
    run.add_argument('--grant', type=int, metavar='RUN',
                     help='run under a grant a hook already waited for; queues as usual when it is gone')
    run.add_argument('argv', nargs=argparse.REMAINDER, help='-- command and arguments')

    st = sub.add_parser('status', help='sessions, runs and the queue')
    st.add_argument('--json', action='store_true')
    st.add_argument('--line', action='store_true',
                    help='one short line for a status line; prints nothing when the hub is not running')
    st.add_argument('--session', help='for --line: whose share to show (default: session_id of the JSON on stdin, '
                                      'as Claude Code passes it)')

    why = sub.add_parser('why', help='explain the decision about one run')
    why.add_argument('run', type=int)

    adm = sub.add_parser('admissions', help='pause or resume starting new runs (running ones are not touched)')
    adm.add_argument('action', nargs='?', choices=('pause', 'resume'), help='without it: show the state')
    adm.add_argument('--reason', default='paused by hand')

    sub.add_parser('thaw', help='continue everything a stopped hub left frozen (its unit runs this)')

    stop = sub.add_parser('stop', help='stop a run (or take it out of the queue)')
    stop.add_argument('run', type=int)
    stop.add_argument('--reason', default='stopped by hand')

    ses = sub.add_parser('session', help='register, end or reprioritise a session')
    ses.add_argument('action', choices=('start', 'end', 'prio'))
    ses.add_argument('id')
    ses.add_argument('cls', nargs='?', help='class for prio: p0..p3')
    ses.add_argument('--agent', default='unknown')
    ses.add_argument('--pid', type=int, help='process whose exit ends the session (default: the calling shell; 0: none)')
    ses.add_argument('--cwd')
    ses.add_argument('--title', default='')

    hook = sub.add_parser('hook', help='a Claude Code hook: reads its JSON on stdin (used by the plugin)')
    hook.add_argument('event', choices=('session-start', 'session-end', 'pre-tool-use', 'post-tool-use'))

    wrap = sub.add_parser('wrap', help='run an agent without hooks (Codex CLI, a shell) as a session whose builds '
                                       'and tests go through the hub')
    wrap.add_argument('--agent', help='agent name for the session (default: the program\'s name)')
    wrap.add_argument('argv', nargs=argparse.REMAINDER, help='-- command and arguments')

    sub.add_parser('mcp', help='MCP server on stdio with a `run` tool, for agents without hooks')
    shim = sub.add_parser('shim')   # what the shims of `wrap` call; not for people
    shim.add_argument('tool')
    shim.add_argument('args', nargs=argparse.REMAINDER)

    sub.add_parser('hub', help='run the hub in the foreground (systemd starts it through the socket)')
    for name in ('install', 'uninstall'):
        i = sub.add_parser(name, help=f'{name} the systemd user units')
        i.add_argument('--runtime', action='store_true', help='units in $XDG_RUNTIME_DIR (gone after reboot; tests)')
    extras = sub.add_parser('root-extras', help='print a script for root that lets disk weights and the desktop '
                                                'memory protection count (agenthub never runs it)')
    extras.add_argument('--undo', action='store_true', help='print the script that removes them')
    task_parsers(sub)
    return p


def task_parsers(sub):
    from .tasks.store import STATES
    task = sub.add_parser('task', help='the task queue: add, list, answer and cancel tasks for agents')
    acts = task.add_subparsers(dest='action', required=True)
    add = acts.add_parser('add', help='queue a task (or a batch with --from)')
    add.add_argument('--from', dest='batch', metavar='FILE.jsonl',
                     help='one JSON object per line with the keys below (project, title, brief or brief_file, ...)')
    add.add_argument('--project', metavar='PATH', help='a path inside the repository')
    add.add_argument('--title')
    add.add_argument('--brief', help='what to do')
    add.add_argument('--brief-file', metavar='FILE', help='read the brief from a file')
    add.add_argument('--check', help='shell command that proves the task is done (default: the project\'s)')
    add.add_argument('--after', metavar='ID[,ID]', help='start only when these tasks are done')
    add.add_argument('--agent')
    add.add_argument('--model')
    add.add_argument('--effort')
    add.add_argument('--priority', type=int, help='higher starts first (default: the project\'s)')
    ls = acts.add_parser('ls', help='list tasks')
    ls.add_argument('--state', choices=STATES)
    ls.add_argument('--project', metavar='P', help='a path inside the repository, or its directory name')
    for name, text in (('show', 'fields and events of a task'), ('cancel', 'cancel a task that has not finished')):
        acts.add_parser(name, help=text).add_argument('id', type=int)
    ans = acts.add_parser('answer', help='answer the question of a task that waits for its owner')
    ans.add_argument('id', type=int)
    ans.add_argument('text', nargs='+')
    acts.add_parser('inbox', help='tasks that wait for their owner, and failed ones')
    acts.add_parser('pause', help='start no new tasks (running ones go on)')
    acts.add_parser('resume', help='start tasks again')
    tasks = sub.add_parser('tasks', help='the task dispatcher')
    tasks.add_argument('action', choices=('serve',), help='serve: run the dispatcher in the foreground')


TASK_KEYS = ('project', 'title', 'brief', 'brief_file', 'check', 'after', 'agent', 'model', 'effort', 'priority',
             'key')   # key: a name later lines of the same --from file use in `after`


class TaskInputError(Exception):
    pass


def say(text):
    print(f'agenthub: {text}', file=sys.stderr, flush=True)


def task_main(args):
    from .config import ConfigError
    from .tasks.settings import load_settings
    from .tasks.store import Store
    try:
        settings = load_settings()
        store = Store(os.path.join(settings.state_dir, 'tasks.db'))
        if args.command == 'tasks':
            return task_serve(store, settings)
        return globals()[f'task_{args.action}'](store, settings, args)
    except (ConfigError, TaskInputError) as e:
        say(e)
        return 2
    except KeyboardInterrupt:
        return 130


def parse_after(value, where, names=None):
    """Task ids; in a --from file also ('key', name) for a task an earlier line of the same file adds."""
    if value is None or value == '':
        return []
    items = value.split(',') if isinstance(value, str) else value if isinstance(value, list) else [value]
    deps = []
    for item in items:
        text = str(item).strip()
        if isinstance(item, bool):
            break
        if isinstance(item, int) or text.isdigit():
            deps.append(int(text))
        elif names is not None and text in names:
            deps.append(('key', text))
        else:
            break
    if len(deps) != len(items):
        known = ' or keys of earlier lines' if names is not None else ''
        raise TaskInputError(f'{where}after: expected task ids like 3,4{known}, got {value!r}')
    return deps


def task_fields(store, settings, spec, where='', base_dir='.', names=None):
    """Store fields for one task from CLI options or a JSONL object; raises TaskInputError before anything is added."""
    unknown = sorted(k for k in spec if k not in TASK_KEYS)
    if unknown:
        raise TaskInputError(f'{where}unknown key {unknown[0]!r}, expected {", ".join(TASK_KEYS)}')
    if spec.get('key') is not None and names is None:
        raise TaskInputError(f'{where}key: only lines of a --from file have keys')
    for key in ('project', 'title', 'brief', 'brief_file', 'check', 'agent', 'model', 'effort', 'key'):
        if spec.get(key) is not None and not isinstance(spec[key], str):
            raise TaskInputError(f'{where}{key}: expected a string, got {spec[key]!r}')
    for key in ('project', 'title'):
        if not (spec.get(key) or '').strip():
            raise TaskInputError(f'{where}a task needs {key}')
    if (spec.get('brief') is None) == (spec.get('brief_file') is None):
        raise TaskInputError(f'{where}give the brief either as text or as a file, one of the two')
    brief = spec.get('brief')
    if brief is None:
        path = os.path.join(base_dir, os.path.expanduser(spec['brief_file']))
        try:
            with open(path, encoding='utf-8') as f:
                brief = f.read()
        except (OSError, UnicodeDecodeError) as e:
            raise TaskInputError(f'{where}brief_file {path}: {getattr(e, "strerror", None) or e}') from e
    if not brief.strip():
        raise TaskInputError(f'{where}the brief is empty')
    folder = os.path.join(base_dir, os.path.expanduser(spec['project']))
    if not os.path.isdir(folder):
        raise TaskInputError(f'{where}project {folder}: no such directory')
    try:
        project = settings.project_for(folder)
    except Exception as e:
        raise TaskInputError(f'{where}{e}') from e
    deps = parse_after(spec.get('after'), where, names)
    for dep in deps:
        if isinstance(dep, int) and store.get(dep) is None:
            raise TaskInputError(f'{where}after: no task {dep}')
    priority = spec.get('priority')
    if priority is None:
        priority = project.priority
    elif not isinstance(priority, int) or isinstance(priority, bool):
        raise TaskInputError(f'{where}priority: expected an integer, got {priority!r}')
    return {'project': project.path, 'title': spec['title'].strip(), 'brief': brief, 'deps': deps,
            'check_cmd': spec.get('check'), 'agent': spec.get('agent'), 'model': spec.get('model'),
            'effort': spec.get('effort'), 'priority': priority}


def task_add(store, settings, args):
    options = {'project': args.project, 'title': args.title, 'brief': args.brief, 'brief_file': args.brief_file,
               'check': args.check, 'after': args.after, 'agent': args.agent, 'model': args.model,
               'effort': args.effort, 'priority': args.priority}
    if args.batch is None:
        batch = [task_fields(store, settings, {k: v for k, v in options.items() if v is not None})]
    else:
        given = sorted(k for k, v in options.items() if v is not None)
        if given:
            raise TaskInputError(f'task add --from takes no other options (got --{given[0].replace("_", "-")})')
        batch = read_batch(store, settings, args.batch)
    ids = {}
    for fields in batch:
        key = fields.pop('key', None)
        fields['deps'] = [ids[dep[1]] if isinstance(dep, tuple) else dep for dep in fields['deps']]
        tid = store.add(**fields)
        if key is not None:
            ids[key] = tid
        print(tid)
    return 0


def read_batch(store, settings, path):
    """Every line checked before any task is added: a bad line adds nothing."""
    try:
        with open(path, encoding='utf-8') as f:
            lines = f.readlines()
    except (OSError, UnicodeDecodeError) as e:
        raise TaskInputError(f'{path}: {getattr(e, "strerror", None) or e}') from e
    base_dir = os.path.dirname(os.path.abspath(path))
    batch, names = [], set()
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        where = f'{path}:{n}: '
        try:
            spec = json.loads(line)
        except json.JSONDecodeError as e:
            raise TaskInputError(f'{where}not JSON: {e.msg}') from e
        if not isinstance(spec, dict):
            raise TaskInputError(f'{where}expected a JSON object')
        fields = task_fields(store, settings, spec, where, base_dir, names)
        key = spec.get('key')
        if key is not None:
            if key in names:
                raise TaskInputError(f'{where}key {key!r} is used by an earlier line')
            names.add(key)
            fields['key'] = key
        batch.append(fields)
    if not batch:
        raise TaskInputError(f'{path}: no tasks')
    return batch


def task_line(task):
    return f'{task["id"]:>4}  {task["state"]:<11}  {os.path.basename(task["project"])}  {task["title"]}'


def task_ls(store, settings, args):
    tasks = store.list(state=args.state)
    if args.project:
        if os.path.isdir(args.project):
            root = settings.project_for(args.project).path
            tasks = [t for t in tasks if t['project'] == root]
        else:
            tasks = [t for t in tasks if os.path.basename(t['project']) == args.project]
    for task in tasks:
        print(task_line(task))
    return 0


def when(at):
    return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(at)) if at else '-'


def task_show(store, settings, args):
    task = store.get(args.id)
    if task is None:
        say(f'no task {args.id}')
        return 1
    for key, value in task.items():
        if key == 'brief' or value is None:
            continue
        if key in ('created', 'updated', 'not_before'):
            value = when(value)
        elif key in ('deps', 'result', 'files'):
            value = json.dumps(value, ensure_ascii=False)
        print(f'{key}: {value}')
    if isinstance(task['result'], dict) and task['result'].get('kept'):   # mode 'branch': the owner merges it
        print(f'kept: branch {task["branch"]} waits for the owner: {task["result"]["kept"]}')
    print('brief:')
    for line in task['brief'].splitlines():
        print(f'  {line}')
    print('events:')
    for ev in store.events(args.id):
        print(f'  {when(ev["at"])}  {ev["what"]}  {ev["detail"]}'.rstrip())
    return 0


def task_cancel(store, settings, args):
    if store.cancel(args.id):
        return 0
    task = store.get(args.id)
    say(f'no task {args.id}' if task is None else f'task {args.id} is already {task["state"]}')
    return 1


def task_answer(store, settings, args):
    if store.answer(args.id, ' '.join(args.text)):
        return 0
    task = store.get(args.id)
    say(f'no task {args.id}' if task is None else f'task {args.id} is {task["state"]}, it asks nothing')
    return 1


def failure_reason(store, task):
    result = task['result']
    if isinstance(result, dict) and result.get('reason'):
        return str(result['reason'])
    for ev in reversed(store.events(task['id'])):
        if ev['what'] != 'state' and ev['detail']:
            return ev['detail']
    return ''


def task_inbox(store, settings, args):
    waiting = store.list(state='needs_owner')
    failed = store.list(state='failed')
    for task in waiting:
        print(task_line(task))
        print(f'      question: {task["question"] or "-"}')
    for task in failed:
        print(task_line(task))
        print(f'      reason: {failure_reason(store, task) or "-"}')
    if not waiting and not failed:
        print('nothing waits for the owner')
    return 0


def task_pause(store, settings, args):
    store.meta_set('paused', 'paused by hand')
    print('paused: no new tasks start, running ones go on')
    return 0


def task_resume(store, settings, args):
    store.meta_set('paused', None)
    store.meta_set('paused_until', None)
    print('resumed')
    return 0


def task_serve(store, settings):
    try:
        from .tasks.dispatcher import Dispatcher
    except ModuleNotFoundError as e:
        if not (e.name or '').startswith(f'{__package__}.tasks'):
            raise
        say(f'tasks serve: the dispatcher is not installed ({e.name} is missing)')
        return 1
    return Dispatcher(store, settings).serve() or 0


def main(argv=None):
    args = parser().parse_args(argv)
    if args.command in ('task', 'tasks'):
        return task_main(args)
    if args.command == 'thaw':
        from . import system, watch
        print(f'continued {watch.thaw_all(system.state_dir(system.prefix()))} processes')
        return 0
    if args.command == 'hub':
        from .hub import main as hub_main
        return hub_main()
    if args.command == 'hook':
        from . import claude
        return claude.main(args.event)
    if args.command in ('wrap', 'shim'):
        from . import wrap
        try:
            return getattr(wrap, f'cmd_{args.command}')(args)
        except KeyboardInterrupt:
            return 130
    if args.command == 'mcp':
        from . import mcp
        return mcp.main()
    if args.command == 'root-extras':
        from . import extras
        return extras.cmd_root_extras(args)
    if args.command in ('install', 'uninstall'):
        from . import install
        return getattr(install, args.command)(runtime=args.runtime)
    if args.command == 'session' and args.action == 'prio' and not args.cls:
        print('agenthub: session prio needs a class (p0..p3)', file=sys.stderr)
        return 2
    from . import client
    try:
        return getattr(client, f'cmd_{args.command}')(args)
    except KeyboardInterrupt:
        return 130


if __name__ == '__main__':
    sys.exit(main())
