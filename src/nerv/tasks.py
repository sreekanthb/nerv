"""Shared task board with owners, priorities, dependencies and subtasks.

When a task becomes ``ready`` for named members and none of its dependencies
are open, each assignee receives a ``task`` request in its inbox. If the task
later changes or moves on, that offer is retired automatically.
"""
import json
import re

from nerv import store

STATUS_ALIASES = {
    'proposed': 'proposed', 'idea': 'proposed',
    'ready': 'ready', 'todo': 'ready', 'open': 'ready',
    'in_progress': 'in_progress', 'in progress': 'in_progress', 'in-progress': 'in_progress',
    'inprogress': 'in_progress', 'doing': 'in_progress', 'active': 'in_progress', 'wip': 'in_progress',
    'blocked': 'blocked', 'waiting': 'blocked',
    'review': 'review', 'in review': 'review', 'in-review': 'review',
    'done': 'done', 'complete': 'done', 'completed': 'done', 'closed': 'done',
}
UNSET = object()
TASK_ID = re.compile(r'[A-Za-z][A-Za-z0-9._-]{0,63}\Z')


def status(value):
    key = (value or '').strip().lower()
    if key not in STATUS_ALIASES:
        raise ValueError('Status must be one of: ' + ', '.join(store.STATUSES))
    return STATUS_ALIASES[key]


def assignees(project, value):
    """Comma list of members, 'user' (the human) or 'any' (whoever claims it first)."""
    parts = [p.strip().lower() for p in (value or '').split(',') if p.strip()]
    if not parts:
        return 'any'
    if 'any' in parts:
        if len(parts) > 1:
            raise ValueError("'any' cannot be combined with named assignees")
        return 'any'
    result = []
    for part in parts:
        result.append('user' if part == 'user' else project.identity(part))
    return ','.join(dict.fromkeys(result))


def _owners(assignee):
    return [a for a in assignee.split(',') if a not in ('any', 'user')]


def _next_id(db):
    numbers = [int(row[0][2:]) for row in db.execute("SELECT id FROM tasks WHERE id LIKE 'T-%'")
               if row[0][2:].isdigit()]
    return f'T-{max(numbers, default=0) + 1}'


def _open_deps(db, task_id):
    return [row[0] for row in db.execute(
        '''SELECT d.depends_on FROM task_deps d JOIN tasks t ON t.id = d.depends_on
           WHERE d.task_id = ? AND t.status <> 'done' ORDER BY d.depends_on''', (task_id,))]


def _reaches(db, start, target, table_sql):
    """True if following edges from ``start`` reaches ``target`` (cycle check)."""
    stack, visited = [start], set()
    while stack:
        current = stack.pop()
        if current == target:
            return True
        if current in visited:
            continue
        visited.add(current)
        stack.extend(row[0] for row in db.execute(table_sql, (current,)) if row[0])
    return False


def _offer(db, actor, task, event_seq):
    """Queue an inbox request for each named assignee of a ready, unblocked task."""
    owners = _owners(task['assignee'])
    if task['status'] != 'ready' or task['archived_at'] or not owners or _open_deps(db, task['id']):
        return None
    db.execute('UPDATE tasks SET offer_event=? WHERE id=?', (event_seq, task['id']))
    lines = [f"Task {task['id']}: {task['title']}", f"Priority: P{task['priority']}"]
    if task['next_action']:
        lines.append('Details: ' + task['next_action'])
    lines.append('Claim it with `task claim` when you start, or reply if you cannot take it.')
    return store.insert_message(db, sender=actor, kind='task', recipients=owners,
                                body='\n'.join(lines), task_id=task['id'],
                                meta={'offer_event': event_seq})


def set_task(project, actor, task_id=None, *, title=None, assignee=None, status_value=None,
             priority=None, parent=UNSET, next_action=None, depends_on=None, _require=None):
    """Create or update one task. Returns the task row after the change.

    ``_require(db, existing_row)`` runs inside the write transaction and may raise
    to refuse the change (used by ``claim`` so two claims cannot both succeed)."""
    actor = 'user' if (actor or '').strip().lower() == 'user' else project.identity(actor)
    if task_id is not None and not TASK_ID.fullmatch(task_id):
        raise ValueError('Task IDs use letters, digits, dot, dash or underscore and start with a letter')
    if priority is not None and (isinstance(priority, bool) or not isinstance(priority, int)
                                 or not 0 <= priority <= 4):
        raise ValueError('Priority must be 0 (highest) to 4 (lowest)')
    new_status = status(status_value) if status_value is not None else None
    owner = assignees(project, assignee) if assignee is not None else None
    stamp = store.now()
    with store.connection(project, write=True) as db:
        existing = db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone() if task_id else None
        if _require is not None:
            _require(db, existing)
        if existing is None:
            if not title or not title.strip():
                raise ValueError('A new task needs a title')
            task_id = task_id or _next_id(db)
            db.execute('''INSERT INTO tasks(id, title, assignee, status, priority, next_action,
                                            created_at, updated_at, updated_by)
                          VALUES (?,?,?,?,?,?,?,?,?)''',
                       (task_id, title.strip(), owner or 'any', new_status or 'ready',
                        2 if priority is None else priority, (next_action or '').strip(),
                        stamp, stamp, actor))
            before = None
        else:
            before = dict(existing)
            if existing['archived_at']:
                raise ValueError(f'Task {task_id} is archived; restore it first')
            updates = {'updated_at': stamp, 'updated_by': actor}
            if title is not None:
                if not title.strip():
                    raise ValueError('Title must not be empty')
                updates['title'] = title.strip()
            if owner is not None:
                updates['assignee'] = owner
            if new_status is not None:
                updates['status'] = new_status
            if priority is not None:
                updates['priority'] = priority
            if next_action is not None:
                updates['next_action'] = next_action.strip()
            db.execute('UPDATE tasks SET ' + ', '.join(k + '=?' for k in updates) + ' WHERE id=?',
                       (*updates.values(), task_id))
        if parent is not UNSET:
            if parent is not None:
                if db.execute('SELECT 1 FROM tasks WHERE id=?', (parent,)).fetchone() is None:
                    raise ValueError('Unknown parent task: ' + parent)
                if parent == task_id or _reaches(db, parent, task_id,
                                                 'SELECT parent_id FROM tasks WHERE id=?'):
                    raise ValueError('Parent link would create a cycle')
            db.execute('UPDATE tasks SET parent_id=? WHERE id=?', (parent, task_id))
        if depends_on is not None:
            db.execute('DELETE FROM task_deps WHERE task_id=?', (task_id,))
            for dep in dict.fromkeys(depends_on):
                if db.execute('SELECT 1 FROM tasks WHERE id=?', (dep,)).fetchone() is None:
                    raise ValueError('Unknown dependency: ' + dep)
                if dep == task_id or _reaches(db, dep, task_id,
                                              'SELECT depends_on FROM task_deps WHERE task_id=?'):
                    raise ValueError(f'Dependency on {dep} would create a cycle')
                db.execute('INSERT INTO task_deps VALUES (?,?)', (task_id, dep))
        task = db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
        deps = [row[0] for row in db.execute(
            'SELECT depends_on FROM task_deps WHERE task_id=? ORDER BY depends_on', (task_id,))]
        fields = {key: task[key] for key in ('title', 'assignee', 'status', 'priority',
                                             'parent_id', 'next_action')}
        fields['depends_on'] = deps
        event = db.execute('INSERT INTO task_events(task_id, actor, recorded_at, fields_json) '
                           'VALUES (?,?,?,?)', (task_id, actor, stamp, json.dumps(fields))).lastrowid
        changed = before is None or any(before[key] != task[key] for key in
                                        ('title', 'assignee', 'status', 'next_action'))
        if changed or depends_on is not None:
            _offer(db, actor, task, event)
        if task['status'] == 'done' and (before is None or before['status'] != 'done'):
            # Finishing work can unblock dependents that were waiting on it.
            for row in db.execute('SELECT task_id FROM task_deps WHERE depends_on=?', (task_id,)).fetchall():
                _offer(db, actor, db.execute('SELECT * FROM tasks WHERE id=?', (row[0],)).fetchone(), event)
        return _row(db, db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone())


def claim(project, actor, task_id):
    """Take a ready task: it must be yours or 'any', with every dependency done."""
    actor = project.identity(actor)

    def claimable(db, task):
        if task is None or task['archived_at']:
            raise ValueError('Unknown task: ' + task_id)
        if task['status'] != 'ready':
            raise ValueError(f"Task {task_id} is {task['status']}; only ready tasks can be claimed")
        owners = task['assignee'].split(',')
        if task['assignee'] != 'any' and actor not in owners:
            raise ValueError(f"Task {task_id} is assigned to {task['assignee']}")
        blocked = _open_deps(db, task_id)
        if blocked:
            raise ValueError(f'Task {task_id} still depends on: ' + ', '.join(blocked))
    # Checked inside the write transaction, so of two racing claims only one wins.
    return set_task(project, actor, task_id, assignee=actor, status_value='in_progress',
                    _require=claimable)


def _row(db, row):
    task = dict(row)
    task['depends_on'] = [r[0] for r in db.execute(
        'SELECT depends_on FROM task_deps WHERE task_id=? ORDER BY depends_on', (row['id'],))]
    task['blocked_by'] = _open_deps(db, row['id'])
    task.pop('offer_event', None)
    return task


def list_tasks(project, *, assignee=None, include_done=True, include_archived=False, ready=False):
    sql = 'SELECT * FROM tasks WHERE 1=1'
    params = []
    if not include_archived:
        sql += ' AND archived_at IS NULL'
    if not include_done:
        sql += " AND status <> 'done'"
    if ready:
        sql += " AND status = 'ready'"
    sql += ' ORDER BY priority, created_at, id'
    with store.connection(project) as db:
        rows = [_row(db, row) for row in db.execute(sql, params)]
    if assignee:
        rows = [r for r in rows if assignee in r['assignee'].split(',')
                or (ready and r['assignee'] == 'any')]
    if ready:
        rows = [r for r in rows if not r['blocked_by']]
    return rows


def get(project, task_id):
    with store.connection(project) as db:
        row = db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
        if row is None:
            raise ValueError('Unknown task: ' + task_id)
        task = _row(db, row)
        task['history'] = [{'actor': e['actor'], 'at': e['recorded_at'], **json.loads(e['fields_json'])}
                           for e in db.execute('SELECT * FROM task_events WHERE task_id=? ORDER BY seq',
                                               (task_id,))]
        task['subtasks'] = [r[0] for r in db.execute(
            'SELECT id FROM tasks WHERE parent_id=? ORDER BY id', (task_id,))]
        return task


MESSAGE_LIMIT = 200


def detail(project, task_id):
    """Everything the dashboard's task page shows: the task, its history, the tasks
    around it, who reports working on it, and the messages filed under it."""
    if not isinstance(task_id, str) or not TASK_ID.fullmatch(task_id):
        raise ValueError('Unknown task: ' + str(task_id))
    task = get(project, task_id)
    with store.connection(project) as db:
        def brief(ids):
            rows = []
            for other in ids:
                row = db.execute('SELECT id, title, status, assignee, archived_at FROM tasks WHERE id=?',
                                 (other,)).fetchone()
                if row is not None:
                    rows.append(dict(row))
            return rows
        task['parent'] = brief([task['parent_id']])[0] if task['parent_id'] else None
        task['subtasks'] = brief(task['subtasks'])
        task['depends_on'] = brief(task['depends_on'])
        task['dependents'] = brief(r[0] for r in db.execute(
            'SELECT task_id FROM task_deps WHERE depends_on=? ORDER BY task_id', (task_id,)))
        task['working'] = [dict(r) for r in db.execute(
            'SELECT member, state, note, updated_at FROM member_status WHERE task_id=? ORDER BY member',
            (task_id,))]
        rows = db.execute('SELECT * FROM messages WHERE task_id=? ORDER BY seq DESC LIMIT ?',
                          (task_id, MESSAGE_LIMIT + 1)).fetchall()
        messages = []
        for row in reversed(rows[:MESSAGE_LIMIT]):
            message = store.message_dict(db, row)
            message['seen_by'] = [r[0] for r in db.execute(
                'SELECT member FROM seen WHERE message_id=? ORDER BY member', (row['id'],))]
            message.pop('meta', None)
            messages.append(message)
        task['messages'] = messages
        task['messages_truncated'] = len(rows) > MESSAGE_LIMIT
    if task['history']:
        task['created_by'] = task['history'][0]['actor']
    return task


def archive(project, actor, task_ids, *, restore=False):
    """Hide finished or abandoned tasks from the board; history is kept."""
    actor = 'user' if actor == 'user' else project.identity(actor)
    if project.steward and actor not in ('user', project.steward):
        raise ValueError(f'Only the steward ({project.steward}) or the user can archive tasks')
    stamp = store.now()
    with store.connection(project, write=True) as db:
        for task_id in task_ids:
            row = db.execute('SELECT archived_at FROM tasks WHERE id=?', (task_id,)).fetchone()
            if row is None:
                raise ValueError('Unknown task: ' + task_id)
            db.execute('UPDATE tasks SET archived_at=?, updated_at=?, updated_by=? WHERE id=?',
                       (None if restore else stamp, stamp, actor, task_id))
            db.execute('INSERT INTO task_events(task_id, actor, recorded_at, fields_json) VALUES (?,?,?,?)',
                       (task_id, actor, stamp, json.dumps({'archived': not restore})))
    return list(task_ids)
