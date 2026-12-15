import json

import pytest

from nerv import board, delivery, hooks
from nerv.project import atomic_json
from nerv.runtimes import claude


def test_hooks_are_silent_outside_nerv_sessions(project):
    assert hooks.handle(project, {'hook_event_name': 'Stop'}, member_id=None) is None
    assert hooks.handle(project, {'hook_event_name': 'Stop'}, member_id='builder') is None  # codex member


def test_session_start_adds_identity(project):
    board.send(project, 'user', 'lead', 'Plan the release')
    output = hooks.handle(project, {'hook_event_name': 'SessionStart', 'session_id': 's'}, 'lead')
    context = output['hookSpecificOutput']['additionalContext']
    assert '`lead`' in context and '1 unread' in context


def test_stop_blocks_once_while_items_are_unread(project):
    hooks.handle(project, {'hook_event_name': 'UserPromptSubmit'}, 'lead')
    assert claude._state(project, project.members['lead']) == 'busy'
    assert hooks.handle(project, {'hook_event_name': 'Stop'}, 'lead') is None
    assert claude._state(project, project.members['lead']) == 'idle'
    board.send(project, 'builder', 'lead', 'Need a decision')
    output = hooks.handle(project, {'hook_event_name': 'Stop', 'stop_hook_active': False}, 'lead')
    assert output['decision'] == 'block' and 'inbox' in output['reason']
    # Never loop: a stop that is already continuing from a block ends the turn.
    assert hooks.handle(project, {'hook_event_name': 'Stop', 'stop_hook_active': True}, 'lead') is None


def test_hooks_are_passed_at_launch_not_written_to_the_repo(project):
    member = project.members['lead']
    binding = claude.provision(project, member, None)
    argv, _ = claude.launch(project, member, binding, fresh=True)
    settings_file = argv[argv.index('--settings') + 1]
    hooks = json.loads(open(settings_file).read())['hooks']
    assert {'SessionStart', 'UserPromptSubmit', 'Stop'} == set(hooks)
    assert '--root' in hooks['Stop'][0]['hooks'][0]['command']
    assert not (project.root / '.claude').exists()


def test_prompt_sent_while_busy_is_held_and_handed_over_once(project, monkeypatch):
    member = project.members['lead']
    monkeypatch.setattr(claude, '_window_alive', lambda p, m: True)
    claude.record_state(project, member, 'busy')
    assert claude.deliver(project, member, {'thread': 'x'}, 'SHUTDOWN SD-1') == 'held'
    assert claude.inspect(project, member, {})['queued_ids']  # not settled while held
    first = hooks.handle(project, {'hook_event_name': 'Stop', 'stop_hook_active': True}, 'lead')
    assert first['decision'] == 'block' and 'SHUTDOWN SD-1' in first['reason']
    assert hooks.handle(project, {'hook_event_name': 'Stop', 'stop_hook_active': True}, 'lead') is None


def test_held_prompt_is_flushed_when_idle(project, monkeypatch):
    member = project.members['lead']
    typed = []
    monkeypatch.setattr(claude, '_window_alive', lambda p, m: True)
    monkeypatch.setattr(claude.tmux, 'send_text', lambda s, w, text: typed.append(text))
    claude.keep(project, member, 'status please')
    claude.record_state(project, member, 'idle')
    assert claude.flush(project, member, {'thread': 'x'}) is True
    assert typed == ['status please'] and claude.pending(project, member) == []


@pytest.mark.parametrize('operation', ['flush', 'deliver'])
def test_failed_terminal_send_keeps_held_prompts_for_retry(project, monkeypatch, operation):
    member = project.members['lead']
    binding = {'thread': 'x'}
    claude.keep(project, member, 'shutdown request')
    claude.record_state(project, member, 'idle')
    monkeypatch.setattr(claude, '_window_alive', lambda p, m: True)

    def broken(*args):
        raise OSError('tmux send failed')

    monkeypatch.setattr(claude.tmux, 'send_text', broken)
    args = (project, member, binding) + (('status request',) if operation == 'deliver' else ())
    with pytest.raises(OSError, match='tmux send failed'):
        getattr(claude, operation)(*args)
    assert claude.pending(project, member) == ['shutdown request']

    sent = []
    monkeypatch.setattr(claude.tmux, 'send_text', lambda s, w, text: sent.append(text))
    getattr(claude, operation)(*args)
    assert len(sent) == 1 and 'shutdown request' in sent[0]
    assert claude.pending(project, member) == []


@pytest.mark.parametrize('reason', delivery.STOPS)
def test_stop_hook_preserves_pending_work_until_explicit_resume(project, reason):
    member = project.members['lead']
    claude.keep(project, member, 'shutdown request')
    board.send(project, 'builder', member.id, 'More work')
    delivery.change(project, member.id, reason)
    payload = {'hook_event_name': 'Stop'}

    assert hooks.handle(project, payload, member.id) is None
    assert claude.pending(project, member) == ['shutdown request']
    assert len(board.inbox(project, member.id)) == 1

    delivery.change(project, member.id)
    output = hooks.handle(project, payload, member.id)
    assert output['decision'] == 'block' and 'shutdown request' in output['reason']


@pytest.mark.parametrize('phase', ['forcing', 'stopping', 'stop_failed', 'stopped'])
def test_stop_hook_does_not_restart_work_while_console_closes(project, phase):
    member = project.members['lead']
    claude.keep(project, member, 'held request')
    board.send(project, 'builder', member.id, 'More work')
    atomic_json(project.runtime_dir / 'shutdown.json', {'phase': phase})

    assert hooks.handle(project, {'hook_event_name': 'Stop'}, member.id) is None
    assert claude.pending(project, member) == ['held request']


def test_stop_does_not_continue_the_turn_for_a_fresh_ack(project):
    request_id = board.send(project, 'lead', 'builder', 'Please build it')
    board.ack(project, 'builder', request_id)
    assert hooks.handle(project, {'hook_event_name': 'Stop'}, 'lead') is None
    # Real work still blocks the stop, and that wake counts the ack too.
    board.send(project, 'builder', 'lead', 'Need a decision')
    output = hooks.handle(project, {'hook_event_name': 'Stop'}, 'lead')
    assert output['decision'] == 'block' and '1 unread event(s)' in output['reason']
