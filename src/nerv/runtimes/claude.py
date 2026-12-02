"""Claude Code adapter.

Claude Code has no session daemon, so nerv runs each member's interactive
``claude`` in its own tmux window with a nerv-chosen ``--session-id``. Claude
Code hooks (installed in ``.claude/settings.json`` by ``nerv init``) report
when a turn starts and stops:

* While a turn is running, nerv never types into the pane. Instead the Stop
  hook tells Claude about unread board items before it finishes the turn.
* When the session is idle, nerv types a short wake-up line into the pane.
"""
import json
from pathlib import Path
import shutil
import time
import uuid

from nerv import prompts, tmux
from nerv.project import atomic_json, read_json

NAME = 'claude'
STARTUP_ON_LAUNCH = True
BUSY_STALE_SECONDS = 15 * 60


def check(member):
    problems = []
    if not shutil.which('claude'):
        problems.append('claude CLI not found on PATH (https://claude.com/claude-code)')
    if not tmux.available():
        problems.append('tmux is required to deliver messages to Claude Code sessions')
    return problems


def transcript(project, session_id):
    slug = str(project.root).replace('/', '-').replace('.', '-')
    return Path.home() / '.claude' / 'projects' / slug / (session_id + '.jsonl')


def provision(project, member, binding):
    if binding and binding.get('thread'):
        try:
            uuid.UUID(binding['thread'])
            return dict(binding, fresh=not transcript(project, binding['thread']).exists())
        except ValueError:
            pass
    return {'runtime': NAME, 'thread': str(uuid.uuid4()), 'fresh': True}


def launch(project, member, binding, *, fresh):
    session_flag = '--session-id' if fresh else '--resume'
    argv = ['claude', session_flag, binding['thread'], *member.args,
            prompts.startup(project, member, fresh=fresh)]
    return argv, {}


def state_path(project, member):
    return project.runtime_dir / (member.id + '.claude-state.json')


def record_state(project, member, state, session_id=None):
    """Called from Claude Code hooks: 'busy' on prompt submit, 'idle' on stop."""
    atomic_json(state_path(project, member), {'state': state, 'at': time.time(),
                                              'session': session_id})


def _state(project, member):
    data = read_json(state_path(project, member), {}) or {}
    state = data.get('state')
    if state == 'busy' and time.time() - float(data.get('at', 0)) > BUSY_STALE_SECONDS:
        return 'unknown'  # a crashed turn must not block delivery forever
    return state or 'unknown'


def _window_alive(project, member):
    window = tmux.windows(project.session_name()).get(member.id)
    return window is not None and not window['dead']


def deliver(project, member, binding, prompt):
    if not _window_alive(project, member):
        raise OSError('Claude Code window is not running; start it with `nerv up`')
    if _state(project, member) == 'busy':
        # The Stop hook surfaces unread items when this turn ends.
        return
    tmux.send_text(project.session_name(), member.id, prompt.replace('\n', ' '))
    record_state(project, member, 'busy', binding.get('thread'))


def inspect(project, member, binding):
    if not _window_alive(project, member):
        return {'state': 'stopped', 'queued_ids': [], 'queue_supported': False}
    state = _state(project, member)
    return {'state': 'active' if state == 'busy' else state, 'queued_ids': [],
            'queue_supported': False}


def interrupt(project, member, binding):
    if _window_alive(project, member):
        tmux.send_keys(project.session_name(), member.id, 'Escape')
        record_state(project, member, 'idle', binding.get('thread'))
    return inspect(project, member, binding)


def limited(project, member, binding):
    return None


HOOK_EVENTS = ('SessionStart', 'UserPromptSubmit', 'Stop')


def install_hooks(project, command):
    """Merge nerv's hook entries into the project's .claude/settings.json.

    The hooks do nothing unless NERV_MEMBER is set, i.e. outside nerv-launched
    sessions, so they are safe to commit for the whole team.
    """
    path = project.root / '.claude' / 'settings.json'
    settings = read_json(path, {}) or {}
    if not isinstance(settings, dict):
        raise ValueError(f'{path} is not a JSON object')
    hooks = settings.setdefault('hooks', {})
    hook_command = f'{command} hook claude'
    changed = False
    for event in HOOK_EVENTS:
        entries = hooks.setdefault(event, [])
        present = any(hook.get('command', '').endswith(' hook claude')
                      for entry in entries if isinstance(entry, dict)
                      for hook in entry.get('hooks', []) if isinstance(hook, dict))
        if not present:
            entries.append({'hooks': [{'type': 'command', 'command': hook_command, 'timeout': 10}]})
            changed = True
    if changed:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(settings, indent=2) + '\n')
    return changed
