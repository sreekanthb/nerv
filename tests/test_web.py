import http.client
import json
import threading
import uuid
from http.server import ThreadingHTTPServer

import pytest

from nerv import tasks, web


@pytest.fixture
def server(project):
    httpd = ThreadingHTTPServer(('127.0.0.1', 0), web.handler_type(project))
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
