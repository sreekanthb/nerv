"""Local dashboard: team status, task board, chat and a read-only file explorer
on 127.0.0.1 only.

The browser can read status and send chats as ``user``; it can never act as a
member. Requests are checked for a loopback client, an exact Host header and a
same-origin Origin; chat writes also need a custom header (CSRF guard). Project
files are served under ``/raw/`` with a CSP sandbox that blocks every script, so
HTML and SVG files render as static pages.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
import ipaddress
import json
import re
import sqlite3
from urllib.parse import parse_qs, unquote, urlsplit
import uuid

from nerv import board, chat, explorer, relay, shutdown, store, tasks
from nerv.project import read_json

BODY_LIMIT = 65536
SERVICE = 'nerv-dashboard'
RAW_POLICY = ("sandbox allow-same-origin allow-popups; default-src 'none'; script-src 'none'; "
              "img-src 'self' data: https:; style-src 'self' 'unsafe-inline' https:; "
              "font-src 'self' data: https:; media-src 'self' data:; frame-ancestors 'self'")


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


def page():
    return resources.files('nerv').joinpath('ui/index.html').read_text(encoding='utf-8')


def _unique_fields(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError('Duplicate JSON field')
        value[key] = item
    return value


def handler_type(project):
    members = set(project.members)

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
                if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                    return False
                port = self.server.server_address[1]
                hosts = {f'{h}:{port}' for h in ('127.0.0.1', 'localhost', '[::1]')}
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

        def do_GET(self):
            path = urlsplit(self.path).path
            if not self._allowed():
                self._json(403, {'error': 'The dashboard only serves its own local origin'})
                return
            if path == '/':
                self._send(200, page().encode('utf-8'), 'text/html; charset=utf-8')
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
                query = parse_qs(urlsplit(self.path).query, keep_blank_values=True, max_num_fields=2)
                if set(query) - {'after', 'limit'} or any(len(v) != 1 for v in query.values()):
                    raise ValueError()
                after, limit = query.get('after', [None])[0], query.get('limit', ['100'])[0]
                if (after is not None and not re.fullmatch(r'[0-9]{1,18}', after)) or \
                        not re.fullmatch(r'[0-9]{1,3}', limit):
                    raise ValueError()
                result = chat.history(project, after=None if after is None else int(after), limit=int(limit))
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
            if not self._allowed(write=True):
                self._json(403, {'error': 'Chat requires the local dashboard origin'})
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


def serve(project, port=8765, host='127.0.0.1'):
    if not ipaddress.ip_address(host).is_loopback:
        raise ValueError('The dashboard only binds to a loopback address')
    server = ThreadingHTTPServer((host, port), handler_type(project))
    print(f'nerv dashboard: http://{host}:{server.server_port}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
