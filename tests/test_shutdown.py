from contextlib import nullcontext
import socket
from urllib.error import HTTPError

import pytest

from nerv import console, shutdown, tmux
from nerv.project import atomic_json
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


def test_refresh_remembers_and_can_disable_lan(project, monkeypatch):
    monkeypatch.setattr(tmux, 'has_session', lambda session: True)
    monkeypatch.setattr(tmux, 'windows', lambda session: {'relay': {}, 'dashboard': {}})
    launches = {}
    monkeypatch.setattr(tmux, 'respawn', lambda session, window, argv, cwd: launches.update({window: argv}))
    monkeypatch.setattr(console, 'install_stop_key', lambda *args: None)
    monkeypatch.setattr(tmux, 'set_status', lambda *args: None)
    monkeypatch.setattr(console.relay, 'status', lambda project: {'running': True})
    monkeypatch.setattr(console, '_dashboard_ready', lambda port: True)
    atomic_json(project.runtime_dir / 'console.json', {'port': 8888})
    for option, enabled in [(None, False), (True, True), (None, True), (False, False), (None, False)]:
        result = console.refresh(project, lan=option)
        assert result['lan'] is enabled and result['port'] == 8888
        assert ('--lan' in launches['dashboard']) is enabled


def test_ghostty_reuses_tabs_attached_to_views(monkeypatch):
    attached = {'nerv-x-builder': {'/dev/ttys004'}, 'nerv-x-lead': set()}
    monkeypatch.setattr(console, '_view_ttys', lambda view: attached.get(view, set()))
    terminals = [('w1', 't1', '/dev/ttys000'), ('w1', 't2', '/dev/ttys004')]
    existing, missing = console.ghostty_plan(['lead', 'builder'], 'nerv-x', terminals)
    assert existing == {'builder': ('w1', 't2')} and missing == ['lead']


def test_failed_cleanup_does_not_mark_console_stopped(running, monkeypatch):
    project, _, _ = running
    state = shutdown.request(project)
    for member in state['members']:
        shutdown.ready(project, member, state['id'])
    left = ['relay']
    monkeypatch.setattr(shutdown, 'verify_stopped', lambda *args: list(left))

    with pytest.raises(OSError, match='relay'):
        shutdown.finish(project)
    failed = shutdown.read_state(project)
    assert failed['phase'] == 'stop_failed' and failed['still_running'] == ['relay']
    assert 'stopped_at' not in failed
    with pytest.raises(ValueError, match='in progress'):
        shutdown.clear(project)

    left.clear()
    done = shutdown.finish(project)
    assert done['id'] == state['id'] and done['phase'] == 'stopped'
    assert done['still_running'] == [] and done['stopped_at']


def test_shutdown_checks_listener_even_when_http_status_fails(project, monkeypatch):
    monkeypatch.setattr(tmux, 'available', lambda: False)
    monkeypatch.setattr(shutdown, 'lock_held', lambda *args: False)
    monkeypatch.setattr(socket, 'create_connection', lambda *args, **kwargs: nullcontext())

    def failed_status(*args, **kwargs):
        raise HTTPError('http://127.0.0.1:8765/status.json', 500, 'still listening', {}, None)

    monkeypatch.setattr(shutdown, 'urlopen', failed_status, raising=False)
    assert shutdown.verify_stopped(project, port=8765, timeout=0)


@pytest.mark.parametrize('error, closed', [
    (ConnectionRefusedError('closed'), True),
    (TimeoutError('probe timed out'), False),
    (PermissionError('probe denied'), False),
])
def test_port_probe_requires_evidence_of_closure(project, monkeypatch, error, closed):
    monkeypatch.setattr(tmux, 'available', lambda: False)
    monkeypatch.setattr(shutdown, 'lock_held', lambda *args: False)

    def failed_probe(*args, **kwargs):
        raise error

    monkeypatch.setattr(socket, 'create_connection', failed_probe)
    monkeypatch.setattr(shutdown, 'urlopen', failed_probe, raising=False)
    assert bool(shutdown.verify_stopped(project, port=8765, timeout=0)) is not closed


def test_down_closes_ghostty_tabs_after_tmux_stops(running, monkeypatch):
    project, _, _ = running
    events = []
    session = project.session_name()
    monkeypatch.setattr(tmux, 'sessions', lambda: [session, session + '-builder'])
    monkeypatch.setattr(console, 'view_ttys', lambda p: events.append('read ttys') or {'/dev/ttys9'})
    monkeypatch.setattr(tmux, 'kill_session', lambda name: events.append('kill ' + name))
    monkeypatch.setattr(console, 'close_ghostty_tabs', lambda ttys: events.append(('close', ttys)))
    monkeypatch.setattr(shutdown, 'verify_stopped', lambda *a: [])
    shutdown.finish(project, force=True)
    assert events == ['read ttys', 'kill ' + session, 'kill ' + session + '-builder',
                      ('close', {'/dev/ttys9'})]


@pytest.fixture
def tmux_server(monkeypatch):
    import shutil
    import uuid
    if not shutil.which('tmux'):
        pytest.skip('tmux is not installed')
    monkeypatch.setenv('NERV_TMUX_SOCKET', 'nerv-test-' + uuid.uuid4().hex[:8])
    yield
    tmux.run('kill-server', check=False)


def test_stop_key_is_bound_only_for_the_nerv_session(project, tmux_server):
    from nerv import console
    session = project.session_name()
    tmux.run('new-session', '-d', '-s', session, 'sleep 60')
    key = console.install_stop_key(project, session, log=lambda *_: None)
    assert key and key.endswith(' Q')
    stored = tmux.run('show-options', '-t', f'={session}:', '-v', '@nerv-down').stdout.strip()
    assert stored.endswith(f"--root {project.root} down --background")
    binding = tmux.run('list-keys', '-T', 'prefix', 'Q').stdout
    assert 'if-shell -F "#{@nerv-down}"' in binding and 'confirm-before' in binding
    assert '##{@nerv-down}' in binding  # confirm-before expands formats once
    assert console.install_stop_key(project, session, log=lambda *_: None) == key  # idempotent


def test_stop_key_never_replaces_a_users_binding(project, tmux_server):
    from nerv import console
    session = project.session_name()
    tmux.run('new-session', '-d', '-s', session, 'sleep 60')
    tmux.run('bind-key', '-T', 'prefix', 'Q', 'display-message', 'mine')
    notes = []
    assert console.install_stop_key(project, session, log=notes.append) is None
    assert 'mine' in tmux.run('list-keys', '-T', 'prefix', 'Q').stdout and notes


def test_down_background_detaches_once(project, monkeypatch, capsys):
    import os
    import subprocess
    from nerv import cli
    started = []

    class Process:
        pid = os.getpid()  # a live pid, so a second press sees it running

    def popen(argv, **options):
        started.append((argv, options))
        return Process()
    monkeypatch.setattr(subprocess, 'Popen', popen)
    assert cli.main(['--root', str(project.root), 'down', '--background']) == 0
    argv, options = started[0]
    assert argv[-3:] == ['down', '--wait', str(cli.BACKGROUND_WAIT)]
    assert options['start_new_session'] is True and options['stdin'] is subprocess.DEVNULL
    assert 'started in the background' in capsys.readouterr().out
    assert cli.main(['--root', str(project.root), 'down', '--background']) == 0
    assert len(started) == 1 and 'already running' in capsys.readouterr().out
