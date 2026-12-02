import subprocess

import pytest

from nerv import delivery


def test_first_attempt_is_due():
    assert delivery.decide(None, 100)['due'] is True


def test_accepted_waits_for_receipt_then_retries_then_overdue():
    accepted = {'count': 1, 'last_attempt_at': 100, 'outcome': 'accepted'}
    assert delivery.decide(accepted, 120)['status'] == 'awaiting_receipt'
    assert delivery.decide(accepted, 161)['due'] is True
    assert delivery.decide(dict(accepted, count=2), 161)['status'] == 'overdue'


def test_failures_back_off_then_exhaust():
    failed = {'count': 1, 'last_attempt_at': 100, 'outcome': 'failed'}
    assert delivery.decide(failed, 102)['status'] == 'backoff'
    assert delivery.decide(failed, 106)['due'] is True
    assert delivery.decide(dict(failed, count=2), 200)['status'] == 'exhausted'


def test_stops_block():
    for outcome in delivery.STOPS:
        assert delivery.decide({'count': 1, 'last_attempt_at': 0, 'outcome': outcome}, 1e9)['status'] == 'blocked'


def test_invalid_attempts():
    with pytest.raises(ValueError):
        delivery.decide({'count': 0, 'last_attempt_at': 1, 'outcome': 'accepted'}, 2)
    with pytest.raises(ValueError):
        delivery.decide({'count': 1, 'last_attempt_at': 1, 'outcome': 'weird'}, 2)


@pytest.mark.parametrize('text, outcome', [
    ('Error: usage limit reached for this plan', 'usage_limit'),
    ('{"code": "insufficient_quota"}', 'usage_limit'),
    ('connect: Operation not permitted', 'permission_denied'),
    ('connection refused', 'failed'),
])
def test_classify(text, outcome):
    assert delivery.classify(ValueError(text)) == outcome
    assert delivery.classify(subprocess.CalledProcessError(1, 'x', stderr=text)) == outcome


def test_budget_stops_after_max_attempts(project):
    def broken():
        raise OSError('connection refused')
    for _ in range(2):
        with pytest.raises(OSError):
            delivery.attempt(project, 'builder', broken)
    assert delivery.read(project, 'builder')['blocked'] == 'connection_exhausted'
    with pytest.raises(delivery.DeliveryStopped):
        delivery.attempt(project, 'builder', lambda: None)
    delivery.change(project, 'builder')
    assert delivery.attempt(project, 'builder', lambda: 'ok') == 'ok'


def test_quota_stops_immediately_and_success_resets(project):
    assert delivery.attempt(project, 'builder', lambda: 1) == 1
    assert delivery.read(project, 'builder')['failures'] == 0

    def quota():
        raise ValueError('You have hit your usage limit')
    with pytest.raises(ValueError):
        delivery.attempt(project, 'builder', quota)
    assert delivery.read(project, 'builder')['blocked'] == 'usage_limit'


def test_limited_check_stops_before_calling(project):
    called = []
    with pytest.raises(delivery.DeliveryStopped):
        delivery.attempt(project, 'builder', lambda: called.append(1), limited=lambda after: True)
    assert called == []
