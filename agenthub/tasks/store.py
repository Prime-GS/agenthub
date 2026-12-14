"""SQLite store of tasks, their events and a few flags.

One connection per call, WAL and a busy timeout: the daemon's threads and a CLI process can write at the same time.
Every state change goes through a compare-and-set (`UPDATE … WHERE state = ?`) and leaves an event.
"""
import json
import os
import sqlite3
import time
from contextlib import contextmanager

STATES = ('queued', 'running', 'merging', 'needs_owner', 'done', 'failed', 'cancelled')
TERMINAL = ('done', 'failed', 'cancelled')
KINDS = ('work', 'merge')
JSON_FIELDS = ('deps', 'result', 'files')
FIELDS = ('project', 'title', 'brief', 'deps', 'check_cmd', 'agent', 'model', 'effort', 'priority', 'state',
          'attempts', 'max_attempts', 'branch', 'worktree', 'result', 'question', 'answer', 'kind', 'parent',
          'not_before', 'files')
BUSY_TIMEOUT_MS = 10000

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project TEXT NOT NULL,
    title TEXT NOT NULL,
    brief TEXT NOT NULL,
    deps TEXT NOT NULL DEFAULT '[]',
    check_cmd TEXT,
    agent TEXT,
    model TEXT,
    effort TEXT,
    priority INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'queued' CHECK (state IN ({', '.join(repr(s) for s in STATES)})),
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 2,
    branch TEXT,
    worktree TEXT,
    result TEXT,
    question TEXT,
    answer TEXT,
    kind TEXT NOT NULL DEFAULT 'work' CHECK (kind IN ({', '.join(repr(k) for k in KINDS)})),
    parent INTEGER,
    not_before REAL,
    files TEXT,
    created REAL NOT NULL,
    updated REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS tasks_state ON tasks (state);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task INTEGER NOT NULL,
    at REAL NOT NULL,
    what TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS events_task ON events (task);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


def _encode(fields):
    out = {}
    for key, value in fields.items():
        if key not in FIELDS:
            raise ValueError(f'unknown task field {key!r}')
        if key in JSON_FIELDS and value is not None and not isinstance(value, str):
            value = json.dumps(value)
        out[key] = value
    if 'state' in out and out['state'] not in STATES:
        raise ValueError(f'unknown task state {out["state"]!r}')
    if 'kind' in out and out['kind'] not in KINDS:
        raise ValueError(f'unknown task kind {out["kind"]!r}')
    return out


def _decode(row):
    if row is None:
        return None
    task = dict(row)
    for key in JSON_FIELDS:
        if task[key] is not None:
            task[key] = json.loads(task[key])
    return task


class Store:
    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), mode=0o700, exist_ok=True)
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))   # briefs and results stay the owner's, like history.py
        with self._conn() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript(SCHEMA)

    @contextmanager
    def _conn(self, write=False):
        """A connection for one call; `write` takes the write lock up front so a read-then-write cannot interleave."""
        db = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute(f'PRAGMA busy_timeout={BUSY_TIMEOUT_MS}')
            if write:
                db.execute('BEGIN IMMEDIATE')
                try:
                    yield db
                except BaseException:
                    db.execute('ROLLBACK')
                    raise
                db.execute('COMMIT')
            else:
                yield db
        finally:
            db.close()

    @staticmethod
    def _event(db, task_id, what, detail=''):
        db.execute('INSERT INTO events (task, at, what, detail) VALUES (?, ?, ?, ?)',
                   (task_id, time.time(), what, detail or ''))

    def add(self, **fields):
        for key in ('project', 'title', 'brief'):
            if not fields.get(key):
                raise ValueError(f'a task needs {key!r}')
        fields.setdefault('deps', [])
        fields.setdefault('state', 'queued')
        fields = _encode(fields)
        now = time.time()
        fields['created'] = fields['updated'] = now
        cols = ', '.join(fields)
        marks = ', '.join('?' for _ in fields)
        with self._conn(write=True) as db:
            task_id = db.execute(f'INSERT INTO tasks ({cols}) VALUES ({marks})', tuple(fields.values())).lastrowid
            self._event(db, task_id, 'added', fields['state'])
        return task_id

    def get(self, task_id):
        with self._conn() as db:
            return _decode(db.execute('SELECT * FROM tasks WHERE id = ?', (task_id,)).fetchone())

    def list(self, state=None, project=None):
        where, args = [], []
        if state is not None:
            where.append('state = ?')
            args.append(state)
        if project is not None:
            where.append('project = ?')
            args.append(project)
        sql = 'SELECT * FROM tasks' + (' WHERE ' + ' AND '.join(where) if where else '') + ' ORDER BY id'
        with self._conn() as db:
            return [_decode(r) for r in db.execute(sql, args).fetchall()]

    def ready(self, limit):
        """Queued tasks whose deps are all done and whose not_before has passed: priority desc, then oldest first."""
        if limit <= 0:
            return []
        with self._conn() as db:
            queued = db.execute("SELECT * FROM tasks WHERE state = 'queued' AND (not_before IS NULL OR not_before <= ?)"
                                ' ORDER BY priority DESC, created ASC, id ASC', (time.time(),)).fetchall()
            done = {r[0] for r in db.execute("SELECT id FROM tasks WHERE state = 'done'")}
        out = []
        for row in queued:
            task = _decode(row)
            if all(dep in done for dep in task['deps'] or []):
                out.append(task)
                if len(out) >= limit:
                    break
        return out

    def transition(self, task_id, frm, to, **fields):
        """Compare-and-set: move from `frm` (a state or several) to `to` with `fields`; False when not in `frm`."""
        frm = (frm,) if isinstance(frm, str) else tuple(frm)
        fields = _encode({**fields, 'state': to})
        fields['updated'] = time.time()
        sets = ', '.join(f'{k} = ?' for k in fields)
        marks = ', '.join('?' for _ in frm)
        with self._conn(write=True) as db:
            row = db.execute(f'SELECT state FROM tasks WHERE id = ? AND state IN ({marks})', (task_id, *frm)).fetchone()
            if row is None:
                return False
            cur = db.execute(f'UPDATE tasks SET {sets} WHERE id = ? AND state = ?',
                             (*fields.values(), task_id, row[0]))
            if cur.rowcount != 1:
                return False
            self._event(db, task_id, 'state', f'{row[0]} -> {to}')
        return True

    def update(self, task_id, **fields):
        if not fields:
            return
        fields = _encode(fields)
        fields['updated'] = time.time()
        sets = ', '.join(f'{k} = ?' for k in fields)
        with self._conn(write=True) as db:
            old = db.execute('SELECT state FROM tasks WHERE id = ?', (task_id,)).fetchone()
            if old is None:
                raise KeyError(task_id)
            db.execute(f'UPDATE tasks SET {sets} WHERE id = ?', (*fields.values(), task_id))
            if 'state' in fields and fields['state'] != old[0]:
                self._event(db, task_id, 'state', f'{old[0]} -> {fields["state"]}')

    def event(self, task_id, what, detail=''):
        with self._conn(write=True) as db:
            self._event(db, task_id, what, detail)

    def events(self, task_id):
        with self._conn() as db:
            return [dict(r) for r in db.execute('SELECT * FROM events WHERE task = ? ORDER BY id', (task_id,))]

    def answer(self, task_id, text):
        """The owner's answer to a task's question: appended to the brief, the task goes back to the queue."""
        with self._conn(write=True) as db:
            cur = db.execute("UPDATE tasks SET brief = brief || ?, answer = ?, question = NULL, state = 'queued',"
                             " updated = ? WHERE id = ? AND state = 'needs_owner'",
                             (f"\n\nOwner's answer: {text}", text, time.time(), task_id))
            if cur.rowcount != 1:
                return False
            self._event(db, task_id, 'state', 'needs_owner -> queued')
            self._event(db, task_id, 'answer', text)
        return True

    def cancel(self, task_id):
        marks = ', '.join('?' for _ in TERMINAL)
        with self._conn(write=True) as db:
            row = db.execute(f'SELECT state FROM tasks WHERE id = ? AND state NOT IN ({marks})',
                             (task_id, *TERMINAL)).fetchone()
            if row is None:
                return False
            db.execute("UPDATE tasks SET state = 'cancelled', updated = ? WHERE id = ?", (time.time(), task_id))
            self._event(db, task_id, 'state', f'{row[0]} -> cancelled')
        return True

    def recent_outcomes(self, n):
        """States of the last `n` finished work tasks, newest first: 'done' or 'failed'. A task failed only because
        a dependency failed (result.dependency set) is left out: the quality stop counts each failure once."""
        with self._conn() as db:
            rows = db.execute("SELECT state FROM tasks WHERE kind = 'work' AND state IN ('done', 'failed')"
                              " AND CASE WHEN json_valid(result) THEN json_extract(result, '$.dependency') END IS NULL"
                              ' ORDER BY updated DESC, id DESC LIMIT ?', (n,)).fetchall()
        return [r[0] for r in rows]

    def meta_get(self, key, default=None):
        with self._conn() as db:
            row = db.execute('SELECT value FROM meta WHERE key = ?', (key,)).fetchone()
        return default if row is None else row[0]

    def meta_set(self, key, value):
        """Set a flag; None removes it."""
        with self._conn(write=True) as db:
            if value is None:
                db.execute('DELETE FROM meta WHERE key = ?', (key,))
            else:
                db.execute('INSERT INTO meta (key, value) VALUES (?, ?)'
                           ' ON CONFLICT (key) DO UPDATE SET value = excluded.value', (key, str(value)))
