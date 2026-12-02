"""Thin tmux wrapper. Commands are always argv lists, never shell strings.

Set NERV_TMUX_SOCKET to run nerv's sessions on a separate tmux server
(``tmux -L <name>``), e.g. for tests or to keep them apart from your own.
"""
import os
import shutil
import subprocess


class TmuxError(OSError):
    pass


def available():
    return shutil.which('tmux') is not None


def base(absolute=False):
    """tmux argv prefix. ``absolute`` for commands run by other programs (Ghostty
    tabs start with a minimal PATH that usually lacks Homebrew)."""
    program = (shutil.which('tmux') or 'tmux') if absolute else 'tmux'
    socket = os.environ.get('NERV_TMUX_SOCKET')
    return [program, '-L', socket] if socket else [program]


def run(*args, check=True):
    try:
        result = subprocess.run([*base(), *args], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as error:
        raise TmuxError(f'tmux {args[0]} failed: {error}') from None
    if check and result.returncode != 0:
        raise TmuxError(f'tmux {args[0]} failed: {result.stderr.strip()[:300]}')
    return result


def has_session(session):
    return run('has-session', '-t', '=' + session, check=False).returncode == 0


def windows(session):
    """{window_name: {'id', 'dead', 'command'}} for one session."""
    result = run('list-windows', '-t', '=' + session, '-F',
                 '#{window_id}\t#{window_name}\t#{pane_dead}\t#{pane_current_command}', check=False)
    if result.returncode != 0:
        return {}
    found = {}
    for line in result.stdout.splitlines():
        parts = line.split('\t')
        if len(parts) == 4:
            found[parts[1]] = {'id': parts[0], 'dead': parts[2] == '1', 'command': parts[3]}
    return found


def target(session, window):
    return f'={session}:={window}'


def _env_args(env):
    args = []
    for key, value in (env or {}).items():
        args += ['-e', f'{key}={value}']
    return args


def _keep_on_exit(session, window):
    # Keep a crashed agent's last output visible instead of closing its window.
    run('set-option', '-w', '-t', target(session, window), 'remain-on-exit', 'on', check=False)


def new_session(session, window, argv, *, cwd, env=None):
    run('new-session', '-d', '-s', session, '-n', window, '-c', str(cwd), *_env_args(env), *argv)
    _keep_on_exit(session, window)


def new_window(session, window, argv, *, cwd, env=None):
    run('new-window', '-d', '-t', f'={session}:', '-n', window, '-c', str(cwd), *_env_args(env), *argv)
    _keep_on_exit(session, window)


def respawn(session, window, argv, *, cwd, env=None):
    run('respawn-window', '-k', '-t', target(session, window), '-c', str(cwd), *_env_args(env), *argv)


def send_text(session, window, text):
    """Type ``text`` into a pane as literal keys, then press Enter."""
    pane = target(session, window)
    run('send-keys', '-t', pane, '-l', text)
    run('send-keys', '-t', pane, 'Enter')


def send_keys(session, window, *keys):
    run('send-keys', '-t', target(session, window), *keys)


def kill_session(session):
    run('kill-session', '-t', '=' + session, check=False)


def sessions():
    result = run('list-sessions', '-F', '#{session_name}', check=False)
    return result.stdout.splitlines() if result.returncode == 0 else []


def set_status(session, text):
    run('set-option', '-t', f'={session}:', 'status-right', text, check=False)
