"""Lightweight chat between the user and members. Reading a chat needs no ack.

A reply consumes the chat it answers in the same transaction, so the reader's
receipt and its reply can never disagree.
"""
from datetime import datetime, timezone
import uuid

from nerv import board, store

MAX_TEXT_BYTES = 8192
MAX_PAGE = 100


def _text(text):
    if not isinstance(text, str) or not text.strip():
        raise ValueError('Chat text must not be empty')
    if len(text.strip().encode('utf-8')) > MAX_TEXT_BYTES:
        raise ValueError(f'Chat text is limited to {MAX_TEXT_BYTES} bytes')
    return text.strip()


def _limit(value):
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_PAGE:
        raise ValueError(f'Page size must be between 1 and {MAX_PAGE}')
    return value


def _incoming(db, member, message_id):
    row = db.execute('''SELECT m.* FROM messages m JOIN recipients r ON r.message_id = m.id
                        WHERE m.id = ? AND m.kind = 'chat' AND m.sender <> ? AND r.recipient = ?''',
                     (message_id, member, member)).fetchone()
    if row is None:
        raise ValueError('Not an incoming chat for ' + member + ': ' + message_id)
    return row


def send(project, sender, to, text, *, reply_to=None, client_id=None):
    """Commit one chat. ``client_id`` makes browser retries idempotent."""
    sender = board.participant(project, sender)
    recipients = project.recipients(to, sender)
    text = _text(text)
    try:
        key = uuid.uuid4() if client_id is None else uuid.UUID(str(client_id))
    except (ValueError, TypeError, AttributeError):
        raise ValueError('Invalid chat client id') from None
    message_id = f'{sender.upper()}-CHAT-{key.hex[:20]}'
    with store.connection(project, write=True) as db:
        previous = db.execute('SELECT * FROM messages WHERE id=?', (message_id,)).fetchone()
        if previous is not None:
            message = store.message_dict(db, previous)
            if (message['sender'], message['to'], message['body'], message['reply_to']) != (
                    sender, recipients, text, reply_to):
                raise ValueError('Chat client id was already used for different content')
            return message
        if reply_to is not None:
            parent = _incoming(db, sender, reply_to)
            if parent['sender'] not in recipients:
                raise ValueError('A chat reply must include the original sender')
        store.insert_message(db, sender=sender, kind='chat', recipients=recipients, body=text,
                             reply_to=reply_to, message_id=message_id)
        if reply_to is not None:
            db.execute('INSERT OR IGNORE INTO seen VALUES (?,?,?)', (sender, reply_to, store.now()))
        return store.message_dict(db, db.execute('SELECT * FROM messages WHERE id=?',
                                                 (message_id,)).fetchone())


def reply(project, sender, message_id, text, *, client_id=None):
    sender = board.participant(project, sender)
    with store.connection(project) as db:
        recipient = _incoming(db, sender, message_id)['sender']
    return send(project, sender, [recipient], text, reply_to=message_id, client_id=client_id)


def read(project, member, *, limit=MAX_PAGE):
    """Return and mark this reader's unread chats; writes no other message."""
    member = board.participant(project, member)
    limit = _limit(limit)
    with store.connection(project, write=True) as db:
        rows = db.execute('''SELECT m.* FROM messages m
                             JOIN recipients r ON r.message_id = m.id AND r.recipient = ?
                             LEFT JOIN seen s ON s.message_id = m.id AND s.member = ?
                             WHERE m.kind = 'chat' AND m.sender <> ? AND s.message_id IS NULL
                             ORDER BY m.seq LIMIT ?''', (member, member, member, limit)).fetchall()
        stamp = store.now()
        db.executemany('INSERT OR IGNORE INTO seen VALUES (?,?,?)',
                       [(member, row['id'], stamp) for row in rows])
        return [store.message_dict(db, row) for row in rows]


def _stamp(value, name):
    """Normalize an ISO timestamp with a zone to the board's UTC text form."""
    try:
        moment = datetime.fromisoformat(value)
        if moment.tzinfo is None:
            raise ValueError()
        return moment.astimezone(timezone.utc).isoformat(timespec='seconds')
    except (TypeError, ValueError):
        raise ValueError(f'{name} must be an ISO timestamp with a time zone') from None


def history(project, *, after=None, limit=MAX_PAGE, since=None, until=None):
    """Chat timeline with an incremental cursor (the last returned ``seq``).

    ``since``/``until`` (ISO timestamps, until exclusive) select one period, such as
    a day in the viewer's time zone; page through it with ``after``. The result then
    also carries ``latest`` (the newest chat's seq, a cursor for live updates) and
    ``earlier``/``later`` (when the nearest chat outside the period was sent)."""
    limit = _limit(limit)
    if after is not None and (isinstance(after, bool) or not isinstance(after, int) or after < 0):
        raise ValueError('Cursor must be a non-negative integer')
    ranged = since is not None or until is not None
    since = _stamp(since, 'since') if since is not None else None
    until = _stamp(until, 'until') if until is not None else None
    with store.connection(project) as db:
        extra = {}
        if ranged:
            # Read `latest` before the page: a chat committed in between is then
            # either in the page or after the cursor, never skipped.
            extra['latest'] = db.execute("SELECT coalesce(max(seq), 0) FROM messages WHERE kind='chat'"
                                         ).fetchone()[0]
            extra['earlier'] = extra['later'] = None
            if since is not None:
                row = db.execute("SELECT max(created_at) FROM messages WHERE kind='chat' AND created_at < ?",
                                 (since,)).fetchone()
                extra['earlier'] = row[0]
            if until is not None:
                row = db.execute("SELECT min(created_at) FROM messages WHERE kind='chat' AND created_at >= ?",
                                 (until,)).fetchone()
                extra['later'] = row[0]
            sql, params = "SELECT * FROM messages WHERE kind='chat' AND seq > ?", [after or 0]
            if since is not None:
                sql += ' AND created_at >= ?'
                params.append(since)
            if until is not None:
                sql += ' AND created_at < ?'
                params.append(until)
            rows = db.execute(sql + ' ORDER BY seq LIMIT ?', (*params, limit)).fetchall()
        elif after is None:
            rows = list(reversed(db.execute(
                "SELECT * FROM messages WHERE kind='chat' ORDER BY seq DESC LIMIT ?", (limit,)).fetchall()))
        else:
            rows = db.execute("SELECT * FROM messages WHERE kind='chat' AND seq > ? ORDER BY seq LIMIT ?",
                              (after, limit)).fetchall()
        messages = [store.message_dict(db, row) for row in rows]
    return {'messages': messages, 'cursor': messages[-1]['seq'] if messages else (after or 0), **extra}
