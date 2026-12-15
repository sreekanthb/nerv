"""``nerv up``: one tmux session per project with a window per member, plus the
relay and the dashboard. Re-running ``up`` repairs what is missing and never
restarts a member session that is still running."""
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time
from urllib.request import urlopen

from nerv import delivery, prompts, relay, runtimes, shutdown, store, tmux, web
from nerv.project import atomic_json, nerv_command, read_json

SERVICE_WINDOWS = ('relay', 'dashboard')
STOP_KEY = 'Q'
STOP_PROMPT = 'Stop the nerv team? Members finish and hand off first. (y/n)'
STOP_STARTED = ('Stopping: members are finishing and handing off. The console closes when '
                'all are ready; `nerv down --status` shows progress.')


def _nerv_argv(project, *args):
    return [*shlex.split(nerv_command()), '--root', str(project.root), *args]


def _member_env(project, member):
    env = {'NERV_MEMBER': member.id, 'NERV_ROOT': str(project.root)}
    env.update(member.env)
    return env


def install_stop_key(project, session, log=print):
    """Bind prefix + Q to a safe `nerv down` for this console. Returns the key as
    tmux names it (e.g. ``C-b Q``), or None if it could not be bound.

    tmux key bindings are server-wide, so the binding only acts in sessions that
    carry this project's stop command in ``@nerv-down``; elsewhere it shows a hint.
    The stop runs as a detached process (``down --background``), because the
    final step kills this tmux session and would otherwise kill itself.
    """
    argv = _nerv_argv(project, 'down', '--background')
    if argv[0] == 'nerv' and shutil.which('nerv'):
        argv[0] = shutil.which('nerv')  # the tmux server may have a shorter PATH
    tmux.run('set-option', '-t', f'={session}:', '@nerv-down', shlex.join(argv), check=False)
    current = tmux.run('list-keys', '-T', 'prefix', STOP_KEY, check=False)
    if current.returncode == 0 and current.stdout.strip() and '@nerv-down' not in current.stdout:
        log(f'tmux prefix + {STOP_KEY} is already bound to something else; stop the team with `nerv down`')
        return None
    # confirm-before expands formats in its template, hence ##{...}: run-shell
    # receives #{@nerv-down} and expands it itself, so the command is never reparsed.
    bound = tmux.run('bind-key', '-T', 'prefix', STOP_KEY, 'if-shell', '-F', '#{@nerv-down}',
                     f'confirm-before -p "{STOP_PROMPT}" '
                     f'"run-shell -b \\"##{{@nerv-down}}\\" ; display-message \\"{STOP_STARTED}\\""',
                     'display-message "Not a nerv console: prefix + Q stops a nerv team from its own session"',
                     check=False)
    if bound.returncode != 0:
        return None
    prefix = tmux.run('show-options', '-gv', 'prefix', check=False).stdout.strip() or 'C-b'
    return f'{prefix} {STOP_KEY}'


def _status_line(project, stop_key):
    prefix = stop_key.split()[0] if stop_key else 'C-b'
    parts = [f'nerv · {project.name}', f'{prefix} w: members', f'{prefix} d: detach']
    if stop_key:
        parts.append(f'{stop_key}: stop team')
    return ' · '.join(parts)


def check(project):
    """Setup problems that would stop ``nerv up``, by member."""
    problems = {}
    if not tmux.available():
        problems['tmux'] = ['tmux is required (brew install tmux / apt install tmux)']
    for member in project.members.values():
        found = list(runtimes.get(member.runtime).check(member))
        if not member.workdir(project).is_dir():
            found.append(f'working directory {member.workdir(project)} does not exist')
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


def _dashboard_argv(project, port, lan):
    argv = _nerv_argv(project, 'serve', '--port', str(port))
    if lan:
        argv.append('--lan')
    return argv


def up(project, *, port=8765, lan=None, only=None, skip=(), log=print):
    """Start or repair the console. Returns a summary per member."""
    problems = check(project)
    if 'tmux' in problems:
        raise ValueError(problems['tmux'][0])
    store.initialize(project)
    shutdown.clear(project)
    session = project.session_name()
    windows = tmux.windows(session) if tmux.has_session(session) else None
    saved = read_json(project.runtime_dir / 'console.json', {}) or {}
    was_lan = saved.get('lan') is True
    if lan is None:
        lan = was_lan
    if windows and 'dashboard' in windows and not windows['dashboard']['dead'] and saved.get('port'):
        port = saved['port']  # keep the dashboard that is already serving
    dashboard = _dashboard_argv(project, port, lan)
    relay_argv = _nerv_argv(project, 'relay')
    if windows is None:
        tmux.new_session(session, 'dashboard', dashboard, cwd=project.root)
        windows = tmux.windows(session)
        log(f'Started tmux session {session}')
    elif 'dashboard' not in windows:
        tmux.new_window(session, 'dashboard', dashboard, cwd=project.root)
    elif windows['dashboard']['dead'] or lan != was_lan:
        tmux.respawn(session, 'dashboard', dashboard, cwd=project.root)
    _ensure_relay(project, session, windows, relay_argv)
    stop_key = install_stop_key(project, session, log)
    tmux.set_status(session, _status_line(project, stop_key))
    atomic_json(project.runtime_dir / 'console.json', {'port': port, 'lan': lan, 'session': session,
                                                       'stop_key': stop_key})
    summary = {}
    selected = [m for m in project.members.values() if not only or m.id in only]
    bindings = project.bindings()
    for member in selected:
        if member.id in skip:
            summary[member.id] = 'skipped: not logged in'
            continue
        if member.id in problems:
            summary[member.id] = 'skipped: ' + '; '.join(problems[member.id])
            continue
        adapter = runtimes.get(member.runtime)
        delivery.change(project, member.id)  # an explicit start resumes stopped delivery
        window = windows.get(member.id)
        if window and not window['dead'] and bindings.get(member.id):
            # Already running: ask for a fresh, real status report on every launch.
            try:
                result = adapter.deliver(project, member, bindings[member.id],
                                         prompts.status_request(project, member))
                summary[member.id] = 'running; status requested' + (
                    ' (after its current turn)' if result == 'held' else '')
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                summary[member.id] = f'running; status request failed ({type(error).__name__})'
            continue
        try:
            binding = adapter.provision(project, member, bindings.get(member.id))
        except (OSError, ValueError) as error:
            summary[member.id] = f'not started: {error}'
            continue
        fresh = binding.pop('fresh', False)
        argv, env = adapter.launch(project, member, binding, fresh=fresh)
        project.save_binding(member.id, binding)
        env = {**env, **_member_env(project, member)}
        cwd = member.workdir(project)
        if window:
            tmux.respawn(session, member.id, argv, cwd=cwd, env=env)
        else:
            tmux.new_window(session, member.id, argv, cwd=cwd, env=env)
        if not adapter.STARTUP_ON_LAUNCH:
            try:
                adapter.deliver(project, member, binding, prompts.startup(project, member, fresh=False))
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                log(f'{member.id}: started, but the startup prompt was not queued ({type(error).__name__})')
        summary[member.id] = 'started (new session)' if fresh else 'started (resumed)'
    for member_id, state in summary.items():
        log(f'  {member_id:<16} {state}')
    if _dashboard_ready(port):
        log(f'Dashboard: {web.dashboard_urls(port, lan)}')
    else:
        log(f'Dashboard did not answer on port {port}; check the "dashboard" window '
            f'(another program may be using the port; try `nerv up --port <n>`)')
    return summary


def _ensure_relay(project, session, windows, relay_argv):
    if relay.status(project)['running']:
        return
    if 'relay' in windows:
        tmux.respawn(session, 'relay', relay_argv, cwd=project.root)
    else:
        tmux.new_window(session, 'relay', relay_argv, cwd=project.root)


def refresh(project, *, port=None, lan=None, check_only=False, log=print):
    """Restart only the relay and dashboard windows (e.g. after upgrading nerv).

    Agent windows, session bindings and per-member delivery stops are untouched."""
    state = shutdown.read_state(project)
    if state and state['phase'] in shutdown.ACTIVE:
        raise ValueError(f"Shutdown {state['id']} is in progress; refresh refused")
    session = project.session_name()
    if not tmux.has_session(session):
        raise ValueError('No console is running for this project; start it with `nerv up`')
    saved = read_json(project.runtime_dir / 'console.json', {}) or {}
    port = port or saved.get('port') or 8765
    if lan is None:
        lan = saved.get('lan') is True
    windows = tmux.windows(session)
    plan = {name: ('restart' if name in windows else 'create') for name in SERVICE_WINDOWS}
    if check_only:
        return {'session': session, 'port': port, 'lan': lan, 'windows': plan}
    dashboard = _dashboard_argv(project, port, lan)
    if 'dashboard' in windows:
        tmux.respawn(session, 'dashboard', dashboard, cwd=project.root)
    else:
        tmux.new_window(session, 'dashboard', dashboard, cwd=project.root)
    relay_argv = _nerv_argv(project, 'relay')
    if 'relay' in windows:
        tmux.respawn(session, 'relay', relay_argv, cwd=project.root)  # -k ends the old relay first
    else:
        tmux.new_window(session, 'relay', relay_argv, cwd=project.root)
    stop_key = install_stop_key(project, session, log)
    tmux.set_status(session, _status_line(project, stop_key))
    atomic_json(project.runtime_dir / 'console.json', {'port': port, 'lan': lan, 'session': session,
                                                       'stop_key': stop_key})
    deadline = time.monotonic() + 8
    while not relay.status(project)['running'] and time.monotonic() < deadline:
        time.sleep(0.1)
    result = {'session': session, 'port': port, 'lan': lan, 'windows': plan,
              'relay': relay.status(project)['running'], 'dashboard': _dashboard_ready(port)}
    if not (result['relay'] and result['dashboard']):
        raise ValueError('Refresh ran, but ' + ' and '.join(
            n for n in ('relay', 'dashboard') if not result[n]) + ' did not come back; '
            'check those tmux windows (agent windows were not touched)')
    return result


def attach(project, *, terminal='auto'):
    session = project.session_name()
    if not tmux.has_session(session):
        raise ValueError('No console is running for this project; start it with `nerv up`')
    if terminal == 'auto':
        terminal = default_terminal()
    if terminal == 'ghostty':
        return open_ghostty(project)
    if terminal == 'none':
        return
    stop_key = install_stop_key(project, session, log=lambda *_: None)  # e.g. after a tmux restart
    tmux.set_status(session, _status_line(project, stop_key))
    operation = 'switch-client' if os.environ.get('TMUX') else 'attach-session'
    argv = [*tmux.base(), operation, '-t', '=' + session]
    os.execvp(argv[0], argv)


def _applescript_text(value):
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


LIST_TERMINALS = """if application "Ghostty" is not running then return ""
tell application "Ghostty"
    set out to ""
    repeat with w in windows
        repeat with t in tabs of w
            repeat with x in terminals of t
                set out to out & (id of w) & (character id 9) & (id of t) & (character id 9) & (tty of x) & linefeed
            end repeat
        end repeat
    end repeat
    return out
end tell
"""


def _osascript(script):
    result = subprocess.run(['/usr/bin/osascript', '-'], input=script, text=True,
                            capture_output=True, timeout=30)
    if result.returncode != 0:
        raise ValueError('Ghostty scripting failed (requires Ghostty 1.3+ with AppleScript '
                         'enabled): ' + result.stderr.strip()[:200])
    return result.stdout


# tmux stays underneath but out of sight in Ghostty tabs: no status bar, no prefix
# key, mouse scrolling, and the tab title follows the member's window name.
HIDDEN_UI = (('status', 'off'), ('mouse', 'on'), ('prefix', 'None'), ('prefix2', 'None'),
             ('set-titles', 'on'), ('set-titles-string', '#W'))


def view_command(session, view, window):
    """Shell command for one Ghostty tab: attach a grouped view session with tmux hidden."""
    argv = [*tmux.base(absolute=True), 'new-session', '-A', '-s', view, '-t', session]
    for option, value in HIDDEN_UI:
        argv += [';', 'set-option', option, value]
    argv += [';', 'select-window', '-t', window]
    return shlex.join(argv)


def ghostty_available():
    """macOS with Ghostty installed, and not over SSH (tabs would open on the Mac's screen)."""
    if sys.platform != 'darwin' or os.environ.get('SSH_CONNECTION'):
        return False
    return any(Path(base, 'Ghostty.app').exists()
               for base in ('/Applications', Path.home() / 'Applications'))


def default_terminal():
    """Attach in the terminal nerv was run from; Ghostty tabs only when asked for."""
    return 'tmux'


def _view_ttys(view):
    """ttys of terminals attached to one grouped view session."""
    result = tmux.run('list-clients', '-t', '=' + view, '-F', '#{client_tty}', check=False)
    return set(result.stdout.split()) if result.returncode == 0 else set()


def ghostty_plan(names, session, terminals):
    """Split views into (existing {name: (window, tab)}, missing [name]).

    ``terminals`` is [(window_id, tab_id, tty)] from Ghostty."""
    by_tty = {tty: (window, tab) for window, tab, tty in terminals}
    existing, missing = {}, []
    for name in names:
        found = [by_tty[t] for t in _view_ttys(f'{session}-{name}') if t in by_tty]
        if found:
            existing[name] = found[0]
        else:
            missing.append(name)
    return existing, missing


def open_ghostty(project, focus=None):
    """Show the team in Ghostty tabs (Ghostty 1.3+, macOS), reusing open tabs.

    Each tab attaches to its own grouped tmux session so tabs can show different
    members at the same time; closing a tab never stops an agent. Running this
    again focuses the existing tabs and only adds tabs that are missing.
    """
    session = project.session_name()
    windows = tmux.windows(session)
    names = [m.id for m in project.members.values() if m.id in windows]
    names += [w for w in SERVICE_WINDOWS if w in windows]
    terminals = [tuple(line.split('\t')) for line in _osascript(LIST_TERMINALS).splitlines()
                 if line.count('\t') == 2]
    existing, missing = ghostty_plan(names, session, terminals)
    lines = ['tell application "Ghostty"']
    if existing:
        window_id = next(iter(existing.values()))[0]
        lines.append(f'    set w to first window whose id is {_applescript_text(window_id)}')
    for index, name in enumerate(missing):
        view = f'{session}-{name}'
        command = view_command(session, view, name)
        create = ('set w to new window with configuration cfg' if index == 0 and not existing
                  else 'new tab in w with configuration cfg')
        lines += ['    set cfg to new surface configuration',
                  f'    set initial working directory of cfg to {_applescript_text(str(project.root))}',
                  f'    set command of cfg to {_applescript_text(command)}',
                  f'    {create}']
    target = focus if focus in existing else next(iter(existing), None)
    if target and not missing:
        window_id, tab_id = existing[target]
        lines += [f'    set w to first window whose id is {_applescript_text(window_id)}',
                  f'    select tab (first tab of w whose id is {_applescript_text(tab_id)})']
    if existing or missing:
        lines += ['    activate window w', '    activate']
    lines.append('end tell')
    _osascript('\n'.join(lines) + '\n')
    return {'reused': sorted(existing), 'opened': missing}


def view_ttys(project):
    """ttys of every Ghostty tab (or other client) attached to this project's views."""
    session = project.session_name()
    found = set()
    for name in tmux.sessions():
        if name.startswith(session + '-'):
            found |= _view_ttys(name)
    return found


def close_ghostty_tabs(ttys):
    """Close the Ghostty tabs showing these ttys. Call after tmux has stopped, so
    Ghostty does not ask to confirm closing a running process."""
    if not ttys or not ghostty_available():
        return 0
    wanted = '{' + ', '.join(_applescript_text(t) for t in sorted(ttys)) + '}'
    # Collect ids first: tab references are positional and shift as tabs close.
    script = f"""if application "Ghostty" is not running then return 0
tell application "Ghostty"
    set targets to {{}}
    repeat with w in windows
        repeat with t in tabs of w
            repeat with x in terminals of t
                if (tty of x) is in {wanted} then set end of targets to {{id of w, id of t}}
            end repeat
        end repeat
    end repeat
    repeat with pair in targets
        try
            set w to first window whose id is (item 1 of pair)
            close tab (first tab of w whose id is (item 2 of pair))
        end try
    end repeat
    return count of targets
end tell
"""
    try:
        return int(_osascript(script).strip() or 0)
    except (ValueError, OSError, subprocess.SubprocessError):
        return 0  # tabs left open are cosmetic; the console itself is already stopped
