"""The relay: wake members whose sessions have unread board items.

One relay runs per project (guarded by a lock). It watches the board for
commits, and for each member with a bound session decides whether a wake-up
is due. A wake-up is a short prompt typed or queued into the member's own
session; it is *transport acceptance*, never a receipt. A notification stops
being pending only when the member acks it or marks it seen.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import os
import signal
import sqlite3
import subprocess
import threading
import time

from nerv import board, delivery, prompts, runtimes, shutdown, store
from nerv.project import atomic_json, lock, lock_held, read_json

HEALTH_FRESH_SECONDS = 20
RECHECK_SECONDS = 5


def _cache_path(project, member):
    return project.runtime_dir / (member + '.relay.json')


def _busy(adapter, project, member, binding):
    """True when the session is mid-turn or already has input waiting.

    A wake sent then would sit in the runtime's queue and run later as a stale
    turn, after the member has usually read its inbox on its own."""
    if not hasattr(adapter, 'inspect'):
        return False
    try:
        state = adapter.inspect(project, member, binding)
        return state.get('state') in ('active', 'queued') or bool(state.get('queued_ids'))
    except (OSError, ValueError, AttributeError):
        return False  # Unknown: let the ordinary send (and its error handling) decide.


def _age(note, now):
    try:
        return now - datetime.fromisoformat(note['created_at']).timestamp()
    except (KeyError, TypeError, ValueError):
        return float('inf')


def reconcile(project, member, binding, now, *, send=None):
    """Decide and perform at most one wake-up for one member. Returns a status dict."""
    adapter = runtimes.get(binding.get('runtime') or project.members[member].runtime)
    config = project.delivery
    with lock(project, 'notify-' + member, wait=5):
        if shutdown.held_delivery_paused(project):
            return {'member': member, 'transport': 'paused', 'pending': 0, 'states': {}}
        if send is None and hasattr(adapter, 'flush'):
            # Held prompts (status, shutdown) go out once the session is idle,
            # even while ordinary wake-ups are paused for a shutdown.
            try:
                adapter.flush(project, project.members[member], binding)
            except (OSError, ValueError):
                pass
        if shutdown.paused(project):
            return {'member': member, 'transport': 'paused', 'pending': 0, 'states': {}}
        cache = read_json(_cache_path(project, member), {}) or {}
        key = {'thread': binding.get('thread'), 'remote': binding.get('remote')}
        if not isinstance(cache.get('attempts'), dict) or cache.get('binding') != key:
            cache = {'binding': key, 'attempts': {}}
        notes = board.notifications(project, member)
        pending = {n['id'] for n in notes}
        attempts = {mid: a for mid, a in cache['attempts'].items() if mid in pending and isinstance(a, dict)}

        def decide(mid):
            try:
                return delivery.decide(attempts.get(mid), now, max_attempts=int(config['max_attempts']),
                                       receipt_timeout=config['receipt_timeout'],
                                       base_backoff=config['base_backoff'])
            except (ValueError, TypeError, KeyError):
                attempts.pop(mid, None)
                return delivery.decide(None, now)

        # An ack only reports that a request was read. It waits for the member's
        # next inbox read (or any other wake) instead of costing a turn of its own,
        # unless it is still unread after ack_delay.
        quiet = {n['id'] for n in notes if n.get('kind') == 'ack' and _age(n, now) < config['ack_delay']}

        def plan():
            return {mid: {'due': False, 'status': 'quiet'} if mid in quiet and mid not in attempts
                    else decide(mid) for mid in pending}

        decisions = plan()
        transport = cache.get('transport')
        stop = delivery.read(project, member).get('blocked')
        if stop:
            transport = stop
            decisions = {mid: {'due': False, 'status': 'blocked'} for mid in pending}
        due = sorted(mid for mid, d in decisions.items() if d['due'])
        waiting = any(d['status'] == 'awaiting_receipt' for d in decisions.values())
        if due and waiting:
            # One outstanding wake covers everything: the member reads its whole inbox.
            for mid in due:
                decisions[mid] = {'due': False, 'status': 'coalesced'}
            due = []
        if due and send is None and _busy(adapter, project, project.members[member], binding):
            # Wake only an idle session; the wake then lists what is unread right now.
            for mid in due:
                decisions[mid] = {'due': False, 'status': 'busy'}
            transport, due = 'busy', []
        if due:
            prompt = prompts.wake(project, project.members[member], notes)
            operation = send or (lambda: adapter.deliver(project, project.members[member], binding, prompt))
            try:
                delivery.attempt(project, member, operation,
                                 limited=adapter.limited(project, project.members[member], binding),
                                 max_attempts=int(config['max_attempts']))
                outcome = 'accepted'
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                outcome = delivery.classify(error)
            transport = outcome
            for mid in due:
                attempts[mid] = {'count': attempts.get(mid, {}).get('count', 0) + 1,
                                 'last_attempt_at': now, 'outcome': outcome}
            decisions = plan()
        cache.update(attempts=attempts, transport=transport, pending=len(pending),
                     states={mid: d['status'] for mid, d in decisions.items()},
                     checked_at=datetime.fromtimestamp(now, timezone.utc).isoformat())
        atomic_json(_cache_path(project, member), cache)
        return {'member': member, 'transport': transport, 'pending': len(pending),
                'states': cache['states']}


class Health:
    """Heartbeat file so the dashboard can tell a live relay from a dead one."""

    def __init__(self, project):
        self.path = project.runtime_dir / 'relay.health.json'
        self.state = {'pid': os.getpid(), 'started_at': store.now(), 'status': 'starting', 'members': {}}
        self.mutex = threading.Lock()
        self.stopping = threading.Event()

    def update(self, **facts):
        with self.mutex:
            self.state.update(facts)
            self.state['checked_at'] = store.now()
            atomic_json(self.path, self.state)

    def _beat(self):
        while not self.stopping.wait(2):
            try:
                self.update()
            except OSError:
                pass

    def __enter__(self):
        self.update()
        threading.Thread(target=self._beat, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.stopping.set()
        self.update(status='stopped')


def status(project):
    """Process evidence only: is a relay holding the lock with a fresh heartbeat?"""
    held = lock_held(project, 'relay')
    result = {'state': 'unverified' if held else 'stopped', 'running': held, 'members': {}}
    raw = read_json(project.runtime_dir / 'relay.health.json', None)
    if isinstance(raw, dict) and isinstance(raw.get('checked_at'), str):
        try:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(raw['checked_at'])).total_seconds()
        except ValueError:
            age = None
        fresh = age is not None and 0 <= age <= HEALTH_FRESH_SECONDS
        result.update(pid=raw.get('pid'), checked_at=raw['checked_at'], heartbeat_fresh=fresh,
                      started_at=raw.get('started_at'))
        if held and fresh:
            result['state'] = raw.get('status', 'listening')
        if isinstance(raw.get('members'), dict):
            result['members'] = raw['members']
    return result


def _print(text):
    stamp = datetime.now().astimezone().strftime('%H:%M:%S')
    print(f'[{stamp}] {text}', flush=True)


def run(project, *, once=False, interval=None, quiet=False):
    interval = interval or project.delivery['poll_interval']
    with lock(project, 'relay'), Health(project) as health:
        watcher = sqlite3.connect(project.db_path.resolve().as_uri() + '?mode=ro', uri=True)
        last_version, last_check, cursor = None, 0.0, None
        previous = {}
        pool = ThreadPoolExecutor(max_workers=max(1, len(project.members)))
        if not quiet:
            _print(f'relay started for {project.name} ({len(project.members)} members). Ctrl-C to stop.')
        try:
            while True:
                version = store.data_version(watcher)
                tick = time.time()
                if version != last_version or tick - last_check >= RECHECK_SECONDS:
                    last_version, last_check = version, tick
                    if not quiet:
                        recent = board.log(project, limit=50, after=cursor) if cursor is not None else []
                        if cursor is None:
                            latest = board.log(project, limit=1)
                            cursor = latest[-1]['seq'] if latest else 0
                        for message in recent:
                            cursor = message['seq']
                            target = ', '.join(message['to'])
                            _print(f"{message['sender']} -> {target} [{message['kind']}] "
                                              f"{message['body'].splitlines()[0][:160]}")
                    bindings = project.bindings()
                    jobs = {member: pool.submit(reconcile, project, member, binding, tick)
                            for member, binding in bindings.items() if member in project.members}
                    members = {}
                    for member, job in jobs.items():
                        try:
                            result = job.result()
                        except Exception as error:  # one broken member must not stop the others
                            result = {'member': member, 'transport': 'error', 'pending': None,
                                      'error': type(error).__name__}
                        counts = {}
                        for value in result.get('states', {}).values():
                            counts[value] = counts.get(value, 0) + 1
                        members[member] = {'transport': result.get('transport'),
                                           'pending': result.get('pending'), 'states': counts}
                        summary = (result.get('transport'), result.get('pending'))
                        if summary != previous.get(member) and not quiet:
                            _print(f"{member}: delivery={result.get('transport') or 'idle'} "
                                               f"pending={result.get('pending')}")
                        previous[member] = summary
                    degraded = any(m['transport'] in ('error', 'failed', *delivery.STOPS) for m in members.values())
                    health.update(status='degraded' if degraded else 'listening', members=members)
                if once:
                    return
                time.sleep(interval)
        finally:
            pool.shutdown(wait=True)
            watcher.close()


def main(project, **options):
    def stop(signum, frame):
        raise KeyboardInterrupt
    previous = signal.signal(signal.SIGTERM, stop)
    try:
        run(project, **options)
    except KeyboardInterrupt:
        pass
    finally:
        signal.signal(signal.SIGTERM, previous)

