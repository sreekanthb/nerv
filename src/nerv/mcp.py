"""MCP server (stdio, JSON-RPC 2.0) exposing the board as native agent tools.

Start it as ``nerv mcp --as <member>`` (or with NERV_MEMBER set): every call
then acts as that member. A server started without an identity requires an
``as`` argument on each call. Error text never echoes message contents.
"""
import json
import sys

from nerv import __version__, board, chat, tasks

PROTOCOL_VERSION = '2025-06-18'


def _tool(name, description, properties=None, required=()):
    properties = dict(properties or {})
    return {'name': name, 'description': description,
            'inputSchema': {'type': 'object', 'properties': properties, 'required': list(required)}}


S = {'type': 'string'}
TOOLS = [
    _tool('brief', 'Your identity, pending notifications and current tasks in one call. Start here.'),
    _tool('inbox', 'Pending requests (need ack) and unread events (mark seen) addressed to you.'),
    _tool('ack', 'Acknowledge a request after reading it; replies to its sender.',
          {'message_id': S, 'body': S}, ['message_id']),
    _tool('mark_seen', 'Mark unread events (acks, chats, notes) as read.',
          {'message_ids': {'type': 'array', 'items': S}}, ['message_ids']),
    _tool('send', 'Send a board message. kind: message|question|handoff|blocker|review|note.',
          {'to': S, 'body': S, 'kind': S, 'task': S, 'reply_to': S}, ['to', 'body']),
    _tool('show_message', 'Read one message with its replies.', {'message_id': S}, ['message_id']),
    _tool('list_tasks', 'Task board. filter: open|mine|ready|all.', {'filter': S}),
    _tool('get_task', 'One task with dependencies, subtasks and history.', {'task_id': S}, ['task_id']),
    _tool('set_task', 'Create (omit task_id) or update a task. status: proposed|ready|in_progress|'
          'blocked|review|done. priority 0 (highest) to 4.',
          {'task_id': S, 'title': S, 'assignee': S, 'status': S, 'priority': {'type': 'integer'},
           'parent': S, 'next_action': S, 'depends_on': {'type': 'array', 'items': S}}),
    _tool('claim_task', 'Start a ready task assigned to you (or to any).', {'task_id': S}, ['task_id']),
    _tool('report', 'Report your status for the dashboard. state: available|busy|blocked|away.',
          {'state': S, 'task': S, 'note': S}, ['state']),
    _tool('chat_read', 'Read (and consume) your unread chats.'),
    _tool('chat_reply', 'Reply to a chat; consumes it.', {'message_id': S, 'text': S},
          ['message_id', 'text']),
]
for tool in TOOLS:
    tool['inputSchema']['properties']['as'] = {'type': 'string',
                                               'description': 'Acting member (only if the server has no identity)'}


class Server:
    def __init__(self, project, identity=None):
        self.project = project
        self.identity = project.identity(identity) if identity else None

    def actor(self, arguments):
        requested = arguments.get('as')
        if self.identity:
            if requested and requested != self.identity:
                raise ValueError('This server acts only as ' + self.identity)
            return self.identity
        if not requested:
            raise ValueError("Pass 'as' with your member id")
        return self.project.identity(requested)

    def handle(self, request):
        if not isinstance(request, dict) or request.get('jsonrpc') != '2.0':
            return _error(None, -32600, 'Invalid request')
        request_id = request.get('id')
        method = request.get('method')
        if 'id' not in request:
            return None
        if not isinstance(method, str):
            return _error(request_id, -32600, 'Invalid request')
        params = request.get('params') or {}
        if not isinstance(params, dict):
            return _error(request_id, -32602, 'Invalid parameters')
        if method == 'initialize':
            version = params.get('protocolVersion')
            result = {'protocolVersion': version if isinstance(version, str) else PROTOCOL_VERSION,
                      'capabilities': {'tools': {}},
                      'serverInfo': {'name': 'nerv', 'version': __version__},
                      'instructions': 'Coordinate with your team through these tools. Call `brief` first.'}
        elif method == 'ping':
            result = {}
        elif method == 'tools/list':
            result = {'tools': TOOLS}
        elif method == 'tools/call':
            try:
                result = self.call(params.get('name'), params.get('arguments') or {})
            except ValueError as error:
                result = {'content': [{'type': 'text', 'text': 'Error: ' + str(error)[:300]}], 'isError': True}
            except Exception:
                return _error(request_id, -32603, 'Tool execution failed')
        else:
            return _error(request_id, -32601, 'Unknown method')
        return {'jsonrpc': '2.0', 'id': request_id, 'result': result}

    def call(self, name, args):
        if not isinstance(args, dict):
            raise ValueError('Arguments must be an object')
        tool = next((t for t in TOOLS if t['name'] == name), None)
        if tool is None:
            raise ValueError('Unknown tool')
        missing = [key for key in tool['inputSchema']['required'] if key not in args]
        if missing:
            raise ValueError('Missing arguments: ' + ', '.join(missing))
        me = self.actor(args)
        p = self.project
        if name == 'brief':
            value = brief(p, me)
        elif name == 'inbox':
            value = board.notifications(p, me)
        elif name == 'ack':
            value = {'id': board.ack(p, me, args['message_id'], args.get('body') or 'Received.')}
        elif name == 'mark_seen':
            value = {'seen': board.mark_seen(p, me, list(args['message_ids']))}
        elif name == 'send':
            value = {'id': board.send(p, me, args['to'], args['body'], kind=args.get('kind') or 'message',
                                      reply_to=args.get('reply_to'), task=args.get('task'))}
        elif name == 'show_message':
            value = board.show(p, args['message_id'])
        elif name == 'list_tasks':
            value = task_view(p, me, args.get('filter') or 'open')
        elif name == 'get_task':
            value = tasks.get(p, args['task_id'])
        elif name == 'set_task':
            options = {k: args[k] for k in ('title', 'assignee', 'priority', 'next_action', 'depends_on')
                       if k in args}
            if 'status' in args:
                options['status_value'] = args['status']
            if 'parent' in args:
                options['parent'] = args['parent'] or None
            value = tasks.set_task(p, me, args.get('task_id'), **options)
        elif name == 'claim_task':
            value = tasks.claim(p, me, args['task_id'])
        elif name == 'report':
            board.report(p, me, args['state'], task=args.get('task'), note=args.get('note') or '')
            value = {'reported': args['state']}
        elif name == 'chat_read':
            value = chat.read(p, me)
        else:
            value = chat.reply(p, me, args['message_id'], args['text'])
        return {'content': [{'type': 'text', 'text': json.dumps(value, indent=2, default=str)}],
                'isError': False}


def task_view(project, member, mode):
    if mode == 'all':
        return tasks.list_tasks(project)
    if mode == 'mine':
        return tasks.list_tasks(project, assignee=member, include_done=False)
    if mode == 'ready':
        return tasks.list_tasks(project, assignee=member, ready=True)
    if mode == 'open':
        return tasks.list_tasks(project, include_done=False)
    raise ValueError('filter must be open, mine, ready or all')


def brief(project, member):
    """Compact startup view: what is waiting for this member right now."""
    notes = board.notifications(project, member)
    mine = tasks.list_tasks(project, assignee=member, include_done=False)
    ready = [t for t in tasks.list_tasks(project, assignee=member, ready=True) if t not in mine]
    m = project.members.get(member)
    return {'you': member, 'name': m.name if m else member, 'project': project.name,
            'role': str(m.role_path(project).relative_to(project.root)) if m and m.role else None,
            'teammates': [{'id': x.id, 'name': x.name} for x in project.members.values() if x.id != member],
            'notifications': [{'id': n['id'], 'from': n['sender'], 'kind': n['kind'], 'task': n['task'],
                               'requires_ack': n['requires_ack'], 'preview': n['body'][:200]} for n in notes],
            'my_tasks': [{k: t[k] for k in ('id', 'title', 'status', 'priority', 'blocked_by')} for t in mine],
            'claimable': [{k: t[k] for k in ('id', 'title', 'priority', 'assignee')} for t in ready]}


def _error(request_id, code, message):
    return {'jsonrpc': '2.0', 'id': request_id, 'error': {'code': code, 'message': message}}


def serve(server, stdin=None, stdout=None):
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    for line in stdin:
        if not line.strip():
            continue
        try:
            request = json.loads(line)
        except ValueError:
            response = _error(None, -32700, 'Invalid JSON')
        else:
            response = server.handle(request)
        if response is not None:
            stdout.write(json.dumps(response) + '\n')
            stdout.flush()
