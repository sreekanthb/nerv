"""nerv command line. Human-readable output by default; --json for scripts."""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

from nerv import project as projects

AGENT_HELP = 'Run as this member (defaults to $NERV_MEMBER, otherwise "user").'


def _body(args, field='message'):
    """Message text from -m, a positional argument, --file, or stdin ('-')."""
    value = getattr(args, field, None)
    if getattr(args, 'file', None):
        value = Path(args.file).read_text(encoding='utf-8')
    if value == '-':
        value = sys.stdin.read()
    if not value or not value.strip():
        raise ValueError('Provide the text as an argument, with -m, --file PATH, or - for stdin')
    return value


def _when(value):
    if not value:
        return '-'
    try:
        return datetime.fromisoformat(value).astimezone().strftime('%b %d %H:%M')
    except ValueError:
        return value


def _short(text, width=100):
    line = ' '.join(text.split())
    return line if len(line) <= width else line[:width - 1] + '…'


def _tokens(context):
    if not context:
        return '-'
    text = f"{round(context['tokens'] / 1000)}k"
    if context.get('window'):
        text += f"/{round(context['window'] / 1000)}k"
    return text + ('!' if context.get('heavy') else '')


def _print_messages(messages, *, empty='Nothing waiting.'):
    if not messages:
        print(empty)
        return
    for m in messages:
        flag = 'ACK' if m.get('requires_ack') else '   '
        task = f" [{m['task']}]" if m.get('task') else ''
        print(f"{flag} {m['id']}  {m['kind']:<8} from {m['sender']}{task}  {_when(m['created_at'])}")
        for line in m['body'].splitlines()[:12]:
            print('      ' + line)
        if len(m['body'].splitlines()) > 12:
            print(f"      … (nerv show {m['id']})")


def _print_tasks(rows):
    if not rows:
        print('No tasks.')
        return
    for t in rows:
        extra = []
        if t.get('blocked_by'):
            extra.append('waits on ' + ','.join(t['blocked_by']))
        if t.get('parent_id'):
            extra.append('in ' + t['parent_id'])
        suffix = f"  ({'; '.join(extra)})" if extra else ''
        print(f"{t['id']:<8} P{t['priority']} {t['status']:<11} {t['assignee']:<14} {_short(t['title'], 70)}{suffix}")
        if t.get('next_action') and t['status'] != 'done':
            print(f"{'':<8}    next: {_short(t['next_action'], 90)}")


class Context:
    def __init__(self, args):
        self.args = args
        self._project = None

    @property
    def project(self):
        if self._project is None:
            self._project = projects.load(self.args.root)
        return self._project

    def actor(self, member_only=False):
        value = self.args.as_ or os.environ.get('NERV_MEMBER') or 'user'
        value = value.strip().lower()
        if value == 'user':
            if member_only:
                raise ValueError('This command must run as a member: pass --as <member>')
            return 'user'
        return self.project.identity(value)

    def output(self, value, human=None):
        if self.args.json or human is None:
            print(json.dumps(value, indent=2, default=str, ensure_ascii=False))
        else:
            human(value)


# --- setup and operations -------------------------------------------------

def cmd_init(ctx):
    from nerv import scaffold
    root = Path(ctx.args.root or os.getcwd()).resolve()
    interactive = (not ctx.args.member and not ctx.args.no_input and not ctx.args.json
                   and sys.stdin.isatty() and not (root / projects.NERV_DIR / projects.CONFIG_NAME).exists())
    if interactive:
        from nerv import wizard
        try:
            name, team, groups = wizard.run(root)
        except KeyboardInterrupt:
            print('\nCancelled; nothing was created.')
            return
        project, created = scaffold.init(root, name=ctx.args.name or name, team=team, groups=groups)
    else:
        project, created = scaffold.init(root, name=ctx.args.name, members=ctx.args.member)
    if ctx.args.json:
        ctx.output({'root': str(project.root), 'created': created})
        return
    print(f'nerv project "{project.name}" in {project.root}')
    for item in created:
        print('  + ' + item)
    print('Members: ' + ', '.join(f'{m.id} ({m.runtime})' for m in project.members.values()))
    print('Next: review .nerv/roles/*.md, run `nerv doctor`, then `nerv up`.')


def cmd_doctor(ctx):
    from nerv import console, delivery, relay, store
    p = ctx.project
    report = {'project': p.name, 'root': str(p.root), 'board': store.exists(p),
              'problems': console.check(p), 'relay': relay.status(p)['state'],
              'members': {}}
    bindings = p.bindings()
    from nerv import accounts
    logins = accounts.status(p)
    for member in p.members.values():
        info = {'runtime': member.runtime, 'session': bindings.get(member.id, {}).get('thread')}
        try:
            info['delivery'] = delivery.read(p, member.id).get('blocked') or 'ok'
        except ValueError as error:
            info['delivery'] = str(error)
        role = member.role_path(p)
        info['role'] = 'ok' if role is None or role.exists() else f'missing {role.relative_to(p.root)}'
        info['login'] = {True: 'ok', False: 'logged out', None: 'unchecked'}[logins.get(member.id)]
        if logins.get(member.id) is False:
            report['problems'].setdefault(member.id, []).append('logged out (run `nerv login`)')
        report['members'][member.id] = info
    if ctx.args.json:
        ctx.output(report)
        return
    ok = report['board'] and not report['problems']
    print(f"Project {p.name} at {p.root}")
    print(f"  board:  {'ok' if report['board'] else 'missing (run nerv init)'}")
    print(f"  relay:  {report['relay']}")
    for name, problems in report['problems'].items():
        for problem in problems:
            print(f'  ! {name}: {problem}')
    for ident, info in report['members'].items():
        print(f"  {ident:<16} {info['runtime']:<9} session={info['session'] or 'not created yet'} "
              f"login={info['login']} delivery={info['delivery']} role={info['role']}")
    print('Ready for `nerv up`.' if ok else 'Fix the problems above, then run `nerv up`.')


def cmd_up(ctx):
    from nerv import console
    only = set(ctx.args.only.split(',')) if ctx.args.only else None
    if only:
        for name in only:
            ctx.project.member(name)
    skip = set()
    if not ctx.args.no_login:
        from nerv import accounts
        members = [m for m in ctx.project.members.values() if not only or m.id in only]
        skip = accounts.ensure(ctx.project, members, interactive=sys.stdin.isatty())
    console.up(ctx.project, port=ctx.args.port, lan=ctx.args.lan, only=only, skip=skip)
    attach = ctx.args.attach if ctx.args.attach is not None else sys.stdout.isatty()
    if not attach:
        print(f'Open it any time with `nerv attach` (tmux session {ctx.project.session_name()}).')
        return
    _show(console, ctx)


def _terminal(ctx):
    value = ctx.args.terminal or os.environ.get('NERV_TERMINAL') or 'auto'
    if value not in ('auto', 'ghostty', 'tmux'):
        raise ValueError('NERV_TERMINAL must be auto, ghostty or tmux')
    return value


def _show(console, ctx):
    result = console.attach(ctx.project, terminal=_terminal(ctx))
    if result is not None:  # Ghostty tabs; tmux attach replaces this process
        opened, reused = result['opened'], result['reused']
        print('Ghostty: ' + '; '.join(part for part in (
            'opened ' + ', '.join(opened) if opened else '',
            'already open ' + ', '.join(reused) if reused else '') if part) +
            '. Closing a tab never stops an agent; `nerv attach` reopens them.')


def cmd_login(ctx):
    from nerv import accounts
    p = ctx.project
    members = [p.member(i) for i in ctx.args.members] if ctx.args.members else None
    if ctx.args.check:
        state = accounts.status(p, members)
        words = {True: 'logged in', False: 'LOGGED OUT', None: 'not checked'}
        ctx.output(state, lambda s: [print(f'{k:<16} {words[v]}') for k, v in s.items()])
        return
    missing = accounts.ensure(p, members, interactive=sys.stdin.isatty())
    if missing:
        raise ValueError('Still logged out: ' + ', '.join(sorted(missing)))
    print('All checked accounts are logged in.')


def cmd_attach(ctx):
    from nerv import console
    _show(console, ctx)


BACKGROUND_WAIT = 1800


def _down_in_background(project):
    """Start a safe `nerv down --wait` detached from tmux and return at once. Used by
    the console's stop key: the last step of a shutdown kills the tmux session the
    key was pressed in, which would kill a stop running inside it."""
    import shlex
    import subprocess
    from nerv.project import nerv_command
    pid_path = project.runtime_dir / 'down.pid'
    try:
        pid = int(pid_path.read_text().strip())
        os.kill(pid, 0)
    except (OSError, ValueError):
        pass
    else:
        return f'A background shutdown is already running (pid {pid}); see `nerv down --status`.'
    project.runtime_dir.mkdir(parents=True, exist_ok=True)
    argv = [*shlex.split(nerv_command()), '--root', str(project.root), 'down',
            '--wait', str(BACKGROUND_WAIT)]
    with open(project.runtime_dir / 'down.log', 'a', encoding='utf-8') as log:
        process = subprocess.Popen(argv, cwd=project.root, stdin=subprocess.DEVNULL, stdout=log,
                                   stderr=subprocess.STDOUT, start_new_session=True)
    pid_path.write_text(str(process.pid))
    return (f'Shutdown started in the background (pid {process.pid}); members finish and hand off '
            f'first. Progress: `nerv down --status`.')


def cmd_down(ctx):
    from nerv import shutdown
    p = ctx.project
    if ctx.args.background:
        print(_down_in_background(p))
        return
    if ctx.args.cancel:
        ctx.output(shutdown.cancel(p), lambda s: print(f"Shutdown {s['id']} cancelled; delivery resumes."))
        return
    if ctx.args.status:
        state = shutdown.read_state(p)
        ctx.output(state, lambda s: print('No shutdown requested.' if not s else
                                          f"{s['id']} {s['phase']}: ready {sorted(s.get('ready', {}))} "
                                          f"of {s.get('members')}"))
        return
    def stopped(s, how):
        print(f'Console stopped{how}.' + (' Interrupted: ' + ', '.join(
            f'{k}={v}' for k, v in s.get('interrupted', {}).items()) if s.get('interrupted') else ''))

    if ctx.args.force:
        state = shutdown.finish(p, force=True)
        ctx.output(state, lambda s: stopped(s, ' (forced)'))
        return
    state = shutdown.read_state(p)
    if state and state['phase'] == 'stop_failed':
        state = shutdown.finish(p)
        ctx.output(state, lambda s: stopped(s, ' after retrying cleanup'))
        return
    if not state or state['phase'] != 'draining':
        state = shutdown.request(p)
        print(f"Shutdown {state['id']}: asked {len(state['members'])} member(s) to finish and hand off.")
        for member, result in state.get('delivery', {}).items():
            print(f'  {member:<16} {result}')
    deadline = time.monotonic() + ctx.args.wait
    while True:
        state = shutdown.read_state(p)
        if shutdown.all_ready(state):
            try:
                state = shutdown.finish(p)
            except ValueError as error:  # ready, but a session is still working or has queued input
                waiting_on = str(error)
            else:
                stopped(state, ': every member confirmed and was idle')
                return
        else:
            waiting_on = 'Waiting for: ' + ', '.join(sorted(set(state['members']) - set(state['ready'])))
        if time.monotonic() >= deadline:
            print(waiting_on.removesuffix(' (use --force to stop now)') + '. Run `nerv down` again to '
                  'finish, `nerv down --wait 300` to wait, `nerv down --force` to stop now, or '
                  '`nerv down --cancel`.')
            return
        time.sleep(2)


def cmd_ready(ctx):
    from nerv import shutdown
    state = shutdown.ready(ctx.project, ctx.actor(member_only=True), ctx.args.request, ctx.args.note or '')
    ctx.output(state, lambda s: print(f"Recorded: {ctx.actor()} is ready for {s['id']}."))


def cmd_status(ctx):
    from nerv import web
    snap = web.snapshot(ctx.project)

    def human(s):
        relay = s['relay']
        print(f"{s['project']}  relay={relay['state']}  tasks: " + ', '.join(
            f"{st}={sum(1 for t in s['tasks'] if t['status'] == st)}"
            for st in ('ready', 'in_progress', 'blocked', 'review', 'done')))
        for m in s['members']:
            d = m['delivery']
            print(f"  {m['id']:<16} {m['runtime']:<9} {m['state']:<10} task={m['task'] or '-':<8} "
                  f"delivery={d.get('transport') or 'idle'} pending={d.get('pending') if d.get('pending') is not None else '-'}"
                  f" context={_tokens(m.get('context'))}  {_short(m['note'], 50)}")
        heavy = [m['id'] for m in s['members'] if (m.get('context') or {}).get('heavy')]
        if heavy:
            print(f"  ! Large context: {', '.join(heavy)}. Each step re-sends it, so usage limits drain "
                  'faster. Run /compact in that session, or start a fresh one (close its window, '
                  '`nerv sessions forget <member>`, `nerv up`).')
        if s.get('shutdown'):
            print(f"  shutdown: {s['shutdown']['phase']} ({len(s['shutdown']['ready'])}/"
                  f"{len(s['shutdown']['members'])} ready)")
    ctx.output(snap, human)


def cmd_refresh(ctx):
    from nerv import console, web
    if ctx.args.new_password and not ctx.args.check:
        web.lan_password(new=True)
        print('New LAN password set for every nerv project; read it at /lan on localhost.', file=sys.stderr)
    result = console.refresh(ctx.project, port=ctx.args.port, lan=ctx.args.lan, check_only=ctx.args.check)
    ctx.output(result, lambda r: print(
        ('Would ' if ctx.args.check else 'Refreshed: ') + ', '.join(f'{v} {k}' for k, v in r['windows'].items()) +
        f" (dashboard {web.dashboard_urls(r['port'], r['lan'])}). Agent windows untouched."))


def cmd_relay(ctx):
    from nerv import relay
    relay.main(ctx.project, once=ctx.args.once)


def cmd_serve(ctx):
    from nerv import web
    web.serve(ctx.project, port=ctx.args.port, lan=ctx.args.lan)


def cmd_mcp(ctx):
    from nerv import mcp
    identity = ctx.args.as_ or os.environ.get('NERV_MEMBER')
    mcp.serve(mcp.Server(ctx.project, identity))


def cmd_hook(ctx):
    from nerv import hooks
    try:
        project = ctx.project
    except projects.ConfigError:
        return  # not a nerv project: hooks stay silent
    sys.exit(hooks.main(project, ctx.args.runtime))


def cmd_sessions(ctx):
    p = ctx.project
    action = ctx.args.action
    if action in ('forget', 'attach'):
        member = p.member(ctx.args.member)
        from nerv import tmux
        window = tmux.windows(p.session_name()).get(member.id) if tmux.available() else None
        if window and not window['dead']:
            raise ValueError(f'{member.id} is running in the console; close its window first')
    if action == 'forget':
        p.save_binding(member.id, None)
        print(f'Forgot the session for {member.id}; `nerv up` will start a new conversation.')
        return
    if action == 'attach':
        from nerv import runtimes
        binding = runtimes.get(member.runtime).attach(p, member, ctx.args.session)
        p.save_binding(member.id, binding)
        print(f"{member.id} is now bound to {member.runtime} session {binding['thread']}. "
              '`nerv up` resumes it.')
        return
    def human(bindings):
        for member, binding in bindings.items():
            print(f"{member:<16} {binding.get('runtime', '?'):<9} {binding.get('thread')}")
        if not bindings:
            print('No sessions yet; `nerv up` creates them.')
    ctx.output(p.bindings(), human)


def cmd_delivery(ctx):
    from nerv import delivery
    member = ctx.project.identity(ctx.args.member)
    if ctx.args.resume:
        state = delivery.change(ctx.project, member)
    elif ctx.args.stop:
        state = delivery.change(ctx.project, member, 'usage_limit')
    else:
        state = delivery.read(ctx.project, member)
    ctx.output(state, lambda s: print(f"{member}: {'stopped (' + s['blocked'] + ')' if s.get('blocked') else 'active'}"
                                      f", consecutive failures={s.get('failures', 0)}"))


def cmd_backup(ctx):
    from nerv import store
    print(store.backup(ctx.project, ctx.args.destination))


def cmd_usage(ctx):
    from nerv import store
    since = (datetime.now(timezone.utc) - timedelta(days=ctx.args.days)).isoformat(timespec='seconds')
    def human(report):
        for name, v in report['senders'].items():
            print(f"{name:<16} {v['messages']:>5} msgs {v['chars']:>8} chars ~{v['estimated_tokens']} tokens")
        if not report['senders']:
            print('No messages in this window.')
    ctx.output(store.usage(ctx.project, since), human)


# --- agent-facing commands ------------------------------------------------

def cmd_brief(ctx):
    from nerv import mcp
    me = ctx.actor(member_only=True)
    b = mcp.brief(ctx.project, me)

    def human(b):
        print(f"You are {b['name']} ({b['you']}) on {b['project']}." +
              (f" Role: .nerv/{b['role']}" if b['role'] else ''))
        print('Teammates: ' + (', '.join(f"{t['id']}" for t in b['teammates']) or 'none') + ', user')
        print(f"\nNotifications ({len(b['notifications'])}):")
        for n in b['notifications']:
            flag = 'ACK' if n['requires_ack'] else 'seen'
            print(f"  [{flag}] {n['id']} {n['kind']} from {n['from']}: {_short(n['preview'], 90)}")
        print(f"\nYour open tasks ({len(b['my_tasks'])}):")
        for t in b['my_tasks']:
            waits = f" (waits on {','.join(t['blocked_by'])})" if t['blocked_by'] else ''
            print(f"  {t['id']} P{t['priority']} {t['status']}: {_short(t['title'], 80)}{waits}")
        if b['claimable']:
            print(f"\nClaimable ({len(b['claimable'])}):")
            for t in b['claimable']:
                print(f"  {t['id']} P{t['priority']} for {t['assignee']}: {_short(t['title'], 80)}")
    ctx.output(b, human)


def cmd_inbox(ctx):
    from nerv import board
    ctx.output(board.notifications(ctx.project, ctx.actor()), _print_messages)


def cmd_ack(ctx):
    from nerv import board
    body = ctx.args.message or 'Received.'
    ctx.output({'id': board.ack(ctx.project, ctx.actor(), ctx.args.id, body)}, lambda r: print(r['id']))


def cmd_seen(ctx):
    from nerv import board
    ctx.output({'seen': board.mark_seen(ctx.project, ctx.actor(), ctx.args.ids)},
               lambda r: print(f"Marked {len(r['seen'])} seen."))


def cmd_send(ctx):
    from nerv import board
    mid = board.send(ctx.project, ctx.actor(), ctx.args.to, _body(ctx.args), kind=ctx.args.kind,
                     reply_to=ctx.args.reply_to, task=ctx.args.task)
    ctx.output({'id': mid}, lambda r: print(r['id']))


def cmd_show(ctx):
    from nerv import board
    message = board.show(ctx.project, ctx.args.id)
    ctx.output(message, lambda m: (_print_messages([m]), _print_messages(m['replies'], empty='')))


def cmd_log(ctx):
    from nerv import board
    member = ctx.actor() if ctx.args.mine else None
    ctx.output(board.log(ctx.project, member=member, limit=ctx.args.limit),
               lambda ms: _print_messages(ms, empty='No messages yet.'))


def cmd_report(ctx):
    from nerv import board
    me = ctx.actor(member_only=True)
    board.report(ctx.project, me, ctx.args.state, task=ctx.args.task, note=ctx.args.note or '')
    ctx.output({'member': me, 'state': ctx.args.state}, lambda r: print(f"{me}: {ctx.args.state}"))


def cmd_tasks(ctx):
    from nerv import tasks
    me = ctx.actor()
    if ctx.args.ready:
        rows = tasks.list_tasks(ctx.project, assignee=None if me == 'user' else me, ready=True)
    elif ctx.args.mine:
        rows = tasks.list_tasks(ctx.project, assignee=me, include_done=False)
    else:
        rows = tasks.list_tasks(ctx.project, include_done=ctx.args.all, include_archived=ctx.args.archived)
    ctx.output(rows, _print_tasks)


def _task_options(args):
    options = {}
    if getattr(args, 'title', None) is not None:
        options['title'] = args.title
    if args.to is not None:
        options['assignee'] = args.to
    if args.status is not None:
        options['status_value'] = args.status
    if args.priority is not None:
        options['priority'] = args.priority
    if args.next is not None:
        options['next_action'] = args.next
    if getattr(args, 'no_parent', False):
        options['parent'] = None
    elif args.parent is not None:
        options['parent'] = args.parent
    if getattr(args, 'no_deps', False):
        options['depends_on'] = []
    elif args.depends_on is not None:
        options['depends_on'] = [d for value in args.depends_on for d in value.split(',') if d]
    return options


def cmd_task(ctx):
    from nerv import tasks
    p, action = ctx.project, ctx.args.action
    if action == 'add':
        options = _task_options(ctx.args)
        options['title'] = ctx.args.title_text
        row = tasks.set_task(p, ctx.actor(), ctx.args.id, **options)
    elif action == 'set':
        row = tasks.set_task(p, ctx.actor(), ctx.args.id, **_task_options(ctx.args))
    elif action == 'claim':
        row = tasks.claim(p, ctx.actor(member_only=True), ctx.args.id)
    elif action == 'done':
        options = {'status_value': 'done'}
        if ctx.args.next:
            options['next_action'] = ctx.args.next
        row = tasks.set_task(p, ctx.actor(), ctx.args.id, **options)
    elif action == 'show':
        task = tasks.get(p, ctx.args.id)

        def human(t):
            _print_tasks([t])
            if t['depends_on']:
                print('depends on: ' + ', '.join(t['depends_on']))
            if t['subtasks']:
                print('subtasks:   ' + ', '.join(t['subtasks']))
            print('history:')
            for event in t['history'][-10:]:
                print(f"  {_when(event['at'])} {event['actor']}: " +
                      ', '.join(f'{k}={v}' for k, v in event.items() if k not in ('at', 'actor') and v not in ('', [], None)))
        ctx.output(task, human)
        return
    else:
        ids = tasks.archive(p, ctx.actor(), ctx.args.ids, restore=ctx.args.restore)
        ctx.output({'archived' if not ctx.args.restore else 'restored': ids},
                   lambda r: print(('Restored ' if ctx.args.restore else 'Archived ') + ', '.join(ids)))
        return
    ctx.output(row, lambda t: _print_tasks([t]))


def cmd_chat(ctx):
    from nerv import chat
    p, action = ctx.project, ctx.args.action
    if action == 'send':
        result = chat.send(p, ctx.actor(), ctx.args.to, _body(ctx.args, 'text'))
        ctx.output(result, lambda m: print(m['id']))
    elif action == 'reply':
        result = chat.reply(p, ctx.actor(), ctx.args.id, _body(ctx.args, 'text'))
        ctx.output(result, lambda m: print(m['id']))
    elif action == 'read':
        ctx.output(chat.read(p, ctx.actor()), lambda ms: _print_messages(ms, empty='No unread chats.'))
    else:
        ctx.output(chat.history(p, limit=ctx.args.limit)['messages'],
                   lambda ms: _print_messages(ms, empty='No chats yet.'))


# --- parser -----------------------------------------------------------------

def _text_args(parser, name='message'):
    parser.add_argument(name, nargs='?', help='Text (or - to read stdin)')
    parser.add_argument('-m', dest=name + '_flag', metavar='TEXT', help='Text')
    parser.add_argument('--file', help='Read the text from a file')


def build_parser():
    parser = argparse.ArgumentParser(prog='nerv', description='Run a team of coding agents on one project.')
    parser.add_argument('--version', action='store_true', help='Show the version and the commit being run')
    parser.add_argument('--root', help='Project directory (default: found from the current directory)')
    parser.add_argument('--as', dest='as_', metavar='MEMBER', help=AGENT_HELP)
    parser.add_argument('--json', action='store_true', help='Machine-readable output')
    sub = parser.add_subparsers(dest='command', metavar='COMMAND')

    def add(name, func, help_text):
        p = sub.add_parser(name, help=help_text, description=help_text)
        p.set_defaults(func=func)
        return p

    p = add('init', cmd_init, 'Create .nerv/ (config, protocol, roles, board) in this project')
    p.add_argument('--name', help='Project name (default: directory name)')
    p.add_argument('--member', action='append', metavar='ID=RUNTIME',
                   help='Team member, e.g. --member lead=claude --member builder=codex (repeatable). '
                        'In a terminal, init offers members from ~/.nerv/config.toml or asks for them individually.')
    p.add_argument('--no-input', action='store_true',
                   help='Never prompt; use --member or the default team')
    add('doctor', cmd_doctor, 'Check the installation, runtimes and sessions')
    lan_help = 'Share the dashboard on your trusted LAN (get the login at /lan on localhost)'
    p = add('up', cmd_up, 'Start (or repair) the team console: members, relay and dashboard')
    p.add_argument('--lan', action=argparse.BooleanOptionalAction, help=lan_help)
    p.add_argument('--port', type=int, default=8765, help='Dashboard port (default 8765)')
    p.add_argument('--only', metavar='IDS', help='Comma-separated members to start')
    p.add_argument('--no-login', action='store_true', help='Do not check or prompt for logins')
    p.add_argument('--terminal', choices=('auto', 'ghostty', 'tmux'),
                   help='Where to show the team: this terminal (default, a tmux client) or '
                        'Ghostty tabs on macOS. Also settable with NERV_TERMINAL.')
    group = p.add_mutually_exclusive_group()
    group.add_argument('--attach', dest='attach', action='store_true', default=None)
    group.add_argument('--no-attach', dest='attach', action='store_false')
    p = add('login', cmd_login, 'Log in logged-out accounts one after another (also run by `nerv up`)')
    p.add_argument('members', nargs='*', help='Only these members (default: all)')
    p.add_argument('--check', action='store_true', help='Only show login status')
    p = add('attach', cmd_attach, 'Open the running console')
    p.add_argument('--terminal', choices=('auto', 'ghostty', 'tmux'),
                   help='Where to show the team: this terminal (default, a tmux client) or '
                        'Ghostty tabs on macOS. Also settable with NERV_TERMINAL.')
    p = add('down', cmd_down, 'Safely stop the team (members finish and hand off first)')
    p.add_argument('--force', action='store_true', help='Interrupt running turns and stop now')
    p.add_argument('--wait', type=float, default=0, metavar='SECONDS', help='Wait for members to be ready')
    p.add_argument('--status', action='store_true')
    p.add_argument('--cancel', action='store_true')
    p.add_argument('--background', action='store_true',
                   help='Run the safe shutdown detached from the console (used by its stop key)')
    p = add('ready', cmd_ready, 'Member: confirm you are ready for a shutdown request')
    p.add_argument('request')
    p.add_argument('--note')
    add('status', cmd_status, 'Team overview: members, delivery and task counts')
    p = add('relay', cmd_relay, 'Run the relay in the foreground (started by `nerv up`)')
    p.add_argument('--once', action='store_true')
    p = add('serve', cmd_serve, 'Run the local dashboard (started by `nerv up`)')
    p.add_argument('--lan', action='store_true', help=lan_help)
    p.add_argument('--port', type=int, default=8765)
    add('mcp', cmd_mcp, 'Run the MCP server on stdio (use with --as MEMBER)')
    p = add('hook', cmd_hook, 'Hook entry point used by agent runtimes')
    p.add_argument('runtime', choices=('claude',))
    p = add('sessions', cmd_sessions, 'List, attach or forget member sessions')
    actions = p.add_subparsers(dest='action', metavar='ACTION')
    a = actions.add_parser('attach', help='Bind an existing Codex thread / Claude session / OpenCode session')
    a.add_argument('member')
    a.add_argument('session', help='Codex thread UUID, Claude session UUID, or OpenCode ses_... id')
    a = actions.add_parser('forget', help='Drop a binding; the next `nerv up` starts a new conversation')
    a.add_argument('member')
    p = add('refresh', cmd_refresh, 'Restart only the relay and dashboard (agents, sessions and '
                                    'delivery stops are untouched)')
    p.add_argument('--check', action='store_true', help='Show what would be restarted')
    p.add_argument('--new-password', action='store_true',
                   help='Replace the LAN login password (shared by all your nerv projects)')
    p.add_argument('--lan', action=argparse.BooleanOptionalAction, help=lan_help)
    p.add_argument('--port', type=int)
    p = add('delivery', cmd_delivery, "Show, stop or resume a member's automatic wake-ups")
    p.add_argument('member')
    group = p.add_mutually_exclusive_group()
    group.add_argument('--resume', action='store_true')
    group.add_argument('--stop', action='store_true')
    p = add('backup', cmd_backup, 'Copy the board database to a new file')
    p.add_argument('destination')
    p = add('usage', cmd_usage, 'Message volume per sender')
    p.add_argument('--days', type=int, default=7)

    add('brief', cmd_brief, 'Member: what is waiting for you right now')
    add('inbox', cmd_inbox, 'Pending requests (ACK) and unread events')
    p = add('ack', cmd_ack, 'Acknowledge a request after reading it')
    p.add_argument('id')
    p.add_argument('-m', '--message', help='Reply text (default "Received.")')
    p = add('seen', cmd_seen, 'Mark events (acks, chats, notes) read')
    p.add_argument('ids', nargs='+')
    p = add('send', cmd_send, 'Send a message to members (comma list, all) or user')
    p.add_argument('--to', required=True)
    p.add_argument('--kind', default='message',
                   choices=('message', 'question', 'handoff', 'blocker', 'review', 'note', 'task'))
    p.add_argument('--task')
    p.add_argument('--reply-to')
    _text_args(p)
    p = add('show', cmd_show, 'Show one message and its replies')
    p.add_argument('id')
    p = add('log', cmd_log, 'Recent board messages')
    p.add_argument('--limit', type=int, default=30)
    p.add_argument('--mine', action='store_true')
    p = add('report', cmd_report, 'Member: report your status for the dashboard')
    p.add_argument('state', choices=('available', 'busy', 'blocked', 'away'))
    p.add_argument('--task')
    p.add_argument('--note')
    p = add('tasks', cmd_tasks, 'List tasks (open by default)')
    group = p.add_mutually_exclusive_group()
    group.add_argument('--ready', action='store_true', help='Claimable now (yours or any)')
    group.add_argument('--mine', action='store_true')
    group.add_argument('--all', action='store_true', help='Include done tasks')
    p.add_argument('--archived', action='store_true')

    task = add('task', cmd_task, 'Create, update, claim or inspect tasks')
    actions = task.add_subparsers(dest='action', required=True, metavar='ACTION')

    def task_fields(parser, title=False):
        if title:
            parser.add_argument('--title')
        parser.add_argument('--to', metavar='MEMBERS', help="Assignee(s): members, 'any' or 'user'")
        parser.add_argument('--status')
        parser.add_argument('--priority', '-p', type=int, choices=range(5), help='0 highest … 4 lowest')
        parser.add_argument('--next', metavar='TEXT', help='Next action / details')
        parser.add_argument('--parent')
        parser.add_argument('--depends-on', action='append', metavar='IDS')

    p = actions.add_parser('add', help='Create a task')
    p.add_argument('title_text', metavar='TITLE')
    p.add_argument('--id', help='Explicit ID (default T-<n>)')
    task_fields(p)
    p = actions.add_parser('set', help='Update a task')
    p.add_argument('id')
    task_fields(p, title=True)
    p.add_argument('--no-parent', action='store_true')
    p.add_argument('--no-deps', action='store_true')
    p = actions.add_parser('claim', help='Start a ready task')
    p.add_argument('id')
    p = actions.add_parser('done', help='Mark a task done')
    p.add_argument('id')
    p.add_argument('--next', metavar='TEXT', help='Outcome / handoff note')
    p = actions.add_parser('show', help='Task details and history')
    p.add_argument('id')
    p = actions.add_parser('archive', help='Hide tasks from the board (history is kept)')
    p.add_argument('ids', nargs='+')
    p.add_argument('--restore', action='store_true')

    chat = add('chat', cmd_chat, 'Chat with the user and teammates')
    actions = chat.add_subparsers(dest='action', required=True, metavar='ACTION')
    p = actions.add_parser('send')
    p.add_argument('to')
    _text_args(p, 'text')
    p = actions.add_parser('reply')
    p.add_argument('id')
    _text_args(p, 'text')
    actions.add_parser('read')
    p = actions.add_parser('history')
    p.add_argument('--limit', type=int, default=30)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    for name in ('message', 'text'):
        flag = getattr(args, name + '_flag', None)
        if flag is not None:
            setattr(args, name, flag)
    if args.version:
        from nerv import version_text
        print(version_text())
        return 0
    if not getattr(args, 'func', None):
        parser.print_help()
        return 0
    try:
        args.func(Context(args))
    except projects.ConfigError as error:
        print(f'nerv: {error}', file=sys.stderr)
        return 2
    except (ValueError, OSError, sqlite3.Error) as error:
        print(f'nerv: {error}', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0

