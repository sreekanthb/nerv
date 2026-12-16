import time

import pytest

from nerv import board, delivery, relay, shutdown
from nerv.project import atomic_json
from nerv.runtimes import claude


@pytest.fixture
def bound(project):
    project.save_binding('builder', {'runtime': 'codex', 'thread': '00000000-0000-4000-8000-000000000001',
                                     'remote': 'unix:///tmp/none.sock'})
    return project


class Recorder:
    def __init__(self, error=None):
        self.calls, self.error = 0, error

    def __call__(self):
        self.calls += 1
        if self.error:
            raise self.error


def test_nothing_pending_means_no_wake(bound):
    send = Recorder()
    result = relay.reconcile(bound, 'builder', bound.bindings()['builder'], 1000, send=send)
    assert send.calls == 0 and result['pending'] == 0


def test_wake_once_then_wait_for_receipt(bound):
    binding = bound.bindings()['builder']
    board.send(bound, 'lead', 'builder', 'Build it')
    send = Recorder()
    first = relay.reconcile(bound, 'builder', binding, 1000, send=send)
    assert send.calls == 1 and first['transport'] == 'accepted'
    # A second message while the first wake is unanswered is coalesced, not re-sent.
    board.send(bound, 'reviewer', 'builder', 'Also this')
    second = relay.reconcile(bound, 'builder', binding, 1010, send=send)
    assert send.calls == 1
    assert sorted(second['states'].values()) == ['awaiting_receipt', 'coalesced']
    # After the receipt timeout both are due again: one wake covers them.
    relay.reconcile(bound, 'builder', binding, 1061, send=send)
    assert send.calls == 2
    # The first message has used both attempts; the second still has one retry.
    middle = relay.reconcile(bound, 'builder', binding, 1200, send=send)
    assert send.calls == 3 and 'overdue' in middle['states'].values()
    final = relay.reconcile(bound, 'builder', binding, 1400, send=send)
    assert send.calls == 3 and set(final['states'].values()) == {'overdue'}


def test_ack_clears_pending(bound):
    binding = bound.bindings()['builder']
    mid = board.send(bound, 'lead', 'builder', 'Build it')
    relay.reconcile(bound, 'builder', binding, 1000, send=Recorder())
    board.ack(bound, 'builder', mid)
    assert relay.reconcile(bound, 'builder', binding, 1001, send=Recorder())['pending'] == 0


def test_failures_stop_delivery_until_resumed(bound):
    binding = bound.bindings()['builder']
    board.send(bound, 'lead', 'builder', 'Build it')
    send = Recorder(OSError('connection refused'))
    relay.reconcile(bound, 'builder', binding, 1000, send=send)
    relay.reconcile(bound, 'builder', binding, 1010, send=send)
    result = relay.reconcile(bound, 'builder', binding, 2000, send=send)
    assert send.calls == 2
    assert result['transport'] == 'connection_exhausted'
    delivery.change(bound, 'builder')
    ok = Recorder()
    assert relay.reconcile(bound, 'builder', binding, 3000, send=ok)['transport'] == 'accepted'
    assert ok.calls == 1


def test_shutdown_pauses_ordinary_wakes(bound):
    board.send(bound, 'lead', 'builder', 'Build it')
    shutdown_state = {'id': 'SD-1', 'phase': 'draining', 'members': ['builder'], 'ready': {}}
    from nerv.project import atomic_json
    atomic_json(bound.runtime_dir / 'shutdown.json', shutdown_state)
    send = Recorder()
    result = relay.reconcile(bound, 'builder', bound.bindings()['builder'], 1000, send=send)
    assert send.calls == 0 and result['transport'] == 'paused'
    shutdown.ready(bound, 'builder', 'SD-1')
    assert shutdown.all_ready(shutdown.read_state(bound))


def test_run_once_writes_health(bound):
    relay.run(bound, once=True, quiet=True)
    health = relay.status(bound)
    assert health['checked_at'] and health['running'] is False


@pytest.mark.parametrize('reason', delivery.STOPS)
def test_held_prompts_wait_until_member_is_resumed(project, monkeypatch, reason):
    member = project.members['lead']
    binding = {'runtime': 'claude', 'thread': 'x'}
    claude.keep(project, member, 'shutdown request')
    claude.record_state(project, member, 'idle')
    delivery.change(project, member.id, reason)
    sent = []
    monkeypatch.setattr(claude, '_window_alive', lambda p, m: True)
    monkeypatch.setattr(claude.tmux, 'send_text', lambda s, w, text: sent.append(text))

    relay.reconcile(project, member.id, binding, 1000)
    assert sent == [] and claude.pending(project, member) == ['shutdown request']
    assert delivery.read(project, member.id)['blocked'] == reason

    delivery.change(project, member.id)
    relay.reconcile(project, member.id, binding, 1001)
    assert sent == ['shutdown request'] and claude.pending(project, member) == []


def test_held_send_failures_use_the_persistent_retry_budget(project, monkeypatch):
    member = project.members['lead']
    binding = {'runtime': 'claude', 'thread': 'x'}
    claude.keep(project, member, 'shutdown request')
    claude.record_state(project, member, 'idle')
    monkeypatch.setattr(claude, '_window_alive', lambda p, m: True)
    attempts = []

    def broken(*args):
        attempts.append(1)
        raise OSError('connection refused')

    monkeypatch.setattr(claude.tmux, 'send_text', broken)
    for tick in (1000, 1010, 1020):
        relay.reconcile(project, member.id, binding, tick)
    assert len(attempts) == 2
    assert delivery.read(project, member.id)['blocked'] == 'connection_exhausted'
    assert claude.pending(project, member) == ['shutdown request']


@pytest.mark.parametrize('phase', ['forcing', 'stopping', 'stop_failed', 'stopped'])
def test_closing_console_does_not_flush_held_prompts(project, monkeypatch, phase):
    member = project.members['lead']
    binding = {'runtime': 'claude', 'thread': 'x'}
    claude.keep(project, member, 'held request')
    claude.record_state(project, member, 'idle')
    atomic_json(project.runtime_dir / 'shutdown.json', {'phase': phase})
    monkeypatch.setattr(claude, '_window_alive', lambda p, m: True)
    sent = []
    monkeypatch.setattr(claude.tmux, 'send_text', lambda s, w, text: sent.append(text))

    result = relay.reconcile(project, member.id, binding, 1000)
    assert result['transport'] == 'paused' and sent == []
    assert claude.pending(project, member) == ['held request']


def test_draining_console_can_deliver_held_shutdown_prompt(project, monkeypatch):
    member = project.members['lead']
    binding = {'runtime': 'claude', 'thread': 'x'}
    claude.keep(project, member, 'shutdown request')
    claude.record_state(project, member, 'idle')
    atomic_json(project.runtime_dir / 'shutdown.json', {'phase': 'draining'})
    monkeypatch.setattr(claude, '_window_alive', lambda p, m: True)
    sent = []
    monkeypatch.setattr(claude.tmux, 'send_text', lambda s, w, text: sent.append(text))

    relay.reconcile(project, member.id, binding, 1000)
    assert sent == ['shutdown request'] and claude.pending(project, member) == []



@pytest.fixture
def codex_session(bound, monkeypatch):
    """A fake Codex session: `state` is what inspect reports; `sent` collects wakes."""
    from nerv.runtimes import codex
    session = {'state': 'idle', 'sent': []}
    monkeypatch.setattr(codex, 'inspect', lambda p, m, b: {'state': session['state'], 'queued_ids': []})
    monkeypatch.setattr(codex, 'limited', lambda p, m, b: None)
    monkeypatch.setattr(codex, 'deliver', lambda p, m, b, prompt: session['sent'].append(prompt))
    return session


def test_busy_member_is_not_sent_a_wake_per_message(bound, codex_session):
    """A member in one long turn must not collect a queued wake per message."""
    binding = bound.bindings()['builder']
    codex_session['state'] = 'active'
    for i, now in enumerate((1000, 1010, 1100, 1200)):
        board.send(bound, 'reviewer', 'builder', f'Update {i}')
        result = relay.reconcile(bound, 'builder', binding, now)
        assert codex_session['sent'] == [] and result['transport'] == 'busy'
    # The member reads some of it mid-turn; the wake after the turn lists only the rest.
    for note in board.notifications(bound, 'builder')[:3]:
        board.ack(bound, 'builder', note['id'])
    codex_session['state'] = 'idle'
    relay.reconcile(bound, 'builder', binding, 1300)
    assert len(codex_session['sent']) == 1 and '1 request(s)' in codex_session['sent'][0]
    # Retries also wait while the member works on that wake.
    codex_session['state'] = 'active'
    relay.reconcile(bound, 'builder', binding, 1400)
    assert len(codex_session['sent']) == 1


def test_acks_wait_for_the_next_wake(bound, codex_session):
    binding = bound.bindings()['builder']
    request = board.send(bound, 'builder', 'lead', 'Please review')
    board.ack(bound, 'lead', request, 'Agreed.')
    now = time.time()
    result = relay.reconcile(bound, 'builder', binding, now)
    assert codex_session['sent'] == [] and list(result['states'].values()) == ['quiet']
    # Real work wakes the member, and that one wake covers the ack too.
    board.send(bound, 'lead', 'builder', 'Next task')
    relay.reconcile(bound, 'builder', binding, now + 1)
    assert len(codex_session['sent']) == 1
    assert '1 request(s) to acknowledge and 1 unread event(s)' in codex_session['sent'][0]


def test_notes_are_batched_but_chats_and_requests_wake_at_once(bound, codex_session):
    binding = bound.bindings()['builder']
    board.send(bound, 'lead', 'builder', 'FYI: docs moved', kind='note')
    board.send(bound, 'reviewer', 'builder', 'FYI: CI is green', kind='note')
    now = time.time()
    result = relay.reconcile(bound, 'builder', binding, now)
    assert codex_session['sent'] == [] and set(result['states'].values()) == {'quiet'}
    # Left unread, the batch costs one wake after the delay.
    relay.reconcile(bound, 'builder', binding, now + bound.delivery['note_delay'] + 5)
    assert len(codex_session['sent']) == 1 and '2 unread event(s)' in codex_session['sent'][0]
    for kind in ('chat', 'question'):
        for note in board.notifications(bound, 'builder'):
            if note['requires_ack']:
                board.ack(bound, 'builder', note['id'])
            else:
                board.mark_seen(bound, 'builder', [note['id']])
        codex_session['sent'].clear()
        board.send(bound, 'lead', 'builder', 'Now please', kind=kind)
        relay.reconcile(bound, 'builder', binding, now + 1000)
        assert len(codex_session['sent']) == 1, kind


def test_an_ack_left_unread_wakes_after_the_delay(bound, codex_session):
    binding = bound.bindings()['builder']
    board.ack(bound, 'lead', board.send(bound, 'builder', 'lead', 'Please review'))
    now = time.time()
    relay.reconcile(bound, 'builder', binding, now + bound.delivery['ack_delay'] - 5)
    assert codex_session['sent'] == []
    relay.reconcile(bound, 'builder', binding, now + bound.delivery['ack_delay'] + 5)
    assert len(codex_session['sent']) == 1
