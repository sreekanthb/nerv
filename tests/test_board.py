import sqlite3

import pytest

from nerv import board, store


def test_request_waits_until_recipient_acks(project):
    mid = board.send(project, 'lead', 'builder', 'Please build the parser')
    inbox = board.inbox(project, 'builder')
    assert [m['id'] for m in inbox] == [mid]
    assert board.inbox(project, 'reviewer') == []
    ack = board.ack(project, 'builder', mid, 'On it')
    assert board.inbox(project, 'builder') == []
    # The ack is an unread event for the original sender.
    events = board.notifications(project, 'lead')
    assert [(e['id'], e['requires_ack']) for e in events] == [(ack, False)]
    board.mark_seen(project, 'lead', [ack])
    assert board.notifications(project, 'lead') == []


def test_only_the_recipient_can_ack(project):
    mid = board.send(project, 'lead', 'builder', 'Hi')
    with pytest.raises(ValueError, match='not a pending request'):
        board.ack(project, 'reviewer', mid)


def test_requests_cannot_be_marked_seen(project):
    mid = board.send(project, 'lead', 'builder', 'Hi')
    with pytest.raises(ValueError, match='Only unread events'):
        board.mark_seen(project, 'builder', [mid])


def test_send_all_reaches_everyone_but_sender(project):
    board.send(project, 'lead', 'all', 'Standup in 5')
    assert len(board.inbox(project, 'builder')) == 1
    assert len(board.inbox(project, 'reviewer')) == 1
    assert board.inbox(project, 'lead') == []


def test_user_can_send_and_receive(project):
    mid = board.send(project, 'user', 'lead', 'Ship it')
    assert board.inbox(project, 'lead')[0]['sender'] == 'user'
    board.ack(project, 'lead', mid, 'Will do')
    assert board.notifications(project, 'user')[0]['kind'] == 'ack'


def test_notes_are_events(project):
    board.send(project, 'builder', 'lead', 'FYI', kind='note')
    notes = board.notifications(project, 'lead')
    assert notes[0]['requires_ack'] is False


def test_validation(project):
    with pytest.raises(ValueError):
        board.send(project, 'lead', 'builder', '   ')
    with pytest.raises(ValueError):
        board.send(project, 'lead', 'builder', 'x', kind='ack')
    with pytest.raises(ValueError):
        board.send(project, 'ghost', 'builder', 'x')
    with pytest.raises(ValueError, match='Unknown reply target'):
        board.send(project, 'lead', 'builder', 'x', reply_to='NOPE')


def test_history_is_append_only(project):
    board.send(project, 'lead', 'builder', 'Hi')
    with store.connection(project, write=True) as db:
        with pytest.raises(sqlite3.DatabaseError, match='append-only'):
            db.execute("UPDATE messages SET body='forged'")
    with store.connection(project, write=True) as db:
        with pytest.raises(sqlite3.DatabaseError, match='append-only'):
            db.execute('DELETE FROM messages')


def test_show_and_log(project):
    mid = board.send(project, 'lead', 'builder', 'Question?', kind='question')
    board.ack(project, 'builder', mid, 'Answer.')
    shown = board.show(project, mid)
    assert shown['replies'][0]['body'] == 'Answer.'
    assert [m['kind'] for m in board.log(project)] == ['question', 'ack']
    assert len(board.log(project, member='reviewer')) == 0


def test_report_status(project):
    board.report(project, 'builder', 'busy', note='parser')
    assert board.statuses(project)['builder']['state'] == 'busy'
    with pytest.raises(ValueError):
        board.report(project, 'builder', 'sleeping')
