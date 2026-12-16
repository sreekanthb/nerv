import base64
import http.client
import json
import threading
import uuid
from http.server import ThreadingHTTPServer

import pytest

from nerv import tasks, web


@pytest.fixture
def server(project, request):
    handler = web.handler_type(project, lan=getattr(request, 'param', False))
    httpd = ThreadingHTTPServer(('127.0.0.1', 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


def request(server, method, path, body=None, headers=None):
    port = server.server_address[1]
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    payload = None if body is None else json.dumps(body).encode()
    base = {'Host': f'127.0.0.1:{port}'}
    if payload is not None:
        base['Content-Type'] = 'application/json'
    connection.request(method, path, body=payload, headers={**base, **(headers or {})})
    response = connection.getresponse()
    data = response.read()
    connection.close()
    return response.status, data


def test_page_and_status(project, server):
    tasks.set_task(project, 'lead', title='Parser', assignee='builder')
    status, page = request(server, 'GET', '/')
    assert status == 200 and b'NERV' in page
    status, data = request(server, 'GET', '/status.json')
    snapshot = json.loads(data)
    assert snapshot['project'] == 'app'
    assert [m['id'] for m in snapshot['members']] == ['lead', 'builder', 'reviewer']
    assert snapshot['tasks'][0]['title'] == 'Parser'


def test_chat_post_requires_same_origin_and_header(project, server):
    port = server.server_address[1]
    origin = f'http://127.0.0.1:{port}'
    body = {'to': ['builder'], 'text': 'hello', 'client_id': str(uuid.uuid4())}
    assert request(server, 'POST', '/api/chat', body, {'Origin': origin})[0] == 403
    assert request(server, 'POST', '/api/chat', body,
                   {'Origin': 'http://evil.test', 'X-Nerv-Chat': '1'})[0] == 403
    status, data = request(server, 'POST', '/api/chat', body, {'Origin': origin, 'X-Nerv-Chat': '1'})
    assert status == 201 and json.loads(data)['message']['sender'] == 'user'
    status, data = request(server, 'GET', '/api/chat')
    assert json.loads(data)['messages'][0]['body'] == 'hello'


def test_chat_rejects_unknown_recipients_and_fields(project, server):
    origin = f'http://127.0.0.1:{server.server_address[1]}'
    headers = {'Origin': origin, 'X-Nerv-Chat': '1'}
    assert request(server, 'POST', '/api/chat', {'to': ['ghost'], 'text': 'x'}, headers)[0] == 400
    assert request(server, 'POST', '/api/chat', {'to': ['lead'], 'text': 'x', 'as': 'lead'}, headers)[0] == 400


def test_wrong_host_is_refused(project, server):
    assert request(server, 'GET', '/status.json', headers={'Host': 'evil.test'})[0] == 403


@pytest.mark.parametrize('peer, local, lan, expected', [
    ('192.168.4.3', '192.168.4.2', True, ('192.168.4.2',)),
    ('192.168.4.3', '192.168.4.2', False, ()),
    ('8.8.8.8', '192.168.4.2', True, ()),
    ('192.168.4.3', '8.8.8.8', True, ()),
    ('192.168.4.3', '127.0.0.1', True, ()),
    ('100.101.102.103', '100.64.0.7', True, ('100.64.0.7',)),
    ('100.101.102.103', '100.64.0.7', False, ()),
])
def test_lan_host_matches_the_receiving_interface(peer, local, lan, expected):
    assert web._allowed_hosts(peer, local, lan) == expected


@pytest.mark.parametrize('server', [True], indirect=True)
def test_lan_login_protects_reads_and_chat(server, monkeypatch):
    status, info = request(server, 'GET', '/lan')
    assert status == 200
    password = next(line.removeprefix('Password: ') for line in info.decode().splitlines()
                    if line.startswith('Password: '))
    auth = {'Authorization': 'Basic ' + base64.b64encode(f'nerv:{password}'.encode()).decode()}
    monkeypatch.setattr(server.RequestHandlerClass, '_via_loopback', lambda self: False)
    for path in ('/', '/status.json', '/api/files', '/raw/README.md', '/api/chat', '/lan'):
        assert request(server, 'GET', path)[0] == 401
    assert request(server, 'GET', '/', headers={'Authorization': 'Basic invalid'})[0] == 401
    assert request(server, 'GET', '/lan', headers=auth)[0] == 404
    assert request(server, 'GET', '/status.json', headers=auth)[0] == 200
    body = {'to': ['builder'], 'text': 'Hello from the LAN'}
    headers = {'Origin': f'http://127.0.0.1:{server.server_port}', 'X-Nerv-Chat': '1'}
    assert request(server, 'POST', '/api/chat', body, headers)[0] == 401
    assert request(server, 'POST', '/api/chat', body, auth)[0] == 403
    assert request(server, 'POST', '/api/chat', body, {**auth, **headers})[0] == 201


def explorer_files(project):
    root = project.root
    (root / 'docs').mkdir()
    (root / 'docs' / 'guide.md').write_text('# Guide\n')
    (root / 'site.html').write_text('<h1>Hi</h1><script>alert(1)</script>')
    (root / '.env').write_text('SECRET=1')
    (root / '.git').mkdir()
    (root / '.git' / 'config').write_text('[core]')
    (root.parent / 'secret.txt').write_text('nope')
    (root / 'outside').symlink_to(root.parent)
    return root


def test_explorer_lists_visible_files_only(project, server):
    explorer_files(project)
    status, data = request(server, 'GET', '/api/files')
    names = [e['name'] for e in json.loads(data)['entries']]
    assert status == 200 and 'docs' in names and 'site.html' in names
    assert not {'.env', '.git', 'outside'} & set(names)
    assert '.nerv' in names
    status, data = request(server, 'GET', '/api/files?path=.nerv')
    assert 'state' not in [e['name'] for e in json.loads(data)['entries']]
    status, data = request(server, 'GET', '/api/files?path=docs')
    assert [e['path'] for e in json.loads(data)['entries']] == ['docs/guide.md']


def test_explorer_serves_files_in_a_script_free_sandbox(project, server):
    explorer_files(project)
    port = server.server_address[1]
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    connection.request('GET', '/raw/site.html', headers={'Host': f'127.0.0.1:{port}'})
    response = connection.getresponse()
    assert response.status == 200 and b'<h1>Hi</h1>' in response.read()
    policy = response.getheader('Content-Security-Policy')
    assert policy.startswith('sandbox ') and 'allow-scripts' not in policy and "script-src 'none'" in policy
    assert response.getheader('X-Frame-Options') == 'SAMEORIGIN'
    connection.close()
    status, data = request(server, 'GET', '/raw/docs/guide.md')
    assert status == 200 and data == b'# Guide\n'
    assert request(server, 'GET', '/status.json')[0] == 200


@pytest.mark.parametrize('path', ['/raw/.env', '/raw/.git/config', '/raw/../app/site.html',
                                  '/raw/%2e%2e/app/site.html', '/raw/outside/secret.txt',
                                  '/raw/.nerv/state/sessions.json', '/raw/docs', '/raw/missing.md',
                                  # Case-insensitive filesystems open these as .env and .git.
                                  '/raw/.ENV', '/raw/.GIT/config', '/raw/.Nerv/State/sessions.json'])
def test_explorer_refuses_private_and_outside_paths(project, server, path):
    explorer_files(project)
    assert request(server, 'GET', path)[0] in (400, 404)


def test_explorer_hides_git_ignored_files(project, server):
    import subprocess
    root = explorer_files(project)
    subprocess.run(['git', 'init', '-q', str(root)], check=True)
    (root / '.gitignore').write_text('build/\n*.log\n')
    (root / 'build').mkdir()
    (root / 'build' / 'out.html').write_text('x')
    (root / 'debug.log').write_text('x')
    names = [e['name'] for e in json.loads(request(server, 'GET', '/api/files')[1])['entries']]
    assert 'build' not in names and 'debug.log' not in names
    assert request(server, 'GET', '/raw/build/out.html')[0] == 404
    # A link that is not ignored itself must not expose an ignored file.
    (root / 'shortcut.html').symlink_to(root / 'build' / 'out.html')
    assert request(server, 'GET', '/raw/shortcut.html')[0] == 404


def test_proxied_requests_are_refused(server):
    """A tunnel on this machine must not turn remote visitors into trusted localhost."""
    for header in ('X-Forwarded-For', 'Forwarded', 'X-Real-IP'):
        assert request(server, 'GET', '/status.json', headers={header: '203.0.113.9'})[0] == 403
    assert request(server, 'GET', '/status.json')[0] == 200


def test_task_page_has_history_links_and_messages(project, server):
    from nerv import board
    tasks.set_task(project, 'lead', title='Parser', assignee='builder', next_action='Handle unicode')
    tasks.set_task(project, 'lead', title='Lexer', assignee='builder', parent='T-1')
    tasks.set_task(project, 'lead', 'T-1', depends_on=['T-2'])
    tasks.set_task(project, 'builder', 'T-1', status_value='in_progress')
    board.report(project, 'builder', 'busy', task='T-1', note='writing tests')
    status, data = request(server, 'GET', '/api/task?id=T-1')
    task = json.loads(data)
    assert status == 200 and task['next_action'] == 'Handle unicode'
    assert task['created_by'] == 'lead' and len(task['history']) == 3
    assert task['depends_on'][0]['id'] == 'T-2' and task['working'][0]['member'] == 'builder'
    child = json.loads(request(server, 'GET', '/api/task?id=T-2')[1])
    assert child['parent']['id'] == 'T-1' and child['dependents'][0]['id'] == 'T-1'
    offers = [m for m in child['messages'] if m['kind'] == 'task']
    assert offers and offers[0]['to'] == ['builder'] and offers[0]['seen_by'] == []
    assert request(server, 'GET', '/api/task?id=T-9')[0] == 404
    assert request(server, 'GET', '/api/task?id=../x')[0] == 400
    assert request(server, 'GET', '/api/task')[0] == 400


def test_status_includes_the_stop_key(project, server):
    from nerv.project import atomic_json
    assert json.loads(request(server, 'GET', '/status.json')[1])['stop_key'] is None
    atomic_json(project.runtime_dir / 'console.json', {'port': 1, 'session': 's', 'stop_key': 'C-b Q'})
    assert json.loads(request(server, 'GET', '/status.json')[1])['stop_key'] == 'C-b Q'


def test_demo_project_seeds(tmp_path):
    """examples/demo must keep working as nerv changes (it is used for screenshots)."""
    import os
    import shutil
    import subprocess
    import sys
    from pathlib import Path
    from nerv import project as projects
    source = Path(__file__).resolve().parents[1] / 'examples' / 'demo'
    demo = tmp_path / 'demo'
    shutil.copytree(source, demo, ignore=shutil.ignore_patterns('state'))
    env = dict(os.environ, PYTHONPATH=str(Path(web.__file__).resolve().parents[1]), NERV_COMMAND='nerv')
    result = subprocess.run([sys.executable, str(demo / 'seed.py')], env=env, capture_output=True,
                            text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    project = projects.load(demo)
    statuses = {t['status'] for t in tasks.list_tasks(project)}
    assert {'done', 'in_progress', 'review', 'ready', 'proposed'} <= statuses
    assert tasks.detail(project, 'T-5')['messages']


@pytest.mark.parametrize('server', [True], indirect=True)
def test_app_manifest_and_icons_install_without_the_lan_login(server, monkeypatch):
    monkeypatch.setattr(server.RequestHandlerClass, '_via_loopback', lambda self: False)
    status, data = request(server, 'GET', '/manifest.webmanifest')
    manifest = json.loads(data)
    assert status == 200 and manifest['display'] == 'standalone'
    for icon in manifest['icons'] + [{'src': '/apple-touch-icon.png'}]:
        status, data = request(server, 'GET', icon['src'])
        assert status == 200 and data.startswith(b'\x89PNG')
    assert request(server, 'GET', '/')[0] == 401
    assert request(server, 'GET', '/manifest.webmanifest', headers={'Host': 'evil.example'})[0] == 403


def test_lan_password_is_shared_kept_and_replaceable(project, private_lan_password):
    first = web.lan_password()
    assert web.lan_password() == first and len(first) >= 16
    assert private_lan_password.stat().st_mode & 0o777 == 0o600
    web.handler_type(project, lan=True)  # another project's dashboard reuses it
    assert web.lan_password() == first
    assert web.lan_password(new=True) != first
    private_lan_password.write_text('short')
    assert len(web.lan_password()) >= 16  # an unusable file is replaced


@pytest.mark.parametrize('server', [True], indirect=True)
def test_a_new_lan_password_applies_without_a_restart(server, monkeypatch):
    monkeypatch.setattr(server.RequestHandlerClass, '_via_loopback', lambda self: False)
    login = lambda: {'Authorization': 'Basic ' + base64.b64encode(
        f'nerv:{web.lan_password()}'.encode()).decode()}
    old = login()
    assert request(server, 'GET', '/status.json', headers=old)[0] == 200
    web.lan_password(new=True)
    assert request(server, 'GET', '/status.json', headers=old)[0] == 401
    assert request(server, 'GET', '/status.json', headers=login())[0] == 200


def test_chat_api_serves_one_day(project, server):
    from nerv import chat
    chat.send(project, 'user', ['lead'], 'Hello today')
    query = '/api/chat?since=2000-01-01T00:00:00.000Z&until=2999-01-01T00:00:00.000Z&after=0&limit=100'
    status, data = request(server, 'GET', query)
    result = json.loads(data)
    assert status == 200 and [m['body'] for m in result['messages']] == ['Hello today']
    assert result['latest'] == result['cursor'] and result['earlier'] is None
    assert json.loads(request(server, 'GET', '/api/chat?since=2999-01-01T00:00:00Z')[1])['messages'] == []
    for bad in ('since=yesterday', 'since=2026-01-01T00:00:00', 'until=2026-13-01T00:00:00Z'):
        assert request(server, 'GET', '/api/chat?' + bad)[0] == 400


def test_status_reports_context_size_and_flags_heavy_sessions(project, server, monkeypatch):
    from nerv.runtimes import claude, codex
    project.save_binding('builder', {'runtime': 'codex', 'thread': 'x'})
    project.save_binding('lead', {'runtime': 'claude', 'thread': 'y'})
    monkeypatch.setattr(codex, 'context', lambda p, m, b: {'tokens': 205000, 'window': 258400})
    monkeypatch.setattr(claude, 'context', lambda p, m, b: {'tokens': 40000, 'window': None})
    members = {m['id']: m['context'] for m in json.loads(request(server, 'GET', '/status.json')[1])['members']}
    assert members['builder'] == {'tokens': 205000, 'window': 258400, 'heavy': True}
    assert members['lead'] == {'tokens': 40000, 'window': None, 'heavy': False}
    assert members['reviewer'] is None  # no session yet
