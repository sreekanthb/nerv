"""SQLite system of record: messages, receipts, tasks and member status.

Message history and task events are append-only (enforced by triggers). Every
write runs in one ``BEGIN IMMEDIATE`` transaction, so concurrent agents are
serialized by SQLite rather than by convention.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import uuid

SCHEMA_VERSION = '1'
STATUSES = ('proposed', 'ready', 'in_progress', 'blocked', 'review', 'done')

SCHEMA = '''
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE messages (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  id TEXT NOT NULL UNIQUE,
  sender TEXT NOT NULL,
  created_at TEXT NOT NULL,
  kind TEXT NOT NULL,
  task_id TEXT,
  reply_to TEXT,
  body TEXT NOT NULL CHECK (length(trim(body)) > 0),
  meta_json TEXT NOT NULL DEFAULT '{}');
CREATE INDEX messages_reply ON messages(reply_to);
CREATE INDEX messages_kind ON messages(kind, seq);
CREATE TABLE recipients (
  message_id TEXT NOT NULL REFERENCES messages(id),
  recipient TEXT NOT NULL,
  PRIMARY KEY (message_id, recipient));
CREATE INDEX recipients_member ON recipients(recipient, message_id);
CREATE TABLE seen (
  member TEXT NOT NULL,
  message_id TEXT NOT NULL REFERENCES messages(id),
  seen_at TEXT NOT NULL,
  PRIMARY KEY (member, message_id));
CREATE TABLE tasks (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL CHECK (length(trim(title)) > 0),
  assignee TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('proposed','ready','in_progress','blocked','review','done')),
  priority INTEGER NOT NULL DEFAULT 2 CHECK (priority BETWEEN 0 AND 4),
  parent_id TEXT REFERENCES tasks(id),
  next_action TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  updated_by TEXT NOT NULL,
  offer_event INTEGER,
  archived_at TEXT);
CREATE INDEX tasks_parent ON tasks(parent_id);
CREATE TABLE task_deps (
  task_id TEXT NOT NULL REFERENCES tasks(id),
  depends_on TEXT NOT NULL REFERENCES tasks(id),
  PRIMARY KEY (task_id, depends_on),
  CHECK (task_id <> depends_on));
CREATE INDEX task_deps_reverse ON task_deps(depends_on);
CREATE TABLE task_events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL REFERENCES tasks(id),
  actor TEXT NOT NULL,
  recorded_at TEXT NOT NULL,
  fields_json TEXT NOT NULL);
CREATE INDEX task_events_task ON task_events(task_id, seq);
CREATE TABLE member_status (
  member TEXT PRIMARY KEY,
  state TEXT NOT NULL,
  task_id TEXT,
  note TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL);
CREATE TRIGGER messages_no_update BEFORE UPDATE ON messages
  BEGIN SELECT RAISE(ABORT, 'message history is append-only'); END;
CREATE TRIGGER messages_no_delete BEFORE DELETE ON messages
  BEGIN SELECT RAISE(ABORT, 'message history is append-only'); END;
CREATE TRIGGER task_events_no_update BEFORE UPDATE ON task_events
  BEGIN SELECT RAISE(ABORT, 'task history is append-only'); END;
CREATE TRIGGER task_events_no_delete BEFORE DELETE ON task_events
  BEGIN SELECT RAISE(ABORT, 'task history is append-only'); END;
'''


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def new_id(prefix):
    return f'{prefix.upper()}-{uuid.uuid4().hex[:12]}'


def exists(project):
    return project.db_path.exists()


def initialize(project):
    """Create an empty board once. Never replaces or resets an existing database."""
    path = project.db_path
    project.state_dir.mkdir(parents=True, exist_ok=True)
    if path.exists():
        with connection(project) as db:
            return {'created': False, 'database': str(path),
                    'messages': db.execute('SELECT count(*) FROM messages').fetchone()[0],
                    'tasks': db.execute('SELECT count(*) FROM tasks').fetchone()[0]}
    fd, name = tempfile.mkstemp(prefix='.nerv-init-', suffix='.db', dir=project.state_dir)
    os.close(fd)
    temporary = Path(name)
    try:
        db = sqlite3.connect(temporary)
        try:
            db.execute('PRAGMA foreign_keys=ON')
            db.executescript(SCHEMA)
            db.execute("INSERT INTO meta VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
            db.execute("INSERT INTO meta VALUES ('created_at', ?)", (now(),))
            db.commit()
            if db.execute('PRAGMA journal_mode=WAL').fetchone()[0] != 'wal':
                raise sqlite3.DatabaseError('WAL journaling is required')
        finally:
            db.close()
        os.chmod(temporary, 0o600)
        try:
            # Atomic no-replace publication: a concurrent init can never clobber a board.
            os.link(temporary, path)
        except FileExistsError:
            pass
    finally:
        for suffix in ('', '-wal', '-shm'):
            Path(str(temporary) + suffix).unlink(missing_ok=True)
    return {'created': True, 'database': str(path), 'messages': 0, 'tasks': 0}


@contextmanager
def connection(project, write=False):
    path = project.db_path
    if not path.exists():
        raise ValueError('No board database. Run `nerv init` (or `nerv doctor`) first.')
    # mode=rw: never silently recreate a board that disappeared mid-session.
    db = sqlite3.connect(path.resolve().as_uri() + '?mode=rw', uri=True, timeout=10,
                         isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA busy_timeout=10000')
        row = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if row is None or row[0] != SCHEMA_VERSION:
            raise ValueError('Unsupported board schema version; upgrade nerv')
        if write:
            db.execute('BEGIN IMMEDIATE')
        yield db
        if write:
            db.execute('COMMIT')
    except BaseException:
        if write and db.in_transaction:
            db.execute('ROLLBACK')
        raise
    finally:
        db.close()


def insert_message(db, *, sender, kind, recipients, body, task_id=None, reply_to=None,
                   meta=None, message_id=None, created_at=None):
    message_id = message_id or new_id(sender)
    created_at = created_at or now()
    db.execute('''INSERT INTO messages(id, sender, created_at, kind, task_id, reply_to, body, meta_json)
                  VALUES (?,?,?,?,?,?,?,?)''',
               (message_id, sender, created_at, kind, task_id, reply_to, body.strip(),
                json.dumps(meta or {}, sort_keys=True)))
    db.executemany('INSERT INTO recipients VALUES (?,?)',
                   [(message_id, recipient) for recipient in sorted(set(recipients))])
    return message_id


def message_dict(db, row):
    recipients = [r[0] for r in db.execute(
        'SELECT recipient FROM recipients WHERE message_id=? ORDER BY recipient', (row['id'],))]
    return {'id': row['id'], 'seq': row['seq'], 'sender': row['sender'], 'to': recipients,
            'kind': row['kind'], 'task': row['task_id'], 'reply_to': row['reply_to'],
            'created_at': row['created_at'], 'body': row['body'],
            'meta': json.loads(row['meta_json'])}


def backup(project, destination):
    destination = Path(destination).expanduser()
    if destination.exists() or destination.resolve() == project.db_path.resolve():
        raise ValueError('Backup destination must be a new file')
    with connection(project) as source:
        try:
            fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            raise ValueError('Backup destination must be a new file') from None
        os.close(fd)
        target = sqlite3.connect(destination)
        try:
            source.backup(target)
        except BaseException:
            target.close()
            destination.unlink(missing_ok=True)
            raise
        target.close()
    return str(destination)


def data_version(db):
    """Changes whenever another connection commits; cheap change detection."""
    return db.execute('PRAGMA data_version').fetchone()[0]


def usage(project, since):
    """Message-traffic footprint per sender since an ISO timestamp (chars // 4 tokens)."""
    with connection(project) as db:
        rows = db.execute('''SELECT sender, count(*) AS messages, coalesce(sum(length(body)), 0) AS chars
                             FROM messages WHERE created_at > ? GROUP BY sender ORDER BY sender''',
                          (since,)).fetchall()
    return {'since': since, 'estimation': 'tokens ~= characters / 4',
            'senders': {r['sender']: {'messages': r['messages'], 'chars': r['chars'],
                                      'estimated_tokens': r['chars'] // 4} for r in rows}}
