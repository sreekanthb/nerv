"""Local dashboard: team status, task board, chat and a read-only file explorer.

The browser can read status and send chats as ``user``; it can never act as a
member. Requests are checked for a permitted client, an exact Host header and a
same-origin Origin; chat writes also need a custom header (CSRF guard). Project
files are served under ``/raw/`` with a CSP sandbox that blocks every script, so
HTML and SVG files render as static pages.
"""
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
import os
from pathlib import Path
import ipaddress
import json
import re
import secrets
import socket
import sqlite3
from urllib.parse import parse_qs, unquote, urlsplit
import uuid

from nerv import board, chat, explorer, relay, runtimes, shutdown, store, tasks
from nerv.project import NERV_DIR, read_json

BODY_LIMIT = 65536
SERVICE = 'nerv-dashboard'
# Private, link-local and shared (100.64.0.0/10, used by Tailscale) IPv4 ranges.
# None of them is routable from the public internet.
LAN_NETWORKS = tuple(ipaddress.ip_network(cidr) for cidr in
                     ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '169.254.0.0/16',
                      '100.64.0.0/10'))
FORWARDED_HEADERS = ('Forwarded', 'X-Forwarded-For', 'X-Forwarded-Host', 'X-Forwarded-Proto',
                     'X-Real-IP', 'Via', 'CF-Connecting-IP', 'Tailscale-User-Login')
RAW_POLICY = ("sandbox allow-same-origin allow-popups; default-src 'none'; script-src 'none'; "
              "img-src 'self' data: https:; style-src 'self' 'unsafe-inline' https:; "
              "font-src 'self' data: https:; media-src 'self' data:; frame-ancestors 'self'")


# Every step an agent takes re-sends its whole context, so a large one drains usage
# limits quickly whatever the model's window is.
CONTEXT_WARN_TOKENS = 150_000


def _context(project, member, binding):
    """Allowlisted numbers only: how full a member's session context is."""
    if not binding:
        return None
    try:
        found = runtimes.get(binding.get('runtime') or member.runtime).context(project, member, binding)
    except (OSError, ValueError, AttributeError):
        return None
    if not found:
        return None
    return {'tokens': found['tokens'], 'window': found['window'],
            'heavy': found['tokens'] >= CONTEXT_WARN_TOKENS}


def snapshot(project):
    """Allowlisted fields only: no message bodies, prompts, paths or credentials."""
    result = {'service': SERVICE, 'project': project.name, 'checked_at': store.now(),
              'members': [], 'tasks': [], 'relay': relay.status(project),
              'groups': [{'id': g, 'members': ms} for g, ms in project.groups.items()]}
    try:
        statuses = board.statuses(project)
        result['tasks'] = tasks.list_tasks(project)
    except (OSError, ValueError, sqlite3.Error):
        statuses = {}
        result['source_status'] = 'degraded'
    bindings = project.bindings()
    for member in project.members.values():
        reported = statuses.get(member.id, {})
        cache = read_json(project.runtime_dir / (member.id + '.relay.json'), {}) or {}
        result['members'].append({
            'id': member.id, 'name': member.name, 'runtime': member.runtime,
            'session': 'bound' if member.id in bindings else 'none',
            'state': reported.get('state', 'unknown'), 'task': reported.get('task_id'),
            'note': reported.get('note', ''), 'reported_at': reported.get('updated_at'),
            'context': _context(project, member, bindings.get(member.id)),
            'delivery': {'transport': cache.get('transport'), 'pending': cache.get('pending'),
                         'checked_at': cache.get('checked_at')}})
    console = read_json(project.runtime_dir / 'console.json', {}) or {}
    stop_key = console.get('stop_key')
    result['stop_key'] = stop_key if isinstance(stop_key, str) and len(stop_key) <= 32 else None
    state = shutdown.read_state(project)
    if state:
        result['shutdown'] = {'phase': state.get('phase'), 'requested_at': state.get('requested_at'),
                              'ready': sorted(state.get('ready', {})), 'members': state.get('members', [])}
    return result


# Installable-app files. They hold nothing about the project, so the LAN login
# does not guard them: iOS fetches home-screen icons without credentials.
APP_FILES = {'/manifest.webmanifest': 'application/manifest+json',
             '/apple-touch-icon.png': 'image/png', '/icon-192.png': 'image/png',
             '/icon-512.png': 'image/png'}


def page():
    return resources.files('nerv').joinpath('ui/index.html').read_text(encoding='utf-8')


def app_file(path):
    return resources.files('nerv').joinpath('ui' + path).read_bytes()


def _unique_fields(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError('Duplicate JSON field')
        value[key] = item
    return value


def _lan_address(address):
    return any(address in network for network in LAN_NETWORKS)


def _allowed_hosts(peer, local, lan):
    peer = ipaddress.ip_address(peer)
    local = ipaddress.ip_address(local)
    if local.is_loopback and peer.is_loopback:
        return ('localhost', '127.0.0.1', '[::1]')
    if lan and _lan_address(local) and (_lan_address(peer) or peer.is_loopback):
        return (str(local),)
    return ()


def dashboard_urls(port, lan):
    urls = [f'http://127.0.0.1:{port}']
    if lan:
        try:
            addresses = socket.gethostbyname_ex(socket.gethostname())[2]
        except OSError:
            addresses = []
        ips = sorted({ip for ip in addresses if _lan_address(ipaddress.ip_address(ip))})
        urls.extend(f'http://{ip}:{port}' for ip in ips or ['<LAN-IP>'])
    return ', '.join(urls)


def lan_password_path():
    return Path.home() / NERV_DIR / 'lan-password'


def lan_password(*, new=False):
    """The LAN login password: one per user, shared by every project's dashboard.

    It is created on first use and kept in a file only this user can read, so a
    device that saved it keeps working across restarts. ``new`` replaces it."""
    path = lan_password_path()
    if not new:
        try:
            saved = path.read_text(encoding='ascii').strip()
            if re.fullmatch(r'[A-Za-z0-9_-]{16,128}', saved):
                return saved
        except (OSError, UnicodeError):
            pass
    password = secrets.token_urlsafe(12)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f'.{path.name}.{os.getpid()}.{secrets.token_hex(4)}')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='ascii') as handle:
            handle.write(password + '\n')
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return password


def handler_type(project, *, lan=False):
    members = set(project.members)
    if lan:
        lan_password()  # create it before the first device connects

    class Handler(BaseHTTPRequestHandler):
        server_version = 'nerv'

        def log_message(self, *args):
            pass

        def _send(self, status, content, kind, raw=False):
            self.send_response(status)
            self.send_header('Content-Type', kind)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('X-Frame-Options', 'SAMEORIGIN' if raw else 'DENY')
            if status == 401:
                self.send_header('WWW-Authenticate', 'Basic realm="nerv dashboard"')
            if raw:
                self.send_header('Content-Security-Policy', RAW_POLICY)
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Content-Length', str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def _json(self, status, value):
            self._send(status, json.dumps(value).encode(), 'application/json; charset=utf-8')

        def _allowed(self, write=False):
            try:
                local, port = self.connection.getsockname()[:2]
                names = _allowed_hosts(self.client_address[0], local, lan)
                hosts = {f'{name}:{port}' for name in names}
                if port == 80:
                    hosts.update(names)
                # A tunnel or reverse proxy on this machine would make remote visitors
                # look like localhost, which needs no login. Proxies mark what they forward.
                if any(self.headers.get(name) is not None for name in FORWARDED_HEADERS):
                    return False
                host = self.headers.get('Host', '').lower()
                if len(self.headers.get_all('Host', [])) != 1 or host not in hosts:
                    return False
                if self.headers.get('Sec-Fetch-Site', 'same-origin') not in ('same-origin', 'none'):
                    return False
                origin = self.headers.get('Origin')
                if origin is not None and origin != 'http://' + host:
                    return False
                return not write or (origin == 'http://' + host and self.headers.get('X-Nerv-Chat') == '1')
            except (ValueError, AttributeError):
                return False

        def _via_loopback(self):
            return (ipaddress.ip_address(self.client_address[0]).is_loopback and
                    ipaddress.ip_address(self.connection.getsockname()[0]).is_loopback)

        def _authorize(self, write=False):
            if not self._allowed(write):
                self._json(403, {'error': 'This request requires the dashboard origin'})
                return False
            if lan and not self._via_loopback():
                # Read per request, so a changed password applies without a restart.
                expected = b'Basic ' + base64.b64encode(f'nerv:{lan_password()}'.encode('ascii'))
                auth = self.headers.get('Authorization', '').encode('latin-1')
                if not secrets.compare_digest(auth, expected):
                    self._json(401, {'error': 'Get the LAN login from /lan on the host computer via localhost'})
                    return False
            return True

        def do_GET(self):
            path = urlsplit(self.path).path
            if path in APP_FILES:
                if self._allowed():
                    self._send(200, app_file(path), APP_FILES[path])
                else:
                    self._json(403, {'error': 'This request requires the dashboard origin'})
                return
            if not self._authorize():
                return
            if path == '/':
                self._send(200, page().encode('utf-8'), 'text/html; charset=utf-8')
            elif path == '/lan' and lan and self._via_loopback():
                info = (f'Open the LAN address on your other device.\n{dashboard_urls(self.server.server_port, True)}\n\n'
                        f'Username: nerv\nPassword: {lan_password()}\n\n'
                        'The same login works for every nerv project on this computer; only the port '
                        'differs.\nChange it with `nerv refresh --new-password`.\n')
                self._send(200, info.encode(), 'text/plain; charset=utf-8')
            elif path == '/status.json':
                self._json(200, snapshot(project))
            elif path == '/api/chat':
                self._chat_history()
            elif path == '/api/task':
                self._task()
            elif path == '/api/files':
                self._files()
            elif path.startswith('/raw/'):
                self._raw(path[len('/raw/'):])
            else:
                self._json(404, {'error': 'Not found'})

        def _chat_history(self):
            try:
                query = parse_qs(urlsplit(self.path).query, keep_blank_values=True, max_num_fields=4)
                if set(query) - {'after', 'limit', 'since', 'until'} or any(len(v) != 1 for v in query.values()):
                    raise ValueError()
                period = {key: query[key][0] for key in ('since', 'until') if key in query}
                if any(not re.fullmatch(r'[0-9TZ:.+-]{10,40}', value) for value in period.values()):
                    raise ValueError()
                after, limit = query.get('after', [None])[0], query.get('limit', ['100'])[0]
                if (after is not None and not re.fullmatch(r'[0-9]{1,18}', after)) or \
                        not re.fullmatch(r'[0-9]{1,3}', limit):
                    raise ValueError()
                result = chat.history(project, after=None if after is None else int(after),
                                      limit=int(limit), **period)
            except ValueError:
                self._json(400, {'error': 'Invalid chat query'})
                return
            except (OSError, sqlite3.Error):
                self._json(503, {'error': 'Board unavailable'})
                return
            self._json(200, result)

        def _task(self):
            try:
                query = parse_qs(urlsplit(self.path).query, keep_blank_values=True, max_num_fields=1)
                if set(query) != {'id'} or len(query['id']) != 1:
                    raise ValueError()
                task_id = query['id'][0]
                if not tasks.TASK_ID.fullmatch(task_id):
                    raise ValueError()
            except ValueError:
                self._json(400, {'error': 'Invalid task id'})
                return
            try:
                self._json(200, tasks.detail(project, task_id))
            except ValueError:
                self._json(404, {'error': 'Unknown task'})
            except (OSError, sqlite3.Error):
                self._json(503, {'error': 'Board unavailable'})

        def _files(self):
            try:
                query = parse_qs(urlsplit(self.path).query, keep_blank_values=True, max_num_fields=1)
                if set(query) - {'path'} or any(len(v) != 1 for v in query.values()):
                    raise explorer.NotAllowed()
                self._json(200, explorer.list_dir(project, query.get('path', [''])[0]))
            except (explorer.NotAllowed, ValueError):
                self._json(400, {'error': 'Invalid path'})
            except (FileNotFoundError, NotADirectoryError):
                self._json(404, {'error': 'Not found'})
            except OSError:
                self._json(503, {'error': 'Folder unavailable'})

        def _raw(self, encoded):
            try:
                content, kind = explorer.read_file(project, unquote(encoded, errors='strict'))
            except explorer.TooLarge:
                self._json(413, {'error': 'File too large to preview'})
                return
            except (explorer.NotAllowed, ValueError):
                self._json(400, {'error': 'Invalid path'})
                return
            except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
                self._json(404, {'error': 'Not found'})
                return
            except OSError:
                self._json(503, {'error': 'File unavailable'})
                return
            self._send(200, content, kind, raw=True)

        def do_POST(self):
            self.close_connection = True
            if urlsplit(self.path).path != '/api/chat':
                self._json(404, {'error': 'Not found'})
                return
            if not self._authorize(write=True):
                return
            if self.headers.get_content_type() != 'application/json':
                self._json(415, {'error': 'Use application/json'})
                return
            lengths = self.headers.get_all('Content-Length', [])
            if len(lengths) != 1 or not re.fullmatch(r'[0-9]{1,10}', lengths[0]) \
                    or self.headers.get('Transfer-Encoding'):
                self._json(411, {'error': 'Content-Length is required'})
                return
            length = int(lengths[0])
            if length > BODY_LIMIT:
                self._json(413, {'error': 'Message too large'})
                return
            try:
                self.connection.settimeout(5)
                body = self.rfile.read(length)
                value = json.loads(body.decode('utf-8'), object_pairs_hook=_unique_fields)
                if not isinstance(value, dict) or set(value) - {'to', 'text', 'reply_to', 'client_id'}:
                    raise ValueError()
                to = value.get('to')
                if (not isinstance(to, list) or not to or len(set(to)) != len(to)
                        or any(not isinstance(x, str) or x not in members for x in to)):
                    raise ValueError()
                for field in ('reply_to', 'client_id'):
                    if value.get(field) is not None and (not isinstance(value[field], str) or
                                                         not re.fullmatch(r'[A-Za-z0-9._:-]{1,128}', value[field])):
                        raise ValueError()
                if value.get('client_id') is not None:
                    uuid.UUID(value['client_id'])
                message = chat.send(project, 'user', to, value.get('text'),
                                    reply_to=value.get('reply_to'), client_id=value.get('client_id'))
            except TimeoutError:
                self._json(408, {'error': 'Request timed out'})
                return
            except (ValueError, RecursionError, UnicodeError):
                self._json(400, {'error': 'Invalid chat message'})
                return
            except (OSError, sqlite3.Error):
                self._json(503, {'error': 'Board unavailable'})
                return
            self._json(201, {'message': message})

    return Handler


def serve(project, port=8765, host='127.0.0.1', *, lan=False):
    if lan:
        host = '0.0.0.0'
    elif not ipaddress.ip_address(host).is_loopback:
        raise ValueError('The dashboard only binds to a loopback address')
    server = ThreadingHTTPServer((host, port), handler_type(project, lan=lan))
    print(f'nerv dashboard: {dashboard_urls(server.server_port, lan)}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
