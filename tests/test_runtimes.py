import base64
import hashlib
import json
import os
import shutil
import socket
import struct
import tempfile
import threading
import uuid

import pytest

from nerv.runtimes import claude, codex, opencode

THREAD = '00000000-0000-4000-8000-000000000001'


def _read_exact(sock, length):
    data = b''
    while len(data) < length:
        chunk = sock.recv(length - len(data))
        if not chunk:
            raise EOFError
        data += chunk
    return data


def _read_frame(sock):
    first, second = _read_exact(sock, 2)
    length = second & 127
    if length == 126:
        length = struct.unpack('!H', _read_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack('!Q', _read_exact(sock, 8))[0]
    mask = _read_exact(sock, 4)
    payload = _read_exact(sock, length)
    return bytes(b ^ mask[i % 4] for i, b in enumerate(payload))


def _frame(value):
    payload = json.dumps(value).encode()
    size = bytes([len(payload)]) if len(payload) < 126 else b'\x7e' + struct.pack('!H', len(payload))
    return bytes([0x81]) + size + payload


class FakeAppServer:
    """Minimal Codex app-server: WebSocket upgrade plus scripted JSON-RPC results."""

    def __init__(self, handlers):
        self.dir = tempfile.mkdtemp(prefix='nerv-', dir='/tmp')
        self.path = os.path.join(self.dir, 's.sock')
        self.handlers, self.calls = handlers, []
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(self.path)
        self.server.listen(4)
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        with conn:
            request = b''
            while not request.endswith(b'\r\n\r\n'):
                request += conn.recv(1)
            key = [line.split(':', 1)[1].strip() for line in request.decode().split('\r\n')
                   if line.lower().startswith('sec-websocket-key')][0]
            accept = base64.b64encode(hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11')
                                                   .encode()).digest()).decode()
            conn.sendall(('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n'
                          f'Connection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n').encode())
            try:
                while True:
                    message = json.loads(_read_frame(conn))
                    if 'id' not in message:
                        continue
                    self.calls.append((message['method'], message.get('params')))
                    handler = self.handlers.get(message['method'], lambda p: {})
                    result = handler(message.get('params'))
                    reply = ({'id': message['id'], 'error': result['error']} if 'error' in result
                             else {'id': message['id'], 'result': result})
                    conn.sendall(_frame(reply))
            except (EOFError, OSError, ValueError):
                return

    def close(self):
        self.server.close()
        shutil.rmtree(self.dir, ignore_errors=True)


@pytest.fixture
def fake_codex(project, monkeypatch):
    servers = []

    def make(handlers):
        server = FakeAppServer(handlers)
        servers.append(server)
        monkeypatch.setattr(codex, 'socket_path', lambda member: __import__('pathlib').Path(server.path))
        monkeypatch.setattr(codex, 'ensure_daemon', lambda member: 'existing')
        return server
    yield make
    for server in servers:
        server.close()


def test_codex_provision_creates_and_names_a_thread(project, fake_codex):
    server = fake_codex({'thread/start': lambda p: {'thread': {'id': THREAD}}})
    member = project.members['builder']
    binding = codex.provision(project, member, None)
    assert binding['thread'] == THREAD and binding['fresh'] is True
    methods = [m for m, _ in server.calls]
    assert methods == ['initialize', 'thread/start', 'thread/name/set']
    start = server.calls[1][1]
    assert start['cwd'] == str(project.root) and '`builder`' in start['developerInstructions']


def test_codex_provision_reuses_a_known_thread(project, fake_codex):
    server = fake_codex({'thread/read': lambda p: {'thread': {'id': p['threadId'], 'status': {'type': 'idle'}}}})
    member = project.members['builder']
    existing = {'runtime': 'codex', 'thread': THREAD, 'remote': codex.remote(member)}
    binding = codex.provision(project, member, existing)
    assert binding['fresh'] is False and 'thread/start' not in [m for m, _ in server.calls]


def test_codex_inspect_and_interrupt(project, fake_codex):
    state = {'queued': ['q1'], 'status': 'active'}
    server = fake_codex({
        'thread/queue/list': lambda p: {'data': [{'id': i} for i in state['queued']], 'nextCursor': None},
        'thread/read': lambda p: {'thread': {'id': THREAD, 'status': {'type': state['status']}}},
        'thread/turns/list': lambda p: {'data': [{'id': 'turn-1', 'status': 'inProgress'}]},
        'thread/queue/delete': lambda p: state['queued'].remove(p['queuedSubmissionId']) or {'deleted': True},
        'turn/interrupt': lambda p: state.update(status='idle') or {},
    })
    member = project.members['builder']
    binding = {'runtime': 'codex', 'thread': THREAD, 'remote': 'unix://' + server.path}
    before = codex.inspect(project, member, binding)
    assert before['state'] == 'active' and before['active_turn_id'] == 'turn-1'
    after = codex.interrupt(project, member, binding)
    assert after['state'] == 'idle'
    assert ('turn/interrupt', {'threadId': THREAD, 'turnId': 'turn-1'}) in server.calls


def test_codex_never_answers_server_requests(project, fake_codex):
    server = fake_codex({})
    member = project.members['builder']
    binding = {'runtime': 'codex', 'thread': THREAD, 'remote': 'unix://' + server.path}
    with pytest.raises(codex.SessionControlError):
        codex.inspect(project, member, dict(binding, remote='unix:///nonexistent/x.sock'))


def test_codex_launch_and_deliver_commands(project, monkeypatch):
    member = project.members['builder']
    binding = {'thread': THREAD, 'remote': 'unix:///tmp/x.sock'}
    argv, env = codex.launch(project, member, binding, fresh=True)
    assert argv[:3] == ['codex', 'resume', THREAD] and '--remote' in argv
    assert env['CODEX_HOME']
    seen = {}
    monkeypatch.setattr(codex.subprocess, 'run', lambda cmd, **kw: seen.update(cmd=cmd))
    codex.deliver(project, member, binding, 'wake up')
    assert seen['cmd'][:4] == ['codex', 'queue', '--thread', THREAD]


def test_claude_session_lifecycle(project, monkeypatch):
    member = project.members['lead']
    binding = claude.provision(project, member, None)
    uuid.UUID(binding['thread'])
    argv, _ = claude.launch(project, member, binding, fresh=True)
    assert argv[:3] == ['claude', '--session-id', binding['thread']]
    argv, _ = claude.launch(project, member, binding, fresh=False)
    assert argv[1] == '--resume'
    typed = []
    monkeypatch.setattr(claude, '_window_alive', lambda p, m: True)
    monkeypatch.setattr(claude.tmux, 'send_text', lambda s, w, text: typed.append(text))
    claude.record_state(project, member, 'busy')
    claude.deliver(project, member, binding, 'wake')
    assert typed == []  # never type into a busy session
    claude.record_state(project, member, 'idle')
    claude.deliver(project, member, binding, 'wake')
    assert typed == ['wake'] and claude._state(project, member) == 'busy'


def test_claude_deliver_fails_without_window(project, monkeypatch):
    monkeypatch.setattr(claude, '_window_alive', lambda p, m: False)
    with pytest.raises(OSError):
        claude.deliver(project, project.members['lead'], {'thread': 'x'}, 'wake')


def test_opencode_endpoint_must_be_loopback():
    assert opencode._endpoint('http://127.0.0.1:4096') == ('127.0.0.1', 4096)
    for bad in ('http://10.0.0.1:4096', 'https://127.0.0.1:1', 'http://127.0.0.1:1/x', 'http://127.0.0.1'):
        with pytest.raises(opencode.SessionControlError):
            opencode._endpoint(bad)


def test_opencode_provision_picks_a_session_id(project, monkeypatch):
    monkeypatch.setattr(opencode, 'ensure_service', lambda cwd, service_file=None: 'http://127.0.0.1:4096')
    exists = {'value': False}
    monkeypatch.setattr(opencode, '_exists', lambda binding: exists['value'])
    member = project.members['builder']
    binding = opencode.provision(project, member, None)
    assert opencode.SESSION_ID.fullmatch(binding['thread']) and binding['fresh']
    argv, _ = opencode.launch(project, member, binding, fresh=True)
    assert binding['started'] is True and argv[-1] == str(project.root)
    exists['value'] = True
    again = opencode.provision(project, member, binding)
    assert again['thread'] == binding['thread'] and again['fresh'] is False
    exists['value'] = False
    with pytest.raises(opencode.SessionMissing, match='will not replace it'):
        opencode.provision(project, member, binding)


def test_codex_never_replaces_a_lost_thread(project, fake_codex):
    server = fake_codex({'thread/read': lambda p: {'error': {'code': -32600, 'message': 'no such thread'}}})
    member = project.members['builder']
    binding = {'runtime': 'codex', 'thread': THREAD, 'remote': codex.remote(member)}
    with pytest.raises(codex.SessionMissing, match='sessions attach builder'):
        codex.provision(project, member, binding)
    assert 'thread/start' not in [m for m, _ in server.calls]


def test_codex_account_change_is_reported_not_replaced(project, fake_codex):
    fake_codex({})
    member = project.members['builder']
    binding = {'runtime': 'codex', 'thread': THREAD, 'remote': 'unix:///elsewhere.sock'}
    with pytest.raises(codex.SessionMissing, match='another Codex account'):
        codex.provision(project, member, binding)


def test_codex_attach_checks_thread_and_directory(project, fake_codex):
    cwd = {'value': str(project.root)}
    fake_codex({'thread/read': lambda p: {'thread': {'id': p['threadId'], 'cwd': cwd['value']}}})
    member = project.members['builder']
    binding = codex.attach(project, member, THREAD)
    assert binding['thread'] == THREAD and binding['started'] is True
    cwd['value'] = '/somewhere/else'
    with pytest.raises(ValueError, match='runs in /somewhere/else'):
        codex.attach(project, member, THREAD)
    with pytest.raises(ValueError, match='UUID'):
        codex.attach(project, member, 'not-a-thread')


def test_claude_started_session_without_transcript_is_an_error(project):
    member = project.members['lead']
    binding = claude.provision(project, member, None)
    claude.launch(project, member, binding, fresh=True)  # marks it started
    with pytest.raises(claude.SessionMissing):
        claude.provision(project, member, binding)


def test_member_cwd_moves_the_session_and_adds_board_access(project, tmp_path):
    from dataclasses import replace
    elsewhere = tmp_path / 'other-repo'
    elsewhere.mkdir()
    member = replace(project.members['builder'], cwd=str(elsewhere))
    argv, _ = codex.launch(project, member, {'thread': THREAD, 'remote': 'unix:///x'}, fresh=False)
    assert argv[argv.index('-C') + 1] == str(elsewhere)
    assert argv[argv.index('--add-dir') + 1] == str(project.state_dir)
    from nerv import prompts
    assert f'--root {project.root}' in prompts.wake(project, member, [])
    lead = replace(project.members['lead'], cwd=str(elsewhere))
    argv, _ = claude.launch(project, lead, {'thread': str(uuid.uuid4())}, fresh=True)
    assert argv[argv.index('--add-dir') + 1] == str(project.state_dir)


def test_codex_control_socket_follows_codex_symlink(tmp_path, monkeypatch):
    import os
    import shutil
    import socket as sockets
    import tempfile
    from pathlib import Path
    from types import SimpleNamespace
    from nerv.runtimes import codex
    short = Path(tempfile.mkdtemp(dir='/tmp'))  # AF_UNIX paths are short on macOS
    try:
        os.chmod(short, 0o700)
        home = tmp_path / 'codex'
        (home / 'app-server-control').mkdir(parents=True)
        link = home / 'app-server-control' / 'app-server-control.sock'
        member = SimpleNamespace(codex_home=str(home))
        assert codex.control_socket(member) is None
        target = short / 'd'
        server = sockets.socket(sockets.AF_UNIX, sockets.SOCK_STREAM)
        server.bind(str(target))
        link.symlink_to(target)
        assert codex.control_socket(member) == target.resolve()
        assert codex.ensure_daemon(member) == 'existing'
        server.close()
        target.unlink()
        assert codex.control_socket(member) is None  # dangling: the daemon is gone
        target.write_text('not a socket')
        with pytest.raises(codex.SessionControlError, match='invalid_socket_path'):
            codex.control_socket(member)
        target.unlink()
        server = sockets.socket(sockets.AF_UNIX, sockets.SOCK_STREAM)
        server.bind(str(target))
        os.chmod(short, 0o777)  # others could swap the socket
        with pytest.raises(codex.SessionControlError, match='invalid_socket_path'):
            codex.control_socket(member)
        server.close()
    finally:
        shutil.rmtree(short, ignore_errors=True)


def test_context_size_is_read_from_the_newest_model_call(project, tmp_path, monkeypatch):
    import json
    from nerv.runtimes import claude, codex, opencode
    builder, lead = project.members['builder'], project.members['lead']
    thread = '00000000-0000-4000-8000-0000000000aa'
    home = tmp_path / 'codex-home'
    log = home / 'sessions' / '2026' / f'rollout-x-{thread}.jsonl'
    log.parent.mkdir(parents=True)
    count = lambda tokens: json.dumps({'type': 'event_msg', 'payload': {'type': 'token_count', 'info': {
        'last_token_usage': {'input_tokens': tokens}, 'model_context_window': 258400}}})
    log.write_text('\n'.join([count(90000), 'not json', count(205000), count(0)]) + '\n')
    monkeypatch.setattr(codex, 'home', lambda member: home)
    assert codex.context(project, builder, {'thread': thread}) == {'tokens': 205000, 'window': 258400}
    assert codex.context(project, builder, {'thread': '00000000-0000-4000-8000-0000000000bb'}) is None

    transcript = tmp_path / 'claude.jsonl'
    reply = lambda usage, side=False: json.dumps({'type': 'assistant', 'isSidechain': side,
                                                  'message': {'usage': usage}})
    transcript.write_text('\n'.join([
        reply({'input_tokens': 2, 'cache_read_input_tokens': 348000, 'cache_creation_input_tokens': 100}),
        reply({'input_tokens': 5, 'cache_read_input_tokens': 9000}, side=True)]) + '\n')
    monkeypatch.setattr(claude, 'transcript', lambda p, m, s: transcript)
    assert claude.context(project, lead, {'thread': thread}) == {'tokens': 348102, 'window': None}
    assert opencode.context(project, lead, {}) is None
