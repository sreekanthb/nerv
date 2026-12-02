"""Login checks before members start. Members that share an account (the
same CODEX_HOME, or the same Claude config) are checked and logged in once."""
import subprocess

from nerv import runtimes


def groups(project, members=None):
    """[(runtime, account, [member, ...])] in config order."""
    found = {}
    for member in members if members is not None else project.members.values():
        adapter = runtimes.get(member.runtime)
        if not hasattr(adapter, 'logged_in'):
            continue
        found.setdefault((member.runtime, adapter.account(member)), []).append(member)
    return [(runtime, account, group) for (runtime, account), group in found.items()]


def status(project, members=None):
    """{member_id: True|False|None}"""
    result = {}
    for runtime, _, group in groups(project, members):
        state = runtimes.get(runtime).logged_in(group[0])
        for member in group:
            result[member.id] = state
    return result


def _label(runtime, account, group):
    names = ', '.join(m.id for m in group)
    where = f' account {account}' if runtime == 'codex' else ''
    return f'{names} ({runtime}{where})'


def ensure(project, members=None, *, interactive, log=print, ask=input, run=subprocess.run):
    """Log in every logged-out account, one after another.

    Returns the ids of members that are still logged out, which `nerv up` skips.
    Without a terminal nothing is prompted; logged-out members are reported.
    """
    missing = set()
    pending = [(r, a, g) for r, a, g in groups(project, members)
               if runtimes.get(r).logged_in(g[0]) is False]
    for index, (runtime, account, group) in enumerate(pending, 1):
        label = _label(runtime, account, group)
        adapter = runtimes.get(runtime)
        if not interactive:
            log(f'{label}: logged out; run `nerv login` in a terminal')
            missing.update(m.id for m in group)
            continue
        answer = ask(f'[{index}/{len(pending)}] {label} is logged out. '
                     f'Log in now? [Y/n] ').strip().lower()
        if answer in ('n', 'no'):
            log(f'Skipping {label}.')
            missing.update(m.id for m in group)
            continue
        argv, env = adapter.login_command(group[0])
        try:
            run(argv, env=env, check=False)
        except (OSError, KeyboardInterrupt):
            log(f'Login for {label} was interrupted.')
        if adapter.logged_in(group[0]) is True:
            adapter.after_login(group[0])
            log(f'{label}: logged in.')
        else:
            log(f'{label}: still logged out; skipping.')
            missing.update(m.id for m in group)
    return missing
