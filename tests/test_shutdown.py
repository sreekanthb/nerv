import pytest

from nerv import console, shutdown, tmux
from nerv.runtimes import codex


@pytest.fixture
def running(project, monkeypatch):
    """builder and reviewer bound and shown as live tmux windows."""
    for member in ('builder', 'reviewer'):
        project.save_binding(member, {'runtime': 'codex', 'thread': f'0000000{member[0]}-0000-4000-8000-000000000001',
                                      'remote': 'unix:///x'})
    monkeypatch.setattr(tmux, 'available', lambda: True)
    monkeypatch.setattr(tmux, 'windows', lambda session: {
        'builder': {'dead': False}, 'reviewer': {'dead': False}})
    monkeypatch.setattr(tmux, 'sessions', lambda: [])
    monkeypatch.setattr(tmux, 'kill_session', lambda name: None)
    state = {'builder': 'idle', 'reviewer': 'idle'}
    sent = []
    monkeypatch.setattr(codex, 'deliver', lambda p, m, b, prompt: sent.append(m.id))
    monkeypatch.setattr(codex, 'inspect', lambda p, m, b: {'state': state[m.id], 'queued_ids': []})
    return project, state, sent


def test_up_refuses_to_clear_an_active_drain(running):
    project, _, _ = running
    shutdown.request(project)
    with pytest.raises(ValueError, match='nerv down --cancel'):
        shutdown.clear(project)
    shutdown.cancel(project)
    shutdown.clear(project)
    assert shutdown.read_state(project) is None


def test_members_without_a_window_count_as_ready(running, monkeypatch):
    project, _, sent = running
    monkeypatch.setattr(tmux, 'windows', lambda session: {'builder': {'dead': False}})
    state = shutdown.request(project)
    assert sent == ['builder']
    assert state['delivery']['reviewer'] == 'not running' and 'reviewer' in state['ready']


def test_ready_is_not_enough_while_the_session_still_works(running):
    project, live, _ = running
    state = shutdown.request(project)
    shutdown.ready(project, 'builder', state['id'])
    with pytest.raises(ValueError, match='Still waiting for: reviewer'):
        shutdown.finish(project)
    shutdown.ready(project, 'reviewer', state['id'])
    live['reviewer'] = 'active'
    with pytest.raises(ValueError, match='reviewer still active'):
        shutdown.finish(project)
    live['reviewer'] = 'idle'
    done = shutdown.finish(project)
    assert done['phase'] == 'stopped' and done['still_running'] == []


def test_refresh_is_refused_during_shutdown(running, monkeypatch):
    project, _, _ = running
    monkeypatch.setattr(tmux, 'has_session', lambda s: True)
    assert console.refresh(project, check_only=True)['windows'] == {'relay': 'create', 'dashboard': 'create'}
    shutdown.request(project)
    with pytest.raises(ValueError, match='refresh refused'):
        console.refresh(project, check_only=True)


def test_ghostty_reuses_tabs_attached_to_views(monkeypatch):
    attached = {'nerv-x-builder': {'/dev/ttys004'}, 'nerv-x-lead': set()}
    monkeypatch.setattr(console, '_view_ttys', lambda view: attached.get(view, set()))
    terminals = [('w1', 't1', '/dev/ttys000'), ('w1', 't2', '/dev/ttys004')]
    existing, missing = console.ghostty_plan(['lead', 'builder'], 'nerv-x', terminals)
    assert existing == {'builder': ('w1', 't2')} and missing == ['lead']
