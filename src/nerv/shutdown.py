"""Safe shutdown: ask every member to finish, record handoffs, then stop.

``request`` pauses ordinary wake-ups and asks each member (in its own session)
to wrap up and run ``nerv ready <id>``. Only that member can record its own
readiness. ``finish`` closes the console once everyone is ready, or at once
with ``force`` (which interrupts running turns first).
"""
import time
import uuid

from nerv import delivery, prompts, runtimes, store, tmux
from nerv.project import atomic_json, lock, read_json

PAUSED = ('draining', 'forcing', 'stopped')


def _path(project):
    return project.runtime_dir / 'shutdown.json'


def read_state(project):
    state = read_json(_path(project), None)
    return state if isinstance(state, dict) and state.get('phase') else None


def paused(project):
    state = read_state(project)
    return bool(state and state['phase'] in PAUSED)


def clear(project):
    """Called by ``nerv up``: a new console starts with ordinary delivery."""
    with lock(project, 'shutdown', wait=5):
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
    for member, binding in bindings.items():
        adapter = runtimes.get(binding.get('runtime') or project.members[member].runtime)
        prompt = prompts.shutdown(project, project.members[member], state['id'])
        try:
            delivery.attempt(project, member, lambda: adapter.deliver(
                project, project.members[member], binding, prompt))
            state['delivery'][member] = 'accepted'
        except (OSError, ValueError) as error:
            state['delivery'][member] = delivery.classify(error)
    with lock(project, 'shutdown', wait=5):
        current = read_state(project)
        if current and current['id'] == state['id']:
            current['delivery'] = state['delivery']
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


def finish(project, *, force=False):
    """Close the console. Without ``force`` every member must be ready first."""
    with lock(project, 'shutdown', wait=5):
        state = read_state(project) or {'id': 'SD-' + uuid.uuid4().hex[:8], 'members': [],
                                        'ready': {}, 'requested_at': store.now()}
        if not force and state.get('phase') == 'draining' and not all_ready(state):
            waiting = sorted(set(state['members']) - set(state['ready']))
            raise ValueError('Still waiting for: ' + ', '.join(waiting) + ' (use --force to stop now)')
        state['phase'] = 'forcing' if force else 'stopped'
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
    if tmux.available():
        # Grouped sessions opened for Ghostty tabs share the windows; close them too.
        for name in tmux.sessions():
            if name == session or name.startswith(session + '-'):
                tmux.kill_session(name)
        time.sleep(0.2)
    with lock(project, 'shutdown', wait=5):
        state['phase'] = 'stopped'
        state['stopped_at'] = store.now()
        state['interrupted'] = interrupted
        atomic_json(_path(project), state)
    return state
