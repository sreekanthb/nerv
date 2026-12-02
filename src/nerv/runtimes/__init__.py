"""Runtime adapters. Each module exposes the same small interface:

``check(member)`` -> list of setup problems
``provision(project, member, binding)`` -> binding (creates the session if needed)
``launch(project, member, binding, fresh=...)`` -> (argv, env) for the member's terminal
``deliver(project, member, binding, prompt)`` -> raises on failure
``inspect(project, member, binding)`` -> {'state': idle|active|queued|stopped|unknown, ...}
``interrupt(project, member, binding)`` -> inspect() result afterwards
``limited(project, member, binding)`` -> optional quota check used before delivery
``STARTUP_ON_LAUNCH`` -> True if the startup prompt is part of the launch command
"""
from nerv.runtimes import claude, codex, opencode

ADAPTERS = {'codex': codex, 'claude': claude, 'opencode': opencode}


def get(name):
    try:
        return ADAPTERS[name]
    except KeyError:
        raise ValueError('Unknown runtime: ' + str(name)) from None

