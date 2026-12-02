import json

from nerv import board, hooks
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


def test_install_hooks_merges_existing_settings(project):
    path = project.root / '.claude' / 'settings.json'
    settings = json.loads(path.read_text())
    assert {'SessionStart', 'UserPromptSubmit', 'Stop'} <= set(settings['hooks'])
    settings['permissions'] = {'allow': ['Bash(ls)']}
    path.write_text(json.dumps(settings))
    assert claude.install_hooks(project, 'nerv') is False  # idempotent
    assert json.loads(path.read_text())['permissions'] == {'allow': ['Bash(ls)']}
