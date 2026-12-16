"""Claude Code hook handler (``nerv hook claude``).

nerv passes these hooks to each Claude member with ``claude --settings`` at
launch. They only act inside sessions nerv launched (NERV_MEMBER is set).
"""
import json
import os
import sys
import time

from nerv import board, delivery, prompts, shutdown
from nerv.project import lock
from nerv.runtimes import claude


def handle(project, payload, member_id=None):
    """Return the hook's JSON output (or None) for one Claude Code hook event."""
    member_id = member_id or os.environ.get('NERV_MEMBER')
    member = project.members.get(member_id or '')
    if member is None or member.runtime != 'claude':
        return None
    event = payload.get('hook_event_name')
    session = payload.get('session_id')
    if event == 'UserPromptSubmit':
        claude.record_state(project, member, 'busy', session)
        return None
    notes = board.notifications(project, member.id)
    if event == 'SessionStart':
        claude.record_state(project, member, 'idle', session)
        context = prompts.identity(project, member)
        if notes:
            context += f' You have {len(notes)} unread nerv item(s); check your inbox first.'
        return {'hookSpecificOutput': {'hookEventName': 'SessionStart', 'additionalContext': context}}
    if event == 'Stop':
        # Use the transport's lock order (delivery, then pending) so a persisted
        # stop cannot race with consuming held prompts or continuing the turn.
        with lock(project, 'delivery-' + member.id, wait=5):
            if (delivery.read(project, member.id).get('blocked')
                    or shutdown.held_delivery_paused(project)):
                claude.record_state(project, member, 'idle', session)
                return None
            reasons = claude.take_pending(project, member)
            quiet = delivery.quiet(notes, time.time(), project.delivery['ack_delay'],
                                   project.delivery['note_delay'])
            if any(n['id'] not in quiet for n in notes) and not payload.get('stop_hook_active'):
                reasons.append(prompts.wake(project, member, notes))
            if reasons:
                claude.record_state(project, member, 'busy', session)
                return {'decision': 'block', 'reason': '\n\n'.join(reasons)}
            claude.record_state(project, member, 'idle', session)
    return None


def main(project, runtime):
    if runtime != 'claude':
        raise ValueError('Only Claude Code hooks are supported')
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return 0
    if not isinstance(payload, dict):
        return 0
    output = handle(project, payload)
    if output is not None:
        print(json.dumps(output))
    return 0
