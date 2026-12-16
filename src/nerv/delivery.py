"""Delivery scheduling and per-member stop rules.

``decide`` is a pure function: given one previous attempt it says whether a
wake-up is due. ``attempt`` wraps a transport call in a persistent budget:
quota and permission errors stop a member at once; connection failures stop it
after ``max_attempts`` consecutive tries. Stops survive restarts and are only
cleared by an explicit ``resume`` (``nerv up`` resumes every member it starts).
"""
from datetime import datetime, timezone
import math
import re
import subprocess

from nerv.project import atomic_json, lock, read_json

OUTCOMES = ('accepted', 'failed', 'permission_denied', 'usage_limit', 'connection_exhausted')
STOPS = ('permission_denied', 'usage_limit', 'connection_exhausted')


class DeliveryStopped(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def decide(attempt, now, *, max_attempts=2, receipt_timeout=60.0, base_backoff=5.0):
    """Return ``{'due', 'status', 'next_attempt_at'}`` for one pending notification.

    An accepted wake waits ``receipt_timeout`` for the member to actually read
    it; a failed one backs off exponentially. Once ``max_attempts`` is used an
    accepted wake becomes ``overdue`` and a failed one ``exhausted``.
    """
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1:
        raise ValueError('max_attempts must be a positive integer')
    if not math.isfinite(now):
        raise ValueError('now must be finite')
    if attempt is None:
        return {'due': True, 'status': 'ready', 'next_attempt_at': now}
    count, last, outcome = attempt['count'], attempt['last_attempt_at'], attempt['outcome']
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise ValueError('attempt count must be a positive integer')
    if not math.isfinite(last):
        raise ValueError('last_attempt_at must be finite')
    if outcome not in OUTCOMES:
        raise ValueError('unknown attempt outcome')
    if outcome in STOPS:
        return {'due': False, 'status': 'blocked', 'next_attempt_at': None}
    delay = receipt_timeout if outcome == 'accepted' else base_backoff * 2 ** (min(count, max_attempts) - 1)
    deadline = last + delay
    if now < deadline:
        return {'due': False, 'status': 'awaiting_receipt' if outcome == 'accepted' else 'backoff',
                'next_attempt_at': deadline}
    if count >= max_attempts:
        return {'due': False, 'status': 'overdue' if outcome == 'accepted' else 'exhausted',
                'next_attempt_at': None}
    return {'due': True, 'status': 'ready', 'next_attempt_at': deadline}


def quiet(notes, now, ack_delay, note_delay=0.0):
    """IDs of unread acks and notes young enough to wait for the next inbox read.

    An ack only reports that a request was read and a note asks for nothing, so
    neither costs a wake-up of its own unless it is still unread after its delay.
    Requests and chats always wake."""
    delays = {'ack': ack_delay, 'note': note_delay}
    found = set()
    for note in notes:
        ack_delay = delays.get(note.get('kind'))
        if not ack_delay:
            continue
        try:
            age = now - datetime.fromisoformat(note['created_at']).timestamp()
        except (KeyError, TypeError, ValueError):
            continue
        if age < ack_delay:
            found.add(note['id'])
    return found


def classify(error):
    """Map a transport error to an outcome without storing its text."""
    if isinstance(error, DeliveryStopped):
        return error.reason
    if isinstance(error, subprocess.CalledProcessError):
        text = ' '.join(str(x or '') for x in (error.stderr, error.stdout))
    else:
        text = str(error)
    squashed = re.sub(r'[^a-z0-9]', '', text.lower())
    if any(code in squashed for code in ('usagelimitexceeded', 'ratelimitexceeded', 'insufficientquota',
                                         'tokenlimitexceeded', 'creditbalancetoolow')) or re.search(
            r'(?:hit|reached|exceeded|out of|exhausted).{0,40}(?:usage limit|token limit|quota|credits)|'
            r'(?:usage limit|token limit|quota|credits).{0,40}(?:reached|exceeded|exhausted)', text, re.I):
        return 'usage_limit'
    if 'operation not permitted' in text.lower() or 'permission denied' in text.lower():
        return 'permission_denied'
    return 'failed'


def _path(project, member):
    project.member(member)
    return project.runtime_dir / (member + '.delivery.json')


def read(project, member):
    state = read_json(_path(project, member), {})
    if (not isinstance(state, dict) or type(state.get('failures', 0)) is not int
            or state.get('failures', 0) < 0 or state.get('blocked') not in (None, *STOPS)):
        raise ValueError(f'Invalid delivery state for {member}; inspect {_path(project, member)}')
    return state


def change(project, member, reason=None):
    """Explicitly stop (``reason``) or resume (``None``) automatic delivery."""
    if reason is not None and reason not in STOPS:
        raise ValueError('Unknown stop reason')
    with lock(project, 'delivery-' + member, wait=5):
        state = read(project, member)
        stamp = datetime.now(timezone.utc).isoformat()
        state.update(failures=0, blocked=reason, updated_at=stamp)
        if reason is None:
            state['ignore_errors_before'] = stamp
            # Forget failed attempts so resumed delivery starts promptly.
            cache_path = project.runtime_dir / (member + '.relay.json')
            cache = read_json(cache_path, None)
            if isinstance(cache, dict) and isinstance(cache.get('attempts'), dict):
                cache['attempts'] = {mid: a for mid, a in cache['attempts'].items()
                                     if isinstance(a, dict) and a.get('outcome') == 'accepted'}
                cache['transport'] = None
                atomic_json(cache_path, cache)
        atomic_json(_path(project, member), state)
    return state


def attempt(project, member, operation, *, limited=None, max_attempts=2):
    """Run one transport call inside the member's persistent failure budget.

    ``limited(after)`` optionally inspects the runtime for a quota error that
    happened after ``after``; a hit stops delivery before calling the runtime.
    """
    with lock(project, 'delivery-' + member, wait=5):
        state = read(project, member)
        if state.get('blocked'):
            raise DeliveryStopped(state['blocked'])
        if limited is not None and limited(state.get('ignore_errors_before')):
            state['blocked'] = 'usage_limit'
            atomic_json(_path(project, member), state)
            raise DeliveryStopped('usage_limit')
        if state.get('failures', 0) >= max_attempts:
            state['blocked'] = 'connection_exhausted'
            atomic_json(_path(project, member), state)
            raise DeliveryStopped('connection_exhausted')
        # Reserve the attempt first so a crash mid-call cannot reset the budget.
        state.update(failures=state.get('failures', 0) + 1,
                     updated_at=datetime.now(timezone.utc).isoformat())
        atomic_json(_path(project, member), state)
        try:
            result = operation()
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            reason = classify(error)
            if reason in ('usage_limit', 'permission_denied'):
                state['blocked'] = reason
            elif state['failures'] >= max_attempts:
                state['blocked'] = 'connection_exhausted'
            atomic_json(_path(project, member), state)
            raise
        state.update(failures=0, blocked=None)
        atomic_json(_path(project, member), state)
        return result
