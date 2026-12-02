"""Messages between members: requests that need a receipt, and read-only events.

Two rules carry the whole protocol:

* A *request* (message, task, question, handoff, blocker, review) stays in the
  recipient's inbox until that recipient writes an ``ack`` replying to it.
* An *event* (ack, chat, note) needs no reply; the recipient marks it seen.

Only the recipient can ack or mark its own messages; nobody can answer for
another member. Delivery to a live session (see ``relay``) is never a receipt.
"""
import json

from nerv import store

REQUEST_KINDS = ('message', 'task', 'question', 'handoff', 'blocker', 'review')
EVENT_KINDS = ('ack', 'chat', 'note')
KINDS = REQUEST_KINDS + EVENT_KINDS
MAX_BODY_BYTES = 32 * 1024


def participant(project, value):
    """A member identity or the human operator ('user')."""
    name = (value or '').strip().lower()
    if name == 'user':
        return 'user'
    return project.identity(name)


def _body(body):
    if not isinstance(body, str) or not body.strip():
        raise ValueError('Message body must not be empty')
    if len(body.strip().encode('utf-8')) > MAX_BODY_BYTES:
        raise ValueError(f'Message body is limited to {MAX_BODY_BYTES} bytes')
    return body.strip()


def send(project, sender, to, body, *, kind='message', reply_to=None, task=None):
    sender = participant(project, sender)
    if kind not in KINDS or kind == 'ack':
        raise ValueError('Kind must be one of: ' + ', '.join(k for k in KINDS if k != 'ack'))
    recipients = project.recipients(to, sender)
    body = _body(body)
    with store.connection(project, write=True) as db:
        if reply_to is not None and db.execute(
                'SELECT 1 FROM messages WHERE id=?', (reply_to,)).fetchone() is None:
            raise ValueError('Unknown reply target: ' + reply_to)
        if task is not None and db.execute('SELECT 1 FROM tasks WHERE id=?', (task,)).fetchone() is None:
            raise ValueError('Unknown task: ' + task)
        return store.insert_message(db, sender=sender, kind=kind, recipients=recipients, body=body,
                                    task_id=task, reply_to=reply_to)


def _retired_offers(db, rows, member):
    """Task offers stop being work once the task changed, moved on, or was reassigned."""
    retired = set()
    for row in rows:
        if row['kind'] != 'task':
            continue
        event = json.loads(row['meta_json']).get('offer_event')
        if event is None:
            continue
        task = db.execute('SELECT status, assignee, offer_event, archived_at FROM tasks WHERE id=?',
                          (row['task_id'],)).fetchone()
        if (task is None or task['archived_at'] or task['status'] != 'ready'
                or task['offer_event'] != event
                or member not in [a.strip() for a in task['assignee'].split(',')]
                or db.execute('''SELECT 1 FROM task_deps d JOIN tasks t ON t.id = d.depends_on
                                 WHERE d.task_id = ? AND t.status <> 'done' ''',
                              (row['task_id'],)).fetchone()):
            retired.add(row['id'])
    return retired


def _inbox_rows(db, member):
    marks = ','.join('?' for _ in REQUEST_KINDS)
    rows = db.execute(f'''
        SELECT m.* FROM messages m
        JOIN recipients r ON r.message_id = m.id AND r.recipient = ?
        WHERE m.kind IN ({marks}) AND m.sender <> ?
          AND NOT EXISTS (SELECT 1 FROM messages a
                          WHERE a.kind = 'ack' AND a.sender = ? AND a.reply_to = m.id)
        ORDER BY m.seq''', (member, *REQUEST_KINDS, member, member)).fetchall()
    retired = _retired_offers(db, rows, member)
    return [row for row in rows if row['id'] not in retired]


def _event_rows(db, member):
    marks = ','.join('?' for _ in EVENT_KINDS)
    return db.execute(f'''
        SELECT m.* FROM messages m
        JOIN recipients r ON r.message_id = m.id AND r.recipient = ?
        LEFT JOIN seen s ON s.message_id = m.id AND s.member = ?
        WHERE m.kind IN ({marks}) AND m.sender <> ? AND s.message_id IS NULL
        ORDER BY m.seq''', (member, member, *EVENT_KINDS, member)).fetchall()


def inbox(project, member):
    """Requests addressed to ``member`` that it has not acknowledged."""
    member = participant(project, member)
    with store.connection(project) as db:
        return [store.message_dict(db, row) for row in _inbox_rows(db, member)]


def notifications(project, member):
    """Everything waiting for ``member``: pending requests, then unread events."""
    member = participant(project, member)
    with store.connection(project) as db:
        requests = [dict(store.message_dict(db, row), requires_ack=True)
                    for row in _inbox_rows(db, member)]
        events = [dict(store.message_dict(db, row), requires_ack=False)
                  for row in _event_rows(db, member)]
    return requests + events


def pending_ids(project, member):
    """IDs of all notifications for ``member``, ordered; used by the relay."""
    return [item['id'] for item in notifications(project, member)]


def ack(project, member, message_id, body='Received.'):
    """Record that ``member`` actually read a request; replies to its sender."""
    member = participant(project, member)
    body = _body(body)
    with store.connection(project, write=True) as db:
        target = next((row for row in _inbox_rows(db, member) if row['id'] == message_id), None)
        if target is None:
            raise ValueError('Message is not a pending request for ' + member + ': ' + message_id)
        return store.insert_message(db, sender=member, kind='ack', recipients=[target['sender']],
                                    body=body, task_id=target['task_id'], reply_to=message_id)


def mark_seen(project, member, ids):
    """Mark events (acks, chats, notes) read. Requests need an ack instead."""
    member = participant(project, member)
    ids = list(dict.fromkeys(ids))
    if not ids:
        return []
    with store.connection(project, write=True) as db:
        allowed = {row['id'] for row in _event_rows(db, member)}
        refused = [mid for mid in ids if mid not in allowed]
        if refused:
            raise ValueError('Only unread events addressed to you can be marked seen '
                             '(acknowledge requests with `ack`): ' + ', '.join(refused))
        stamp = store.now()
        db.executemany('INSERT OR IGNORE INTO seen VALUES (?,?,?)', [(member, mid, stamp) for mid in ids])
    return ids


def show(project, message_id):
    with store.connection(project) as db:
        row = db.execute('SELECT * FROM messages WHERE id=?', (message_id,)).fetchone()
        if row is None:
            raise ValueError('Unknown message: ' + message_id)
        message = store.message_dict(db, row)
        message['replies'] = [store.message_dict(db, r) for r in db.execute(
            'SELECT * FROM messages WHERE reply_to=? ORDER BY seq', (message_id,))]
        return message


def log(project, *, member=None, limit=50, after=None):
    """Recent messages, oldest first; optionally only those sent to or by ``member``."""
    if not 1 <= limit <= 1000:
        raise ValueError('limit must be between 1 and 1000')
    sql = 'SELECT DISTINCT m.* FROM messages m LEFT JOIN recipients r ON r.message_id = m.id WHERE 1=1'
    params = []
    if member:
        sql += ' AND (m.sender = ? OR r.recipient = ?)'
        params += [member, member]
    if after is not None:
        sql += ' AND m.seq > ?'
        params.append(after)
    sql += ' ORDER BY m.seq DESC LIMIT ?'
    params.append(limit)
    with store.connection(project) as db:
        return [store.message_dict(db, row) for row in reversed(db.execute(sql, params).fetchall())]


def report(project, member, state, *, task=None, note=''):
    """Record a member's self-reported status for the dashboard (not live presence)."""
    member = project.identity(member)
    if state not in ('available', 'busy', 'blocked', 'away'):
        raise ValueError('State must be available, busy, blocked or away')
    with store.connection(project, write=True) as db:
        if task is not None and db.execute('SELECT 1 FROM tasks WHERE id=?', (task,)).fetchone() is None:
            raise ValueError('Unknown task: ' + task)
        db.execute('''INSERT INTO member_status(member, state, task_id, note, updated_at)
                      VALUES (?,?,?,?,?) ON CONFLICT(member) DO UPDATE SET state=excluded.state,
                      task_id=excluded.task_id, note=excluded.note, updated_at=excluded.updated_at''',
                   (member, state, task, (note or '').strip()[:500], store.now()))


def statuses(project):
    with store.connection(project) as db:
        return {row['member']: dict(row) for row in db.execute('SELECT * FROM member_status')}
