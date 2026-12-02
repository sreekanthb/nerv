from nerv import accounts
from nerv.project import Member
from nerv.runtimes import codex


def _two_accounts(project, monkeypatch, tmp_path, state):
    project.members['reviewer'] = Member('reviewer', 'Reviewer', 'codex', None, [], {}, str(tmp_path / 'c2'))
    monkeypatch.setattr(codex, 'logged_in', lambda m: state[codex.account(m)])
    monkeypatch.setattr(codex, 'after_login', lambda m: None)
    return codex.account(project.members['builder']), codex.account(project.members['reviewer'])


def test_shared_account_logs_in_once_and_in_order(project, monkeypatch, tmp_path):
    state = {}
    first, second = _two_accounts(project, monkeypatch, tmp_path, state)
    state.update({first: False, second: False})
    project.members['extra'] = Member('extra', 'Extra', 'codex', None, [], {}, None)  # shares builder's account
    ran, prompts = [], []

    def run(argv, env, check):
        ran.append(env['CODEX_HOME'])
        state[env['CODEX_HOME']] = True
    missing = accounts.ensure(project, interactive=True, log=lambda *_: None,
                              ask=lambda q: prompts.append(q) or '', run=run)
    assert missing == set() and ran == [first, second]
    assert prompts[0].startswith('[1/2] builder, extra') and prompts[1].startswith('[2/2] reviewer')


def test_declined_or_failed_login_skips_members(project, monkeypatch, tmp_path):
    state = {}
    first, second = _two_accounts(project, monkeypatch, tmp_path, state)
    state.update({first: False, second: False})
    answers = iter(['n', 'y'])
    missing = accounts.ensure(project, interactive=True, log=lambda *_: None,
                              ask=lambda q: next(answers), run=lambda *a, **k: None)
    assert missing == {'builder', 'reviewer'}


def test_no_terminal_never_prompts(project, monkeypatch, tmp_path):
    state = {}
    first, second = _two_accounts(project, monkeypatch, tmp_path, state)
    state.update({first: True, second: False})
    logs = []
    missing = accounts.ensure(project, interactive=False, log=logs.append,
                              ask=lambda q: 1 / 0, run=lambda *a, **k: 1 / 0)
    assert missing == {'reviewer'} and 'nerv login' in logs[0]
