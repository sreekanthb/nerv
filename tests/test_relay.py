import pytest

from nerv import board, delivery, relay, shutdown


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
