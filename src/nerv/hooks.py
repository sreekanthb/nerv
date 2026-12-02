"""Claude Code hook handler (``nerv hook claude``).

nerv passes these hooks to each Claude member with ``claude --settings`` at
launch. They only act inside sessions nerv launched (NERV_MEMBER is set).
"""
import json
import os
import sys

from nerv import board, prompts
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
        # Prompts nerv held while this turn ran (status or shutdown requests) are
        # handed over exactly once, so they never loop.
        reasons = claude.take_pending(project, member)
        if notes and not payload.get('stop_hook_active'):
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
