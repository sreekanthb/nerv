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
