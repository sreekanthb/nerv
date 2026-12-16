"""Codex adapter: sessions live in the Codex app-server daemon.

nerv starts the account's daemon, creates one named thread per member with
``thread/start``, shows it with ``codex resume --remote`` in a terminal, and
wakes it with ``codex queue`` (which queues behind a running turn rather than
interrupting it). Session status and interruption use the daemon's JSON-RPC
API over its Unix socket (WebSocket framing).
"""
import base64
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import socket
import stat
import struct
import subprocess
import time
import uuid

from nerv import __version__, prompts
from nerv.project import tail_records

NAME = 'codex'
STARTUP_ON_LAUNCH = False  # the startup prompt is queued after the thread exists
MAX_MESSAGE = 8 * 1024 * 1024
MAX_QUEUE_PAGES = 100


class SessionControlError(OSError):
    """Diagnostic that never contains message bodies or filesystem paths."""

    def __init__(self, reason, *, code=None):
        self.reason = reason
        self.code = code
        super().__init__(reason)


def home(member):
    configured = member.codex_home or os.environ.get('CODEX_HOME') or '~/.codex'
    return Path(configured).expanduser().resolve()


def socket_path(member):
    return home(member) / 'app-server-control' / 'app-server-control.sock'


def remote(member):
    return 'unix://' + str(socket_path(member))


def check(member):
    return [] if shutil.which('codex') else ['codex CLI not found on PATH (https://github.com/openai/codex)']


def account(member):
    """Members with the same account share one login."""
    return str(home(member))


def _env(member):
    return dict(os.environ, CODEX_HOME=str(home(member)))


def logged_in(member):
    """True/False from `codex login status`; None if it cannot tell."""
    if not home(member).is_dir():
        return False  # a new account folder: Codex itself refuses to start until it exists
    try:
        result = subprocess.run(['codex', 'login', 'status'], env=_env(member), capture_output=True,
                                text=True, stdin=subprocess.DEVNULL, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode == 0:
        return True
    return False if 'not logged in' in (result.stdout + result.stderr).lower() else None


def login_command(member):
    home(member).mkdir(mode=0o700, parents=True, exist_ok=True)
    return ['codex', 'login'], _env(member)


def after_login(member):
    """A daemon started while logged out keeps stale credentials: restart it."""
    if socket_path(member).exists():
        subprocess.run(['codex', 'app-server', 'daemon', 'restart'], env=_env(member),
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=30, check=False)


def _private_socket(path):
    """A socket we own, in a folder no one else can write to."""
    info, folder = path.lstat(), path.parent.lstat()
    uid = os.getuid()
    return (stat.S_ISSOCK(info.st_mode) and info.st_uid == uid and stat.S_ISDIR(folder.st_mode)
            and folder.st_uid == uid and not folder.st_mode & (stat.S_IWGRP | stat.S_IWOTH))


def control_socket(member):
    """The daemon's control socket, or None when no daemon is running.

    Codex 0.16x keeps the socket in a short private temp folder and leaves a
    symlink to it in CODEX_HOME; older versions put the socket there directly.
    A dangling link means the daemon is gone. Anything else is refused.
    """
    path = socket_path(member)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        if info.st_uid != os.getuid():
            raise SessionControlError('invalid_socket_path')
        try:
            path = path.resolve(strict=True)
        except FileNotFoundError:
            return None
        except (OSError, RuntimeError):
            raise SessionControlError('invalid_socket_path') from None
    try:
        if _private_socket(path):
            return path
    except OSError:
        pass
    raise SessionControlError('invalid_socket_path')


def ensure_daemon(member, timeout=15):
    """Start the member's app-server daemon if its control socket is missing."""
    if control_socket(member) is not None:
        return 'existing'
    env = dict(os.environ, CODEX_HOME=str(home(member)))
    try:
        result = subprocess.run(['codex', 'app-server', 'daemon', 'start'], env=env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        raise SessionControlError('daemon_start_failed') from None
    if result.returncode != 0:
        raise SessionControlError('daemon_start_failed')
    deadline = time.monotonic() + 5
    while control_socket(member) is None:
        if time.monotonic() >= deadline:
            raise SessionControlError('daemon_socket_unavailable')
        time.sleep(0.05)
    return 'started'


def _socket_from(binding):
    value = binding.get('remote')
    if (not isinstance(value, str) or not value.startswith('unix:///')
            or any(c in value for c in ('\x00', '?', '#', '\r', '\n'))):
        raise SessionControlError('explicit_unix_endpoint_required')
    return value[len('unix://'):]


class SessionClient:
    """One JSON-RPC connection to the daemon (WebSocket over a Unix socket)."""

    def __init__(self, path, thread=None, timeout=5):
        if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise SessionControlError('invalid_timeout')
        self.path, self.thread, self.timeout = path, thread, float(timeout)
        self.socket, self.buffer, self.sequence, self.deadline = None, bytearray(), 0, None

    def __enter__(self):
        try:
            self.deadline = time.monotonic() + self.timeout
            self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.socket.settimeout(self.timeout)
            self.socket.connect(self.path)
            self._upgrade()
            self.call('initialize', {'clientInfo': {'name': 'nerv', 'version': __version__},
                                     'capabilities': {'experimentalApi': True}})
            self._send_json({'method': 'initialized'})
            return self
        except SessionControlError:
            self.close()
            raise
        except (OSError, ValueError):
            self.close()
            raise SessionControlError('connection_failed') from None

    def __exit__(self, *_):
        self.close()

    def close(self):
        if self.socket is not None:
            self.socket.close()
            self.socket = None
        self.buffer.clear()

    def _arm(self, deadline):
        if self.deadline is not None:
            deadline = min(deadline, self.deadline)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise SessionControlError('timeout')
        self.socket.settimeout(remaining)

    def _read(self, count, deadline):
        while len(self.buffer) < count:
            self._arm(deadline)
            try:
                chunk = self.socket.recv(min(65536, max(4096, count - len(self.buffer))))
            except TimeoutError:
                raise SessionControlError('timeout') from None
            except OSError:
                raise SessionControlError('connection_failed') from None
            if not chunk:
                raise SessionControlError('connection_closed')
            self.buffer.extend(chunk)
        value = bytes(self.buffer[:count])
        del self.buffer[:count]
        return value

    def _write(self, data, deadline):
        self._arm(deadline)
        try:
            self.socket.sendall(data)
        except TimeoutError:
            raise SessionControlError('timeout') from None
        except OSError:
            raise SessionControlError('connection_failed') from None

    def _upgrade(self):
        deadline = time.monotonic() + self.timeout
        key = base64.b64encode(os.urandom(16)).decode('ascii')
        self._write(('GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n'
                     'Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n'
                     'Sec-WebSocket-Key: ' + key + '\r\n\r\n').encode('ascii'), deadline)
        header = bytearray()
        while not header.endswith(b'\r\n\r\n'):
            header.extend(self._read(1, deadline))
            if len(header) > 16384:
                raise SessionControlError('invalid_websocket_upgrade')
        try:
            lines = header.decode('ascii').split('\r\n')
            headers = {name.strip().lower(): value.strip()
                       for name, value in (line.split(':', 1) for line in lines[1:] if line)}
            expected = base64.b64encode(hashlib.sha1(
                (key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode('ascii')).digest()).decode('ascii')
            if (lines[0].split()[1] != '101' or headers.get('upgrade', '').lower() != 'websocket'
                    or headers.get('sec-websocket-accept') != expected):
                raise ValueError()
        except (ValueError, IndexError, UnicodeError):
            raise SessionControlError('invalid_websocket_upgrade') from None

    def _send_frame(self, payload, opcode=1, deadline=None):
        deadline = deadline if deadline is not None else time.monotonic() + self.timeout
        if len(payload) > MAX_MESSAGE:
            raise SessionControlError('message_too_large')
        mask = os.urandom(4)
        length = len(payload)
        size = (bytes([0x80 | length]) if length < 126 else
                b'\xfe' + struct.pack('!H', length) if length <= 65535 else
                b'\xff' + struct.pack('!Q', length))
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self._write(bytes([0x80 | opcode]) + size + mask + masked, deadline)

    def _send_json(self, message, deadline=None):
        self._send_frame(json.dumps(message, separators=(',', ':')).encode('utf-8'), deadline=deadline)

    def _receive_json(self, deadline):
        payload, fragmented = bytearray(), False
        while True:
            first, second = self._read(2, deadline)
            final, opcode = bool(first & 0x80), first & 15
            if first & 0x70 or second & 0x80:
                raise SessionControlError('invalid_websocket_frame')
            length = second & 127
            if length == 126:
                length = struct.unpack('!H', self._read(2, deadline))[0]
            elif length == 127:
                length = struct.unpack('!Q', self._read(8, deadline))[0]
            if len(payload) + length > MAX_MESSAGE:
                raise SessionControlError('message_too_large')
            if opcode >= 8 and (not final or length > 125):
                raise SessionControlError('invalid_websocket_frame')
            chunk = self._read(length, deadline)
            if opcode == 8:
                raise SessionControlError('connection_closed')
            if opcode == 9:
                self._send_frame(chunk, opcode=10, deadline=deadline)
                continue
            if opcode == 10:
                continue
            if (opcode == 1 and fragmented) or (opcode == 0 and not fragmented) or opcode not in (0, 1):
                raise SessionControlError('invalid_websocket_frame')
            payload.extend(chunk)
            if final:
                try:
                    result = json.loads(payload.decode('utf-8'))
                except (ValueError, UnicodeError):
                    raise SessionControlError('invalid_rpc_message') from None
                if not isinstance(result, dict):
                    raise SessionControlError('invalid_rpc_message')
                return result
            fragmented = True

    def call(self, method, params):
        deadline = time.monotonic() + self.timeout
        self.sequence += 1
        request_id = self.sequence
        self._send_json({'id': request_id, 'method': method, 'params': params}, deadline)
        while True:
            message = self._receive_json(deadline)
            if 'method' in message:
                if 'id' in message:
                    # nerv never approves tools or answers prompts on an agent's behalf.
                    raise SessionControlError('unexpected_server_request')
                continue
            if message.get('id') != request_id:
                raise SessionControlError('unexpected_rpc_response')
            if 'error' in message:
                error = message['error']
                code = error.get('code') if isinstance(error, dict) else None
                raise SessionControlError('rpc_error', code=code if type(code) is int else None)
            if not isinstance(message.get('result'), dict):
                raise SessionControlError('invalid_rpc_response')
            return message['result']


def _client(binding, timeout=5):
    thread = str(uuid.UUID(binding['thread']))
    return SessionClient(_socket_from(binding), thread, timeout)


def thread_name(project, member):
    return f'nerv:{project.name}:{member.id}'


class SessionMissing(ValueError):
    """A bound session no longer exists or moved: never silently replaced."""


def _extra_dirs(project, member):
    """The board lives under the project root; members working elsewhere need it writable."""
    workdir = member.workdir(project)
    return [] if project.state_dir.is_relative_to(workdir) else [str(project.state_dir)]


def _read_thread(member, thread):
    binding = {'thread': thread, 'remote': remote(member)}
    try:
        with _client(binding) as client:
            result = client.call('thread/read', {'threadId': client.thread, 'includeTurns': False})
    except SessionControlError as error:
        if error.reason == 'rpc_error':
            return None
        raise
    found = result.get('thread') if isinstance(result, dict) else None
    return found if isinstance(found, dict) and found.get('id') == thread else None


def _missing(member, thread, why):
    return SessionMissing(
        f'{member.id}: its Codex thread {thread} {why}. nerv will not replace it silently. '
        f'Attach the right one with `nerv sessions attach {member.id} <thread-id>`, or start '
        f'a new conversation with `nerv sessions forget {member.id}`.')


def attach(project, member, thread):
    """Bind an existing Codex thread (from `codex resume` or the Codex app) to a member."""
    try:
        thread = str(uuid.UUID(thread))
    except (TypeError, ValueError):
        raise ValueError('A Codex thread id is a UUID') from None
    ensure_daemon(member)
    found = _read_thread(member, thread)
    if found is None:
        raise ValueError(f'Codex thread {thread} was not found on account {home(member)}')
    cwd = found.get('cwd')
    if cwd and Path(cwd).resolve() != member.workdir(project):
        raise ValueError(f'Codex thread {thread} runs in {cwd}, but {member.id} works in '
                         f'{member.workdir(project)}; set `cwd` for this member or pick another thread')
    return {'runtime': NAME, 'thread': thread, 'remote': remote(member),
            'directory': str(member.workdir(project)), 'started': True}


def provision(project, member, binding):
    """Reuse the bound thread; create one only when the member has none."""
    ensure_daemon(member)
    endpoint = remote(member)
    workdir = str(member.workdir(project))
    if binding and binding.get('thread'):
        thread = binding['thread']
        if binding.get('remote') != endpoint:
            raise _missing(member, thread, f'belongs to another Codex account (codex_home is now {home(member)})')
        if binding.get('directory', str(project.root)) != workdir:
            raise _missing(member, thread, f'runs in {binding.get("directory", project.root)}, not {workdir}')
        if _read_thread(member, thread) is None:
            raise _missing(member, thread, 'is no longer known to the Codex daemon')
        return dict(binding, directory=workdir, started=True, fresh=False)
    params = {'cwd': workdir, 'developerInstructions': prompts.identity(project, member)}
    extra = _extra_dirs(project, member)
    if extra:
        params['config'] = {'sandbox_workspace_write': {'writable_roots': extra}}
    with SessionClient(str(socket_path(member))) as client:
        result = client.call('thread/start', params)
        thread = result.get('thread', {}).get('id') if isinstance(result.get('thread'), dict) else None
        try:
            thread = str(uuid.UUID(thread))
        except (TypeError, ValueError, AttributeError):
            raise SessionControlError('thread_start_failed') from None
        try:
            client.call('thread/name/set', {'threadId': thread, 'name': thread_name(project, member)})
        except SessionControlError:
            pass  # A name is a convenience; the UUID is the identity.
    return {'runtime': NAME, 'thread': thread, 'remote': endpoint, 'directory': workdir,
            'started': True, 'fresh': True}


def launch(project, member, binding, *, fresh):
    argv = ['codex', 'resume', binding['thread'], '--remote', binding['remote'],
            '-C', str(member.workdir(project))]
    for directory in _extra_dirs(project, member):
        argv += ['--add-dir', directory]
    return [*argv, *member.args], {'CODEX_HOME': str(home(member))}


def deliver(project, member, binding, prompt):
    command = ['codex', 'queue', '--thread', binding['thread'], '--message', prompt,
               '--remote', binding['remote']]
    subprocess.run(command, check=True, timeout=15, capture_output=True, text=True,
                   cwd=member.workdir(project), env=dict(os.environ, CODEX_HOME=str(home(member))))


def _queued(client):
    ids, cursor, visited = [], None, set()
    for _ in range(MAX_QUEUE_PAGES):
        params = {'threadId': client.thread, 'limit': 100}
        if cursor:
            params['cursor'] = cursor
        try:
            result = client.call('thread/queue/list', params)
        except SessionControlError as error:
            if error.reason == 'rpc_error' and error.code == -32601:
                return None
            raise
        rows = result.get('data')
        if not isinstance(rows, list) or any(not isinstance(i, dict) or not i.get('id') for i in rows):
            raise SessionControlError('invalid_queue_response')
        ids.extend(i['id'] for i in rows)
        cursor = result.get('nextCursor')
        if cursor is None:
            return ids
        if not isinstance(cursor, str) or cursor in visited:
            raise SessionControlError('invalid_queue_cursor')
        visited.add(cursor)
    raise SessionControlError('queue_page_limit')


def _inspect(client):
    queued = _queued(client)
    thread = client.call('thread/read', {'threadId': client.thread, 'includeTurns': False}).get('thread')
    if not isinstance(thread, dict) or thread.get('id') != client.thread:
        raise SessionControlError('thread_identity_mismatch')
    status = thread.get('status')
    runtime = status.get('type') if isinstance(status, dict) else None
    if runtime not in ('idle', 'active', 'notLoaded', 'systemError'):
        raise SessionControlError('invalid_thread_status')
    turn_id = None
    if runtime == 'active':
        turns = client.call('thread/turns/list', {'threadId': client.thread, 'limit': 1,
                                                  'sortDirection': 'desc',
                                                  'itemsView': 'notLoaded'}).get('data')
        if isinstance(turns, list) and turns and isinstance(turns[0], dict) \
                and turns[0].get('status') == 'inProgress':
            turn_id = turns[0].get('id')
    idle = runtime == 'idle' and turn_id is None and queued == []
    state = 'idle' if idle else 'unknown' if queued is None else 'queued' if runtime == 'idle' else runtime
    return {'state': state, 'runtime_status': runtime, 'active_turn_id': turn_id,
            'queued_ids': queued or [], 'queue_supported': queued is not None}


def inspect(project, member, binding):
    with _client(binding) as client:
        return _inspect(client)


def interrupt(project, member, binding):
    """Cancel queued input and interrupt the running turn; then inspect again."""
    with _client(binding) as client:
        before = _inspect(client)
        for queued_id in before['queued_ids']:
            client.call('thread/queue/delete', {'threadId': client.thread, 'queuedSubmissionId': queued_id})
        if before['active_turn_id']:
            client.call('turn/interrupt', {'threadId': client.thread, 'turnId': before['active_turn_id']})
        return _inspect(client)


_ROLLOUTS = {}


def _rollout(member, thread):
    """This thread's session log, or None when it cannot be identified."""
    key = (str(home(member)), thread)
    path = _ROLLOUTS.get(key)
    if path is None or not path.exists():
        paths = list((home(member) / 'sessions').rglob('*' + thread + '.jsonl'))
        if len(paths) != 1:
            return None
        path = _ROLLOUTS[key] = paths[0]
    return path


def context(project, member, binding):
    """How full the session's context is: ``{'tokens', 'window'}`` from the newest
    model call in the session log, or None when unknown."""
    try:
        path = _rollout(member, str(uuid.UUID(binding['thread'])))
        records = tail_records(path) if path else []
    except (OSError, ValueError, KeyError, TypeError):
        return None
    for record in reversed(records):
        event = record.get('payload') if record.get('type') == 'event_msg' else None
        info = event.get('info') if isinstance(event, dict) and event.get('type') == 'token_count' else None
        usage = info.get('last_token_usage') if isinstance(info, dict) else None
        # A failed call (such as a usage-limit error) records zero tokens: skip it.
        if isinstance(usage, dict) and type(usage.get('input_tokens')) is int and usage['input_tokens'] > 0:
            window = info.get('model_context_window')
            return {'tokens': usage['input_tokens'], 'window': window if type(window) is int else None}
    return None


def limited(project, member, binding):
    """Return a check for structured quota errors in this thread's rollout log."""
    thread = binding.get('thread')
    if not thread:
        return None

    def check_rollout(after):
        from nerv.delivery import classify
        from datetime import datetime
        path = _rollout(member, thread)
        if path is None:
            return False  # Unknown is not evidence of a quota stop.
        with path.open() as handle:
            for line in handle:
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                event = record.get('payload') if record.get('type') == 'event_msg' else None
                if not isinstance(event, dict):
                    continue
                error = (event.get('error', event) if event.get('type') == 'error' else
                         event.get('error') if event.get('type') == 'task_complete' else None)
                if not isinstance(error, dict):
                    continue
                if after:
                    stamp = record.get('timestamp')
                    if not stamp or datetime.fromisoformat(stamp.replace('Z', '+00:00')) <= \
                            datetime.fromisoformat(after):
                        continue
                if classify(ValueError(json.dumps(error))) == 'usage_limit':
                    return True
        return False
    return check_rollout
