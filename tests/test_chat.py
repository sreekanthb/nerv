import uuid

import pytest

from nerv import board, chat


def test_read_consumes_and_reply_marks_parent(project):
    sent = chat.send(project, 'user', ['builder'], 'How is it going?')
    assert board.notifications(project, 'builder')[0]['id'] == sent['id']
    reply = chat.reply(project, 'builder', sent['id'], 'Almost done')
    assert reply['to'] == ['user'] and reply['reply_to'] == sent['id']
    assert board.notifications(project, 'builder') == []
    assert [m['id'] for m in chat.read(project, 'user')] == [reply['id']]
    assert chat.read(project, 'user') == []


def test_client_id_makes_retries_idempotent(project):
    key = str(uuid.uuid4())
    first = chat.send(project, 'user', ['lead'], 'Hello', client_id=key)
    again = chat.send(project, 'user', ['lead'], 'Hello', client_id=key)
    assert first['id'] == again['id']
    with pytest.raises(ValueError, match='different content'):
        chat.send(project, 'user', ['lead'], 'Changed', client_id=key)


def test_reply_only_to_incoming(project):
    sent = chat.send(project, 'user', ['builder'], 'Hi')
    with pytest.raises(ValueError):
        chat.reply(project, 'reviewer', sent['id'], 'Not mine')


def test_history_cursor(project):
    a = chat.send(project, 'user', ['lead'], 'one')
    chat.send(project, 'user', ['lead'], 'two')
    page = chat.history(project, after=a['seq'])
    assert [m['body'] for m in page['messages']] == ['two']
    assert chat.history(project, after=page['cursor'])['messages'] == []


def test_limits(project):
    with pytest.raises(ValueError):
        chat.send(project, 'user', ['lead'], 'x' * 9000)
    with pytest.raises(ValueError):
        chat.read(project, 'lead', limit=0)


def test_history_by_day_pages_and_points_at_neighbouring_days(project):
    from nerv import store
    with store.connection(project, write=True) as db:
        for index, stamp in enumerate(['2026-01-01T23:00:00+00:00', '2026-01-02T00:30:00+00:00',
                                       '2026-01-02T10:00:00+00:00', '2026-01-02T22:00:00+00:00',
                                       '2026-01-04T09:00:00+00:00']):
            store.insert_message(db, sender='user', kind='chat', recipients=['lead'],
                                 body=f'chat {index}', created_at=stamp)
    # Jan 2 for a viewer at UTC+1: the day starts at 23:00 UTC on Jan 1.
    period = {'since': '2026-01-01T23:00:00.000Z', 'until': '2026-01-02T23:00:00.000Z'}
    page = chat.history(project, limit=2, **period)
    assert [m['body'] for m in page['messages']] == ['chat 0', 'chat 1']
    rest = chat.history(project, after=page['cursor'], limit=2, **period)
    assert [m['body'] for m in rest['messages']] == ['chat 2', 'chat 3']
    assert chat.history(project, after=rest['cursor'], **period)['messages'] == []
    assert page['earlier'] is None and page['later'] == '2026-01-04T09:00:00+00:00'
    assert page['latest'] == 5
    quiet_day = chat.history(project, since='2026-01-03T00:00:00+00:00', until='2026-01-04T00:00:00+00:00')
    assert quiet_day['messages'] == [] and quiet_day['earlier'] == '2026-01-02T22:00:00+00:00'
    with pytest.raises(ValueError):
        chat.history(project, since='2026-01-03T00:00:00')  # no time zone
