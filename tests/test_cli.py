import json

import pytest

from nerv import cli, scaffold, shutdown, tmux
from nerv.runtimes import codex


def run(capsys, *argv):
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def test_end_to_end_message_flow(project, capsys):
    root = str(project.root)
    code, out, _ = run(capsys, '--root', root, '--as', 'lead', 'send', '--to', 'builder', '-m', 'Hello builder')
    assert code == 0
    mid = out.strip()
    code, out, _ = run(capsys, '--root', root, '--as', 'builder', 'inbox')
    assert mid in out and 'ACK' in out
    code, out, _ = run(capsys, '--root', root, '--as', 'builder', 'ack', mid, '-m', 'On it')
    assert code == 0
    code, out, _ = run(capsys, '--root', root, '--as', 'builder', '--json', 'inbox')
    assert json.loads(out) == []


def test_task_commands(project, capsys):
    root = str(project.root)
    assert run(capsys, '--root', root, 'task', 'add', 'Parser', '--to', 'builder', '-p', '1')[0] == 0
    assert run(capsys, '--root', root, 'task', 'add', 'Docs', '--depends-on', 'T-1')[0] == 0
    code, out, _ = run(capsys, '--root', root, 'tasks')
    assert 'T-1' in out and 'waits on T-1' in out
    assert run(capsys, '--root', root, '--as', 'builder', 'task', 'claim', 'T-1')[0] == 0
    code, out, _ = run(capsys, '--root', root, '--as', 'builder', 'brief')
    assert 'T-1' in out and 'in_progress' in out
    assert run(capsys, '--root', root, '--as', 'builder', 'task', 'done', 'T-1')[0] == 0
    code, out, _ = run(capsys, '--root', root, '--json', 'task', 'show', 'T-2')
    assert json.loads(out)['blocked_by'] == []


def test_member_only_commands_need_identity(project, capsys):
    code, _, err = run(capsys, '--root', str(project.root), 'report', 'busy')
    assert code == 1 and '--as' in err


def test_errors_are_one_line(project, capsys):
    code, _, err = run(capsys, '--root', str(project.root), '--as', 'ghost', 'inbox')
    assert code == 1 and err.startswith('nerv: Unknown member')


def test_status_and_doctor(project, capsys):
    root = str(project.root)
    code, out, _ = run(capsys, '--root', root, 'status')
    assert code == 0 and 'relay=stopped' in out
    code, out, _ = run(capsys, '--root', root, '--json', 'doctor')
    assert json.loads(out)['board'] is True


def test_init_via_cli(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv('NERV_COMMAND', 'nerv')
    code, out, _ = run(capsys, '--root', str(tmp_path), 'init', '--member', 'solo=codex')
    assert code == 0 and 'solo (codex)' in out
    assert (tmp_path / '.nerv' / 'roles' / 'solo.md').exists()
    assert not (tmp_path / 'CLAUDE.md').exists()  # no Claude members, no CLAUDE.md


def test_init_is_idempotent_and_keeps_agents_md(tmp_path, monkeypatch):
    monkeypatch.setenv('NERV_COMMAND', 'nerv')
    (tmp_path / 'AGENTS.md').write_text('# Existing rules\n\nKeep tests green.\n')
    scaffold.init(tmp_path, members=['a=claude'])
    _, created = scaffold.init(tmp_path)
    text = (tmp_path / 'AGENTS.md').read_text()
    assert text.startswith('# Existing rules') and text.count('nerv:begin') == 1
    assert created == []
    assert (tmp_path / 'CLAUDE.md').read_text() == '@AGENTS.md\n'


@pytest.mark.parametrize('action', ['attach', 'forget'])
def test_running_member_keeps_its_session_binding(project, capsys, monkeypatch, action):
    original = {'runtime': 'codex', 'thread': '00000000-0000-4000-8000-000000000001'}
    replacement = dict(original, thread='00000000-0000-4000-8000-000000000002')
    project.save_binding('builder', original)
    monkeypatch.setattr(tmux, 'available', lambda: True)
    monkeypatch.setattr(tmux, 'windows', lambda s: {'builder': {'dead': False}})
    monkeypatch.setattr(codex, 'attach', lambda *args: replacement)
    args = ('sessions', action, 'builder') + ((replacement['thread'],) if action == 'attach' else ())

    code, _, error = run(capsys, '--root', str(project.root), *args)
    assert code == 1 and 'close its window' in error
    assert project.bindings()['builder'] == original


def test_stopped_member_can_attach_a_validated_session(project, capsys, monkeypatch):
    replacement = {'runtime': 'codex', 'thread': '00000000-0000-4000-8000-000000000002'}
    monkeypatch.setattr(tmux, 'available', lambda: True)
    monkeypatch.setattr(tmux, 'windows', lambda s: {'builder': {'dead': True}})
    monkeypatch.setattr(codex, 'attach', lambda *args: replacement)

    code, _, _ = run(capsys, '--root', str(project.root), 'sessions', 'attach',
                     'builder', replacement['thread'])
    assert code == 0 and project.bindings()['builder'] == replacement


def test_down_reports_failed_cleanup_and_retries_the_same_request(project, capsys, monkeypatch):
    monkeypatch.setattr(tmux, 'available', lambda: False)
    left = ['dashboard on port 8765']
    monkeypatch.setattr(shutdown, 'verify_stopped', lambda *args: list(left))
    args = ('--root', str(project.root), 'down')

    code, out, error = run(capsys, *args, '--force')
    assert code == 1 and 'Console stopped' not in out and '8765' in error
    failed = shutdown.read_state(project)
    assert failed['phase'] == 'stop_failed'

    left.clear()
    code, out, error = run(capsys, *args)
    assert code == 0 and 'Console stopped' in out and not error
    done = shutdown.read_state(project)
    assert done['id'] == failed['id'] and done['phase'] == 'stopped'


def test_version_names_the_build(capsys, monkeypatch):
    import nerv
    monkeypatch.setattr(nerv, 'build', lambda: 'abc1234, ~/Dev/labs/nerv')
    code, out, _ = run(capsys, '--version')
    assert code == 0 and out.strip() == f'nerv {nerv.__version__} (abc1234, ~/Dev/labs/nerv)'
    monkeypatch.setattr(nerv, 'build', lambda: None)
    assert run(capsys, '--version')[1].strip() == f'nerv {nerv.__version__}'
