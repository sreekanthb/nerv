"""``nerv up``: one tmux session per project with a window per member, plus the
relay and the dashboard. Re-running ``up`` repairs what is missing and never
restarts a member session that is still running."""
import os
import shlex
import subprocess
import time
from urllib.request import urlopen

from nerv import delivery, prompts, relay, runtimes, shutdown, store, tmux
from nerv.project import nerv_command

SERVICE_WINDOWS = ('relay', 'dashboard')


def _nerv_argv(project, *args):
    return [*shlex.split(nerv_command()), '--root', str(project.root), *args]


def _member_env(project, member):
    env = {'NERV_MEMBER': member.id, 'NERV_ROOT': str(project.root)}
    env.update(member.env)
    return env


def check(project):
    """Setup problems that would stop ``nerv up``, by member."""
    problems = {}
    if not tmux.available():
        problems['tmux'] = ['tmux is required (brew install tmux / apt install tmux)']
    for member in project.members.values():
        found = runtimes.get(member.runtime).check(member)
        if found:
            problems[member.id] = found
    return problems


def _dashboard_ready(port, timeout=6):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urlopen(f'http://127.0.0.1:{port}/status.json', timeout=0.5) as response:
                return response.status == 200
        except OSError:
            time.sleep(0.1)
    return False


def up(project, *, port=8765, only=None, log=print):
    """Start or repair the console. Returns a summary per member."""
    problems = check(project)
    if 'tmux' in problems:
        raise ValueError(problems['tmux'][0])
    store.initialize(project)
    shutdown.clear(project)
    session = project.session_name()
    windows = tmux.windows(session) if tmux.has_session(session) else None
    dashboard = _nerv_argv(project, 'serve', '--port', str(port))
    relay_argv = _nerv_argv(project, 'relay')
    if windows is None:
        tmux.new_session(session, 'dashboard', dashboard, cwd=project.root)
        tmux.set_status(session, f'nerv · {project.name} · C-b w: members · C-b d: detach')
        windows = tmux.windows(session)
        log(f'Started tmux session {session}')
    elif 'dashboard' not in windows:
        tmux.new_window(session, 'dashboard', dashboard, cwd=project.root)
    elif windows['dashboard']['dead']:
        tmux.respawn(session, 'dashboard', dashboard, cwd=project.root)
    if not relay.status(project)['running']:
        if 'relay' in windows:
            tmux.respawn(session, 'relay', relay_argv, cwd=project.root)
        else:
            tmux.new_window(session, 'relay', relay_argv, cwd=project.root)
    summary = {}
    selected = [m for m in project.members.values() if not only or m.id in only]
    bindings = project.bindings()
    for member in selected:
        if member.id in problems:
            summary[member.id] = 'skipped: ' + '; '.join(problems[member.id])
            log(f'{member.id}: {summary[member.id]}')
            continue
        adapter = runtimes.get(member.runtime)
        delivery.change(project, member.id)  # an explicit start resumes stopped delivery
        window = windows.get(member.id)
        if window and not window['dead']:
            summary[member.id] = 'running'
            continue
        try:
            binding = adapter.provision(project, member, bindings.get(member.id))
        except (OSError, ValueError) as error:
            summary[member.id] = f'failed: {error}'
            log(f'{member.id}: could not prepare a {member.runtime} session ({error})')
            continue
        fresh = binding.pop('fresh', False)
        project.save_binding(member.id, binding)
        argv, env = adapter.launch(project, member, binding, fresh=fresh)
        env = {**env, **_member_env(project, member)}
        if window:
            tmux.respawn(session, member.id, argv, cwd=project.root, env=env)
        else:
            tmux.new_window(session, member.id, argv, cwd=project.root, env=env)
        if not adapter.STARTUP_ON_LAUNCH:
            try:
                adapter.deliver(project, member, binding, prompts.startup(project, member, fresh=False))
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                log(f'{member.id}: started, but the startup prompt was not queued ({type(error).__name__})')
        summary[member.id] = 'started (new session)' if fresh else 'started (resumed)'
    for member_id, state in summary.items():
        log(f'  {member_id:<16} {state}')
    if _dashboard_ready(port):
        log(f'Dashboard: http://127.0.0.1:{port}')
    else:
        log(f'Dashboard did not answer on port {port}; check the "dashboard" window '
            f'(another program may be using the port; try `nerv up --port <n>`)')
    return summary


def attach(project, *, terminal='tmux'):
    session = project.session_name()
    if not tmux.has_session(session):
        raise ValueError('No console is running for this project; start it with `nerv up`')
    if terminal == 'ghostty':
        open_ghostty(project)
        return
    if terminal == 'none':
        return
    operation = 'switch-client' if os.environ.get('TMUX') else 'attach-session'
    argv = [*tmux.base(), operation, '-t', '=' + session]
    os.execvp(argv[0], argv)


def _applescript_text(value):
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


def open_ghostty(project):
    """Open one Ghostty window with a tab per member (Ghostty 1.3+, macOS).

    Each tab attaches to its own grouped tmux session so tabs can show
    different members at the same time; closing a tab never stops an agent.
    """
    session = project.session_name()
    names = [m.id for m in project.members.values() if m.id in tmux.windows(session)]
    names += [w for w in SERVICE_WINDOWS if w in tmux.windows(session)]
    tabs = []
    for index, name in enumerate(names):
        view = f'{session}-{name}'
        command = (f'{shlex.join(tmux.base())} new-session -A -s {shlex.quote(view)} -t {shlex.quote(session)} '
                   f'\\; select-window -t {shlex.quote(name)}')
        create = ('set w to new window with configuration cfg' if index == 0
                  else 'new tab in w with configuration cfg')
        tabs.append(f'''    set cfg to new surface configuration
    set initial working directory of cfg to {_applescript_text(str(project.root))}
    set command of cfg to {_applescript_text(command)}
    {create}''')
    script = 'tell application "Ghostty"\n    activate\n' + '\n'.join(tabs) + '\nend tell\n'
    result = subprocess.run(['/usr/bin/osascript', '-'], input=script, text=True,
                            capture_output=True, timeout=30)
    if result.returncode != 0:
        raise ValueError('Ghostty could not open tabs (requires Ghostty 1.3+ with AppleScript '
                         'enabled): ' + result.stderr.strip()[:200])

