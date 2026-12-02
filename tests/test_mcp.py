import io
import json

from nerv import board, mcp, tasks


def call(server, name, arguments=None, request_id=1):
    response = server.handle({'jsonrpc': '2.0', 'id': request_id, 'method': 'tools/call',
                              'params': {'name': name, 'arguments': arguments or {}}})
    result = response['result']
    text = result['content'][0]['text']
    return result['isError'], (text if result['isError'] else json.loads(text))


def test_handshake_and_tool_list(project):
    server = mcp.Server(project, 'builder')
    init = server.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
                          'params': {'protocolVersion': '2025-06-18'}})
    assert init['result']['serverInfo']['name'] == 'nerv'
    names = {t['name'] for t in server.handle({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})['result']['tools']}
    assert {'brief', 'inbox', 'ack', 'set_task', 'claim_task'} <= names
    assert server.handle({'jsonrpc': '2.0', 'method': 'notifications/initialized'}) is None


def test_inbox_ack_and_tasks_through_mcp(project):
    mid = board.send(project, 'lead', 'builder', 'Review the plan')
    server = mcp.Server(project, 'builder')
    error, inbox = call(server, 'inbox')
    assert not error and inbox[0]['id'] == mid
    error, _ = call(server, 'ack', {'message_id': mid, 'body': 'Reading'})
    assert not error and board.inbox(project, 'builder') == []
    error, task = call(server, 'set_task', {'title': 'Write tests', 'assignee': 'builder', 'priority': 1})
    assert not error and task['id'] == 'T-1'
    error, claimed = call(server, 'claim_task', {'task_id': 'T-1'})
    assert claimed['status'] == 'in_progress'
    error, brief = call(server, 'brief')
    assert brief['you'] == 'builder' and brief['my_tasks'][0]['id'] == 'T-1'


def test_identity_is_enforced(project):
    server = mcp.Server(project, 'builder')
    error, text = call(server, 'inbox', {'as': 'lead'})
    assert error and 'only as builder' in text
    anonymous = mcp.Server(project)
    error, text = call(anonymous, 'inbox')
    assert error and "Pass 'as'" in text
    error, _ = call(anonymous, 'inbox', {'as': 'reviewer'})
    assert not error


def test_errors_are_reported_not_raised(project):
    server = mcp.Server(project, 'builder')
    error, text = call(server, 'ack', {})
    assert error and 'Missing arguments' in text
    error, text = call(server, 'nope')
    assert error and 'Unknown tool' in text
    response = server.handle({'jsonrpc': '2.0', 'id': 3, 'method': 'bogus'})
    assert response['error']['code'] == -32601


def test_stdio_loop(project):
    tasks.set_task(project, 'lead', title='X')
    server = mcp.Server(project, 'lead')
    stdin = io.StringIO('not json\n' + json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}) + '\n')
    stdout = io.StringIO()
    mcp.serve(server, stdin, stdout)
    lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert lines[0]['error']['code'] == -32700 and lines[1]['result'] == {}
