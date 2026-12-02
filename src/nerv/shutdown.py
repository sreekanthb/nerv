"""Safe shutdown: ask every member to finish, record handoffs, then stop.

``request`` pauses ordinary wake-ups and asks each member (in its own session)
to wrap up and run ``nerv ready <id>``. Only that member can record its own
readiness. ``finish`` closes the console once everyone is ready, or at once
with ``force`` (which interrupts running turns first).
"""
import socket
import time
import uuid

from nerv import delivery, prompts, runtimes, store, tmux
from nerv.project import atomic_json, lock, lock_held, read_json

PAUSED = ('draining', 'forcing', 'stopping', 'stop_failed', 'stopped')
ACTIVE = ('draining', 'forcing', 'stopping', 'stop_failed')


def _path(project):
    return project.runtime_dir / 'shutdown.json'


def read_state(project):
    state = read_json(_path(project), None)
    return state if isinstance(state, dict) and state.get('phase') else None


def paused(project):
    state = read_state(project)
    return bool(state and state['phase'] in PAUSED)


def held_delivery_paused(project):
    """A safe drain may still deliver its handoff prompt; closure must not wake agents."""
    state = read_state(project)
    return bool(state and state['phase'] in PAUSED and state['phase'] != 'draining')


def clear(project):
    """Called by ``nerv up``: a new console starts with ordinary delivery.

    An active drain is never cleared silently: it must be finished or cancelled."""
    with lock(project, 'shutdown', wait=5):
        state = read_state(project)
        if state and state['phase'] in ACTIVE:
            if state['phase'] == 'stop_failed':
                raise ValueError(f"Shutdown {state['id']} is in progress: cleanup failed. "
                                 'Retry `nerv down` before `nerv up`.')
            raise ValueError(f"Shutdown {state['id']} is in progress ({state['phase']}). Finish it with "
                             '`nerv down`, or cancel it with `nerv down --cancel`, before `nerv up`.')
        _path(project).unlink(missing_ok=True)


def request(project):
    with lock(project, 'shutdown', wait=5):
        state = read_state(project)
        if state and state['phase'] == 'draining':
            return state
        bindings = project.bindings()
        state = {'id': 'SD-' + uuid.uuid4().hex[:8], 'phase': 'draining', 'requested_at': store.now(),
                 'members': sorted(bindings), 'ready': {}, 'delivery': {}}
        atomic_json(_path(project), state)
    offline = {}
    windows = tmux.windows(project.session_name()) if tmux.available() else {}
    for member, binding in bindings.items():
        adapter = runtimes.get(binding.get('runtime') or project.members[member].runtime)
        window = windows.get(member)
        if window is None or window['dead']:
            # Nobody is there to answer; a runtime that keeps working without its
            # window (Codex) is still checked for activity before the console stops.
            state['delivery'][member] = 'not running'
            offline[member] = {'at': store.now(), 'note': 'session window was not running'}
            continue
        prompt = prompts.shutdown(project, project.members[member], state['id'])
        try:
            result = delivery.attempt(project, member, lambda: adapter.deliver(
                project, project.members[member], binding, prompt))
            # 'held': a busy Claude session gets it from its Stop hook when the turn ends.
            state['delivery'][member] = 'held until the current turn ends' if result == 'held' else 'accepted'
        except (OSError, ValueError) as error:
            state['delivery'][member] = delivery.classify(error)
    with lock(project, 'shutdown', wait=5):
        current = read_state(project)
        if current and current['id'] == state['id']:
            current['delivery'] = state['delivery']
            for member, info in offline.items():
                current['ready'].setdefault(member, info)
            atomic_json(_path(project), current)
            return current
    return state


def ready(project, member, request_id, note=''):
    member = project.identity(member)
    with lock(project, 'shutdown', wait=5):
        state = read_state(project)
        if not state or state['id'] != request_id or state['phase'] != 'draining':
            raise ValueError('That shutdown request is not active; nothing recorded')
        if member not in state['members']:
            raise ValueError(f'{member} is not part of shutdown {request_id}')
        state['ready'][member] = {'at': store.now(), 'note': (note or '').strip()[:300]}
        atomic_json(_path(project), state)
        return state


def cancel(project):
    with lock(project, 'shutdown', wait=5):
        state = read_state(project)
        if not state or state['phase'] not in ('draining', 'forcing'):
            raise ValueError('No shutdown in progress')
        state['phase'] = 'cancelled'
        state['cancelled_at'] = store.now()
        atomic_json(_path(project), state)
        return state


def all_ready(state):
    return bool(state) and set(state['members']) <= set(state['ready'])


def unsettled(project, state):
    """Members that said ready but whose session is still working or has queued input.

    A ready command can run in the middle of a turn; nerv only stops a session once
    the runtime itself reports it idle with an empty queue."""
    problems = {}
    bindings = project.bindings()
    for member in state.get('members', []):
        binding = bindings.get(member)
        if member not in project.members or not binding:
            continue
        adapter = runtimes.get(binding.get('runtime') or project.members[member].runtime)
        try:
            info = adapter.inspect(project, project.members[member], binding)
        except (OSError, ValueError) as error:
            problems[member] = 'status unavailable (' + type(error).__name__ + ')'
            continue
        if info.get('state') not in ('idle', 'stopped'):
            problems[member] = 'still ' + str(info.get('state'))
        elif info.get('queued_ids'):
            problems[member] = f"{len(info['queued_ids'])} queued input(s)"
    return problems


def verify_stopped(project, port=None, timeout=5):
    """Evidence that the console is gone: tmux sessions, relay lock, dashboard port."""
    session = project.session_name()
    deadline = time.monotonic() + timeout
    while True:
        left = []
        if tmux.available() and any(n == session or n.startswith(session + '-') for n in tmux.sessions()):
            left.append('tmux session')
        if lock_held(project, 'relay'):
            left.append('relay')
        if port:
            try:
                with socket.create_connection(('127.0.0.1', port), timeout=0.5):
                    left.append(f'dashboard on port {port}')
            except ConnectionRefusedError:
                pass
            except OSError as error:
                left.append(f'dashboard port {port} unverified ({type(error).__name__})')
        if not left or time.monotonic() >= deadline:
            return left
        time.sleep(0.2)


def finish(project, *, force=False):
    """Close the console. Without ``force`` every member must be ready first."""
    with lock(project, 'shutdown', wait=5):
        state = read_state(project) or {'id': 'SD-' + uuid.uuid4().hex[:8], 'members': [],
                                        'ready': {}, 'requested_at': store.now()}
        force = force or state.get('mode') == 'force'
        if not force and state.get('phase') in ('draining', 'stop_failed'):
            if not all_ready(state):
                waiting = sorted(set(state['members']) - set(state['ready']))
                raise ValueError('Still waiting for: ' + ', '.join(waiting) + ' (use --force to stop now)')
            busy = unsettled(project, state)
            if busy:
                raise ValueError('Ready, but not settled yet: ' + '; '.join(
                    f'{m} {why}' for m, why in sorted(busy.items())) + ' (use --force to stop now)')
        state['phase'] = 'forcing' if force else 'stopping'
        state['mode'] = 'force' if force else 'safe'
        atomic_json(_path(project), state)
    interrupted = {}
    if force:
        for member, binding in project.bindings().items():
            adapter = runtimes.get(binding.get('runtime') or project.members[member].runtime)
            try:
                interrupted[member] = adapter.interrupt(project, project.members[member], binding).get('state')
            except (OSError, ValueError) as error:
                interrupted[member] = 'failed: ' + type(error).__name__
    session = project.session_name()
    tabs = set()
    if tmux.available():
        from nerv import console as views  # console imports this module
        tabs = views.view_ttys(project)
        # Grouped sessions opened for Ghostty tabs share the windows; close them too.
        for name in tmux.sessions():
            if name == session or name.startswith(session + '-'):
                tmux.kill_session(name)
        time.sleep(0.2)
        views.close_ghostty_tabs(tabs)
    console = read_json(project.runtime_dir / 'console.json', {}) or {}
    left = verify_stopped(project, console.get('port'))
    with lock(project, 'shutdown', wait=5):
        if left:
            state['phase'] = 'stop_failed'
            state['stop_failed_at'] = store.now()
            state.pop('stopped_at', None)
        else:
            state['phase'] = 'stopped'
            state['stopped_at'] = store.now()
            state.pop('stop_failed_at', None)
        state['interrupted'] = interrupted
        state['still_running'] = left
        atomic_json(_path(project), state)
    if left:
        raise OSError('Console cleanup incomplete: ' + ', '.join(left) + '. Retry `nerv down`.')
    return state
