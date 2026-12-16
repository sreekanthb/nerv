"""OpenCode adapter (OpenCode 2.x background service).

Each member gets its own session ID, chosen by nerv and created by
``opencode --session ID`` on first launch. Wake-ups are admitted through the
service's loopback HTTP API (``POST /api/session/ID/prompt``), which queues the
text in that session's inbox; the shared service is never stopped.
"""
import base64
import http.client
import io
import ipaddress
import json
import math
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import time
from urllib.parse import urlsplit

from nerv import prompts

NAME = 'opencode'
STARTUP_ON_LAUNCH = True
MAX_RESPONSE = 1024 * 1024
MAX_REGISTRY = 64 * 1024
MAX_PROMPT = 64 * 1024
MAX_INBOX = 10000
SESSION_ID = re.compile(r'ses_[A-Za-z0-9_-]{1,128}\Z')
MESSAGE_ID = re.compile(r'msg_[A-Za-z0-9_-]{1,128}\Z')


class SessionControlError(OSError):
    def __init__(self, reason, *, code=None):
        self.reason = reason
        self.code = code
        super().__init__(reason)


def executable():
    return shutil.which('opencode') or str(Path.home() / '.opencode/bin/opencode')


def check(member):
    return [] if Path(executable()).exists() else ['opencode CLI not found (https://opencode.ai)']


def account(member):
    return 'opencode'


def logged_in(member):
    return None  # OpenCode providers are configured per model; nerv does not check them


def login_command(member):
    return [executable() or 'opencode', 'auth', 'login'], None


def after_login(member):
    pass


def default_service_file():
    return str(Path.home() / '.local/state/opencode/service.json')


def _endpoint(remote):
    try:
        if not isinstance(remote, str) or any(ord(c) <= 32 or ord(c) == 127 for c in remote):
            raise ValueError()
        parsed = urlsplit(remote)
        if (parsed.scheme != 'http' or parsed.username is not None or parsed.password is not None
                or parsed.path or parsed.query or parsed.fragment or not parsed.port
                or not ipaddress.ip_address(parsed.hostname).is_loopback):
            raise ValueError()
        host = parsed.hostname
        authority = f'[{host}]' if ':' in host else host
        if remote != f'http://{authority}:{parsed.port}':
            raise ValueError()
        return host, parsed.port
    except (TypeError, ValueError, AttributeError):
        raise SessionControlError('loopback_endpoint_required') from None


def _registry(service_file):
    path = service_file or default_service_file()
    try:
        with open(path, 'rb') as handle:
            raw = handle.read(MAX_REGISTRY + 1)
        if len(raw) > MAX_REGISTRY:
            raise SessionControlError('service_registry_too_large')
        record = json.loads(raw)
    except (OSError, ValueError, UnicodeError, RecursionError):
        raise SessionControlError('service_registry_unavailable') from None
    if not isinstance(record, dict):
        raise SessionControlError('invalid_service_registry')
    _endpoint(record.get('url'))
    if not isinstance(record.get('version'), str) or not record['version'].startswith('2.'):
        raise SessionControlError('unsupported_service_version')
    if not isinstance(record.get('password'), str) or not record['password']:
        raise SessionControlError('invalid_service_credentials')
    return record


def ensure_service(cwd, service_file=None):
    """Return the service endpoint, starting the background service if needed."""
    try:
        return _registry(service_file)['url']
    except SessionControlError as error:
        if error.reason != 'service_registry_unavailable' or service_file not in (None, default_service_file()):
            raise
    try:
        result = subprocess.run([executable(), 'service', 'start'], cwd=cwd, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.SubprocessError):
        raise SessionControlError('service_start_failed') from None
    if result.returncode != 0:
        raise SessionControlError('service_start_failed')
    return _registry(service_file)['url']


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise SessionControlError('timeout')
    return remaining


class _DeadlineReader(io.RawIOBase):
    def __init__(self, raw, sock, deadline):
        self.raw, self.sock, self.deadline = raw, sock, deadline

    def readable(self):
        return True

    def readinto(self, buffer):
        self.sock.settimeout(_remaining(self.deadline))
        return self.raw.readinto(buffer)

    def close(self):
        self.raw.close()
        super().close()


class _DeadlineSocket:
    def __init__(self, sock, deadline):
        self.sock, self.deadline = sock, deadline

    def sendall(self, data):
        self.sock.settimeout(_remaining(self.deadline))
        return self.sock.sendall(data)

    def makefile(self, mode):
        return io.BufferedReader(_DeadlineReader(self.sock.makefile(mode, buffering=0), self.sock,
                                                 self.deadline))

    def close(self):
        self.sock.close()


class Client:
    """Literal loopback HTTP with one total deadline; never follows redirects."""

    def __init__(self, binding, timeout=5):
        if not isinstance(binding.get('thread'), str) or not SESSION_ID.fullmatch(binding['thread']):
            raise SessionControlError('invalid_binding')
        if not math.isfinite(timeout) or timeout <= 0:
            raise SessionControlError('invalid_timeout')
        record = _registry(binding.get('service_file'))
        if record['url'] != binding.get('remote'):
            raise SessionControlError('service_endpoint_mismatch')
        self.thread, self.directory = binding['thread'], binding.get('directory')
        self.host, self.port = _endpoint(record['url'])
        token = base64.b64encode(('opencode:' + record['password']).encode()).decode('ascii')
        self._authorization = 'Basic ' + token
        self.deadline = time.monotonic() + float(timeout)

    def request(self, method, path, body=None, *, empty=False):
        connection = response = None
        try:
            connection = http.client.HTTPConnection(self.host, self.port, timeout=_remaining(self.deadline))
            connection.connect()
            connection.sock = _DeadlineSocket(connection.sock, self.deadline)
            payload = None if body is None else json.dumps(body, separators=(',', ':')).encode('utf-8')
            headers = {'Authorization': self._authorization, 'Accept': 'application/json',
                       'Connection': 'close'}
            if payload is not None:
                headers['Content-Type'] = 'application/json'
            connection.request(method, path, body=payload, headers=headers)
            response = connection.getresponse()
            if response.status != (204 if empty else 200):
                raise SessionControlError('http_error', code=response.status)
            if empty:
                return None
            kind = response.getheader('Content-Type', '').split(';', 1)[0].strip().lower()
            if kind != 'application/json':
                raise SessionControlError('invalid_http_response')
            raw = response.read(MAX_RESPONSE + 1)
            if len(raw) > MAX_RESPONSE:
                raise SessionControlError('response_too_large')
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise SessionControlError('invalid_http_response')
            return result
        except SessionControlError:
            raise
        except TimeoutError:
            raise SessionControlError('timeout') from None
        except (OSError, http.client.HTTPException):
            raise SessionControlError('connection_failed') from None
        except (ValueError, UnicodeError, RecursionError):
            raise SessionControlError('invalid_http_response') from None
        finally:
            if response is not None:
                response.close()
            if connection is not None:
                connection.close()

    def session_path(self, suffix=''):
        return '/api/session/' + self.thread + suffix


def _info(client):
    info = client.request('GET', client.session_path()).get('data')
    if not isinstance(info, dict) or info.get('id') != client.thread:
        raise SessionControlError('thread_identity_mismatch')
    location = info.get('location')
    if client.directory and isinstance(location, dict) and location.get('directory') not in (
            None, client.directory):
        raise SessionControlError('session_directory_mismatch')
    return info


class SessionMissing(ValueError):
    """A bound session no longer exists or moved: never silently replaced."""


def _missing(member, thread, why):
    return SessionMissing(
        f'{member.id}: its OpenCode session {thread} {why}. nerv will not replace it silently. '
        f'Attach the right one with `nerv sessions attach {member.id} <ses_...>`, or start '
        f'a new conversation with `nerv sessions forget {member.id}`.')


def _exists(binding):
    try:
        _info(Client(binding))
        return True
    except SessionControlError as error:
        if error.reason == 'http_error' and error.code == 404:
            return False
        raise


def attach(project, member, session_id):
    if not isinstance(session_id, str) or not SESSION_ID.fullmatch(session_id):
        raise ValueError('An OpenCode session id looks like ses_...')
    service_file = default_service_file()
    workdir = str(member.workdir(project))
    binding = {'runtime': NAME, 'thread': session_id, 'remote': ensure_service(workdir, service_file),
               'service_file': service_file, 'directory': workdir, 'started': True}
    try:
        found = _exists(binding)
    except SessionControlError as error:
        if error.reason == 'session_directory_mismatch':
            raise ValueError(f'OpenCode session {session_id} belongs to another directory than '
                             f'{workdir}') from None
        raise
    if not found:
        raise ValueError(f'OpenCode session {session_id} was not found')
    return binding


def provision(project, member, binding):
    service_file = (binding or {}).get('service_file') or default_service_file()
    workdir = str(member.workdir(project))
    url = ensure_service(workdir, service_file)
    if binding and binding.get('thread') and SESSION_ID.fullmatch(binding['thread']):
        thread = binding['thread']
        if binding.get('directory', str(project.root)) != workdir:
            raise _missing(member, thread, f'runs in {binding.get("directory", project.root)}, not {workdir}')
        current = dict(binding, remote=url, service_file=service_file, directory=workdir)
        exists = _exists(current)
        if binding.get('started') and not exists:
            raise _missing(member, thread, 'is no longer known to the OpenCode service')
        return dict(current, fresh=not exists)
    thread = 'ses_nerv' + secrets.token_hex(10)
    return {'runtime': NAME, 'thread': thread, 'remote': url, 'service_file': service_file,
            'directory': workdir, 'fresh': True}


def launch(project, member, binding, *, fresh):
    argv = [executable(), '--session', binding['thread'], *member.args]
    argv += ['--prompt', prompts.startup(project, member, fresh=fresh), str(member.workdir(project))]
    binding['started'] = True
    return argv, {}


def deliver(project, member, binding, prompt):
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt.encode('utf-8')) > MAX_PROMPT:
        raise SessionControlError('invalid_prompt')
    client = Client(binding, timeout=10)
    _info(client)
    item = client.request('POST', client.session_path('/prompt'), {'text': prompt}).get('data')
    if not isinstance(item, dict) or not MESSAGE_ID.fullmatch(str(item.get('id', ''))):
        raise SessionControlError('invalid_admission_response')


def _inspect(client):
    _info(client)
    rows = client.request('GET', client.session_path('/inbox')).get('data')
    if not isinstance(rows, list) or len(rows) > MAX_INBOX:
        raise SessionControlError('invalid_queue_response')
    queued = [row['id'] for row in rows if isinstance(row, dict) and isinstance(row.get('id'), str)]
    active = client.request('GET', '/api/session/active').get('data')
    if not isinstance(active, dict):
        raise SessionControlError('invalid_session_status')
    running = client.thread in active
    state = 'active' if running else 'idle' if not queued else 'queued'
    return {'state': state, 'runtime_status': 'active' if running else 'idle', 'active_turn_id': None,
            'queued_ids': queued, 'queue_supported': True}


def inspect(project, member, binding):
    return _inspect(Client(binding))


def interrupt(project, member, binding):
    client = Client(binding)
    before = _inspect(client)
    for queued_id in before['queued_ids']:
        client.request('DELETE', client.session_path('/inbox/' + queued_id), empty=True)
    client.request('POST', client.session_path('/interrupt?resume=false'))
    return _inspect(client)


def context(project, member, binding):
    return None  # not reported by the OpenCode service


def limited(project, member, binding):
    return None
