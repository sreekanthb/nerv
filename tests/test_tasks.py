import pytest

from nerv import board, tasks


def offers(project, member):
    return [m['task'] for m in board.inbox(project, member) if m['kind'] == 'task']


def test_ids_and_defaults(project):
    first = tasks.set_task(project, 'lead', title='Parser')
    second = tasks.set_task(project, 'user', title='Lexer', priority=0)
    assert (first['id'], second['id']) == ('T-1', 'T-2')
    assert first['status'] == 'ready' and first['assignee'] == 'any'
    assert [t['id'] for t in tasks.list_tasks(project)] == ['T-2', 'T-1']  # priority first


def test_ready_task_is_offered_to_assignee(project):
    task = tasks.set_task(project, 'lead', title='Parser', assignee='builder')
    assert offers(project, 'builder') == [task['id']]
    assert offers(project, 'reviewer') == []


def test_offer_retires_when_task_changes(project):
    task = tasks.set_task(project, 'lead', title='Parser', assignee='builder')
    tasks.set_task(project, 'lead', task['id'], assignee='reviewer')
    assert offers(project, 'builder') == []
    assert offers(project, 'reviewer') == [task['id']]


def test_claim_moves_to_in_progress_and_clears_offer(project):
    task = tasks.set_task(project, 'lead', title='Parser', assignee='builder')
    claimed = tasks.claim(project, 'builder', task['id'])
    assert claimed['status'] == 'in_progress'
    assert offers(project, 'builder') == []
    with pytest.raises(ValueError, match='only ready'):
        tasks.claim(project, 'builder', task['id'])


def test_claim_requires_assignment(project):
    task = tasks.set_task(project, 'lead', title='Parser', assignee='builder')
    with pytest.raises(ValueError, match='assigned to builder'):
        tasks.claim(project, 'reviewer', task['id'])
    anyone = tasks.set_task(project, 'lead', title='Docs', assignee='any')
    assert tasks.claim(project, 'reviewer', anyone['id'])['assignee'] == 'reviewer'


def test_dependencies_gate_offers_and_claims(project):
    base = tasks.set_task(project, 'lead', title='Schema', assignee='builder')
    api = tasks.set_task(project, 'lead', title='API', assignee='reviewer', depends_on=[base['id']])
    assert api['blocked_by'] == [base['id']]
    assert offers(project, 'reviewer') == []
    with pytest.raises(ValueError, match='depends on'):
        tasks.claim(project, 'reviewer', api['id'])
    assert tasks.list_tasks(project, assignee='reviewer', ready=True) == []
    tasks.set_task(project, 'builder', base['id'], status_value='done')
    assert offers(project, 'reviewer') == [api['id']]
    assert [t['id'] for t in tasks.list_tasks(project, assignee='reviewer', ready=True)] == [api['id']]


def test_adding_a_dependency_retires_an_existing_offer(project):
    base = tasks.set_task(project, 'lead', title='Schema')
    api = tasks.set_task(project, 'lead', title='API', assignee='builder')
    assert offers(project, 'builder') == [api['id']]
    tasks.set_task(project, 'lead', api['id'], depends_on=[base['id']])
    assert offers(project, 'builder') == []


def test_cycles_are_rejected(project):
    a = tasks.set_task(project, 'lead', title='A')
    b = tasks.set_task(project, 'lead', title='B', depends_on=[a['id']])
    with pytest.raises(ValueError, match='cycle'):
        tasks.set_task(project, 'lead', a['id'], depends_on=[b['id']])
    tasks.set_task(project, 'lead', b['id'], parent=a['id'])
    with pytest.raises(ValueError, match='cycle'):
        tasks.set_task(project, 'lead', a['id'], parent=b['id'])


def test_status_aliases_and_validation(project):
    task = tasks.set_task(project, 'lead', title='X', status_value='In progress')
    assert task['status'] == 'in_progress'
    with pytest.raises(ValueError):
        tasks.set_task(project, 'lead', task['id'], status_value='someday')
    with pytest.raises(ValueError):
        tasks.set_task(project, 'lead', task['id'], priority=9)
    with pytest.raises(ValueError):
        tasks.set_task(project, 'lead', task['id'], assignee='ghost')
    with pytest.raises(ValueError):
        tasks.set_task(project, 'lead', title='bad id', task_id='1-x')


def test_history_and_subtasks(project):
    epic = tasks.set_task(project, 'lead', title='Epic')
    child = tasks.set_task(project, 'lead', title='Child', parent=epic['id'])
    tasks.set_task(project, 'builder', child['id'], status_value='review')
    detail = tasks.get(project, epic['id'])
    assert detail['subtasks'] == [child['id']]
    assert [e['actor'] for e in tasks.get(project, child['id'])['history']] == ['lead', 'builder']


def test_archive_respects_steward(project, monkeypatch):
    task = tasks.set_task(project, 'lead', title='Old')
    project.steward = 'lead'
    with pytest.raises(ValueError, match='steward'):
        tasks.archive(project, 'builder', [task['id']])
    tasks.archive(project, 'lead', [task['id']])
    assert tasks.list_tasks(project) == []
    with pytest.raises(ValueError, match='archived'):
        tasks.set_task(project, 'lead', task['id'], status_value='done')
    tasks.archive(project, 'user', [task['id']], restore=True)
    assert len(tasks.list_tasks(project)) == 1


def test_two_racing_claims_cannot_both_win(project, monkeypatch):
    """The claim check runs in the same transaction as the write."""
    task = tasks.set_task(project, 'lead', title='Open to anyone', assignee='any')
    real = tasks.set_task
    raced = []

    def rival_claims_first(*args, **options):
        if not raced:  # the reviewer's claim lands between the builder's check and write
            raced.append(real(project, 'reviewer', task['id'], assignee='reviewer',
                              status_value='in_progress'))
        return real(*args, **options)
    monkeypatch.setattr(tasks, 'set_task', rival_claims_first)
    with pytest.raises(ValueError, match='only ready tasks can be claimed'):
        tasks.claim(project, 'builder', task['id'])
    assert tasks.get(project, task['id'])['assignee'] == 'reviewer'
