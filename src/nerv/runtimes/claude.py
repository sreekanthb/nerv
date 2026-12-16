"""Claude Code adapter.

Claude Code has no session daemon, so nerv runs each member's interactive
``claude`` in its own tmux window with a nerv-chosen ``--session-id``. nerv
passes its hooks with ``--settings`` at launch (nothing is written into the
repository), and the hooks report when a turn starts and stops:

* When the session is idle, nerv types the prompt into the pane.
* While a turn is running, nerv never types into the pane. The prompt is kept
  and the Stop hook hands it over before the turn ends, together with any
  unread board items. Nothing typed by nerv is dropped.
"""
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import time
import uuid

from nerv import delivery, prompts, tmux
from nerv.project import atomic_json, lock, nerv_command, read_json, tail_records

NAME = 'claude'
STARTUP_ON_LAUNCH = True
BUSY_STALE_SECONDS = 15 * 60
HOOK_EVENTS = ('SessionStart', 'UserPromptSubmit', 'Stop')


class SessionMissing(ValueError):
    """A bound session no longer exists or moved: never silently replaced."""


def check(member):
    problems = []
    if not shutil.which('claude'):
        problems.append('claude CLI not found on PATH (https://claude.com/claude-code)')
    if not tmux.available():
        problems.append('tmux is required to deliver messages to Claude Code sessions')
    return problems


def _env(member):
    return {**os.environ, **member.env}


def account(member):
    return _env(member).get('CLAUDE_CONFIG_DIR') or '~/.claude'


def logged_in(member):
    """True/False from `claude auth status`; None if it cannot tell."""
    try:
        result = subprocess.run(['claude', 'auth', 'status'], env=_env(member), capture_output=True,
                                text=True, stdin=subprocess.DEVNULL, timeout=20)
        return bool(json.loads(result.stdout)['loggedIn'])
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return None


def login_command(member):
    return ['claude', 'auth', 'login'], _env(member)


def after_login(member):
    pass


def transcript(project, member, session_id):
    """Claude Code stores a session under its working directory's slug."""
    config = Path(account(member)).expanduser()
    slug = re.sub(r'[^A-Za-z0-9]', '-', str(member.workdir(project)))
    return config / 'projects' / slug / (session_id + '.jsonl')


def _missing(member, thread, why):
    return SessionMissing(
        f'{member.id}: its Claude Code session {thread} {why}. nerv will not replace it silently. '
        f'Attach the right one with `nerv sessions attach {member.id} <session-id>`, or start '
        f'a new conversation with `nerv sessions forget {member.id}`.')


def attach(project, member, session_id):
    try:
        session_id = str(uuid.UUID(session_id))
    except (TypeError, ValueError):
        raise ValueError('A Claude Code session id is a UUID') from None
    if not transcript(project, member, session_id).exists():
        raise ValueError(f'Claude Code session {session_id} was not found for '
                         f'{member.workdir(project)} (sessions belong to the directory they ran in)')
    return {'runtime': NAME, 'thread': session_id, 'directory': str(member.workdir(project)),
            'started': True}


def provision(project, member, binding):
    workdir = str(member.workdir(project))
    if binding and binding.get('thread'):
        thread = binding['thread']
        if binding.get('directory', str(project.root)) != workdir:
            raise _missing(member, thread, f'ran in {binding.get("directory", project.root)}, not {workdir}')
        exists = transcript(project, member, thread).exists()
        if binding.get('started') and not exists:
            raise _missing(member, thread, 'has no transcript any more')
        # Not started yet (nerv chose the id but the session never ran): create it now.
        return dict(binding, directory=workdir, fresh=not exists)
    return {'runtime': NAME, 'thread': str(uuid.uuid4()), 'directory': workdir, 'fresh': True}


def settings(project, member):
    """Hook settings passed with --settings; written under the board's runtime state."""
    command = f'{nerv_command()} --root {shlex.quote(str(project.root))} hook claude'
    hooks = {event: [{'hooks': [{'type': 'command', 'command': command, 'timeout': 10}]}]
             for event in HOOK_EVENTS}
    path = project.runtime_dir / f'{member.id}.claude-settings.json'
    atomic_json(path, {'hooks': hooks})
    return path


def launch(project, member, binding, *, fresh):
    session_flag = '--session-id' if fresh else '--resume'
    argv = ['claude', session_flag, binding['thread'], '--settings', str(settings(project, member))]
    if not project.state_dir.is_relative_to(member.workdir(project)):
        argv += ['--add-dir', str(project.state_dir)]
    argv += [*member.args, prompts.startup(project, member, fresh=fresh)]
    binding['started'] = True
    return argv, {}


def state_path(project, member):
    return project.runtime_dir / (member.id + '.claude-state.json')


def pending_path(project, member):
    return project.runtime_dir / (member.id + '.claude-pending.json')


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


def keep(project, member, prompt):
    """Hold a prompt for the Stop hook (the session is busy)."""
    with lock(project, f'{member.id}-pending', wait=5):
        held = read_json(pending_path(project, member), []) or []
        if prompt not in held:
            held.append(prompt)
        atomic_json(pending_path(project, member), held[-10:])


def take_pending(project, member):
    with lock(project, f'{member.id}-pending', wait=5):
        held = read_json(pending_path(project, member), []) or []
        pending_path(project, member).unlink(missing_ok=True)
    return [p for p in held if isinstance(p, str)]


def pending(project, member):
    return read_json(pending_path(project, member), []) or []


def _window_alive(project, member):
    window = tmux.windows(project.session_name()).get(member.id)
    return window is not None and not window['dead']


def _send_pending(project, member, binding, prompt=None):
    # Keep the queue locked until the send succeeds. Failed sends leave it intact,
    # and a concurrent append cannot be removed with the batch we just delivered.
    with lock(project, f'{member.id}-pending', wait=5):
        held = read_json(pending_path(project, member), []) or []
        texts = [p for p in held if isinstance(p, str) and p != prompt]
        if prompt is not None:
            texts.append(prompt)
        if not texts:
            return False
        tmux.send_text(project.session_name(), member.id,
                       ' '.join(p.replace('\n', ' ') for p in texts))
        pending_path(project, member).unlink(missing_ok=True)
        record_state(project, member, 'busy', binding.get('thread'))
    return True


def deliver(project, member, binding, prompt):
    if not _window_alive(project, member):
        raise OSError('Claude Code window is not running; start it with `nerv up`')
    if _state(project, member) == 'busy':
        keep(project, member, prompt)  # handed over by the Stop hook when this turn ends
        return 'held'
    _send_pending(project, member, binding, prompt)


def flush(project, member, binding):
    """Type held prompts once the session is idle (the relay calls this each pass).

    Covers a turn that ended between `deliver` seeing it busy and holding the prompt."""
    if not pending(project, member) or _state(project, member) == 'busy':
        return False
    if not _window_alive(project, member):
        return False
    return delivery.attempt(project, member.id,
                            lambda: _send_pending(project, member, binding),
                            max_attempts=int(project.delivery['max_attempts']))


def inspect(project, member, binding):
    held = pending(project, member)
    if not _window_alive(project, member):
        return {'state': 'stopped', 'queued_ids': [], 'queue_supported': False,
                'pending_prompts': len(held)}
    state = _state(project, member)
    return {'state': 'active' if state == 'busy' else state,
            'queued_ids': [f'pending-{i}' for i in range(len(held))], 'queue_supported': True,
            'pending_prompts': len(held)}


def interrupt(project, member, binding):
    if _window_alive(project, member):
        tmux.send_keys(project.session_name(), member.id, 'Escape')
        record_state(project, member, 'idle', binding.get('thread'))
    return inspect(project, member, binding)


def context(project, member, binding):
    """How full the session's context is: ``{'tokens', 'window'}`` from the newest
    main-conversation reply in the transcript, or None when unknown. Claude Code does
    not record the model's window, so ``window`` is None."""
    try:
        records = tail_records(transcript(project, member, str(uuid.UUID(binding['thread']))),
                               size=2 * 1024 * 1024)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    for record in reversed(records):
        message = record.get('message')
        usage = message.get('usage') if isinstance(message, dict) else None
        if record.get('type') != 'assistant' or record.get('isSidechain') or not isinstance(usage, dict):
            continue
        parts = [usage.get(key, 0) for key in ('input_tokens', 'cache_read_input_tokens',
                                               'cache_creation_input_tokens')]
        if all(type(part) is int for part in parts) and sum(parts) > 0:
            return {'tokens': sum(parts), 'window': None}
    return None


def limited(project, member, binding):
    return None
