import shlex

import pytest

from nerv import cli, console, project as projects, scaffold, wizard


def scripted(answers):
    queue = list(answers)
    asked = []

    def ask(question):
        asked.append(question)
        if not queue:
            raise AssertionError('Unexpected question: ' + question)
        return queue.pop(0)
    return ask, asked


@pytest.fixture
def all_installed(monkeypatch):
    monkeypatch.setattr(wizard, 'installed', lambda: ['codex', 'claude', 'opencode'])


def test_wizard_asks_member_by_member_and_writes_a_valid_config(tmp_path, monkeypatch, all_installed):
    monkeypatch.setenv('NERV_COMMAND', 'nerv')
    ask, asked = scripted([
        'ozone',                                   # project name
        'claude', 'claude', '', 'peer', 'y',       # member 1: id, runtime, cwd, template, add another
        'codex-a', 'codex', '', '', '', 'y',       # member 2: id, runtime, account [~/.codex], cwd, template [peer]
        'codex-b', 'codex', '', '../ozone-b', '', 'n',  # member 3: account [~/.codex-codex-b], own cwd
        'y', 'product=claude,codex-a', '',         # groups
        '',                                        # create? [Y]
    ])
    name, team, groups = wizard.run(tmp_path, ask=ask, say=lambda *_: None)
    assert name == 'ozone' and [m['id'] for m in team] == ['claude', 'codex-a', 'codex-b']
    assert team[1]['codex_home'] == '~/.codex' and team[2]['codex_home'] == '~/.codex-codex-b'
    assert team[2]['cwd'] == '../ozone-b' and groups == {'product': ['claude', 'codex-a']}

    project, _ = scaffold.init(tmp_path, name=name, team=team, groups=groups)
    assert project.groups == {'product': ['claude', 'codex-a']}
    assert project.members['codex-b'].codex_home == '~/.codex-codex-b'
    assert project.members['codex-b'].cwd == '../ozone-b'
    role = (tmp_path / '.nerv' / 'roles' / 'codex-a.md').read_text()
    assert 'peer engineer' in role and 'codex-a' in role


def test_wizard_reprompts_invalid_and_duplicate_ids(tmp_path, all_installed):
    said = []
    ask, _ = scripted(['', 'All', 'ada', 'codex', '', '', 'blank', 'y',
                       'ada', 'bob', 'claude', '', '', 'n', 'y'])
    _, team, _ = wizard.run(tmp_path, ask=ask, say=said.append)
    assert [m['id'] for m in team] == ['ada', 'bob']
    assert team[0]['template'] == 'member'
    assert any('Invalid member id' in s for s in said) and any('Duplicate' in s for s in said)


def test_declining_creates_nothing(tmp_path, all_installed):
    ask, _ = scripted(['', 'ada', 'codex', '', '', '', 'n', 'n'])
    with pytest.raises(KeyboardInterrupt):
        wizard.run(tmp_path, ask=ask, say=lambda *_: None)


def test_flags_keep_init_non_interactive(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('NERV_COMMAND', 'nerv')
    monkeypatch.setattr('sys.stdin.isatty', lambda: True)
    monkeypatch.setattr(wizard, 'run', lambda *a, **k: pytest.fail('should not prompt'))
    assert cli.main(['--root', str(tmp_path), 'init', '--no-input']) == 0
    assert list(projects.load(tmp_path).members) == ['lead', 'builder', 'reviewer']


def test_ghostty_tabs_hide_tmux_and_never_touch_the_main_session(monkeypatch):
    monkeypatch.delenv('NERV_TMUX_SOCKET', raising=False)
    monkeypatch.setattr(console.tmux.shutil, 'which', lambda name: '/opt/homebrew/bin/tmux')
    argv = shlex.split(console.view_command('nerv-x', 'nerv-x-lead', 'lead'))
    assert argv[0].startswith('/') and argv[0].endswith('tmux')  # Ghostty's PATH lacks Homebrew
    assert argv[1:7] == ['new-session', '-A', '-s', 'nerv-x-lead', '-t', 'nerv-x']
    text = ' '.join(argv)
    for option in ('status off', 'mouse on', 'prefix None', 'set-titles on'):
        assert f'set-option {option}' in text
    assert argv[-3:] == ['select-window', '-t', 'lead']


def test_default_terminal(monkeypatch, tmp_path):
    monkeypatch.setattr(console.sys, 'platform', 'darwin')
    monkeypatch.delenv('SSH_CONNECTION', raising=False)
    monkeypatch.setattr(console.Path, 'home', lambda: tmp_path)
    (tmp_path / 'Applications' / 'Ghostty.app').mkdir(parents=True)
    assert console.default_terminal() == 'ghostty'
    monkeypatch.setenv('SSH_CONNECTION', '1.2.3.4 1 5.6.7.8 22')
    assert console.default_terminal() == 'tmux'
    monkeypatch.delenv('SSH_CONNECTION')
    monkeypatch.setattr(console.sys, 'platform', 'linux')
    assert console.default_terminal() == 'tmux'
