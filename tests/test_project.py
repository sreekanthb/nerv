import pytest

from nerv import project as projects
from nerv.project import ConfigError, parse_config


def test_members_load_in_file_order(project):
    assert list(project.members) == ['lead', 'builder', 'reviewer']
    assert project.members['builder'].runtime == 'codex'
    assert project.members['lead'].name == 'Lead'


def test_find_root_walks_up(project, tmp_path):
    nested = project.root / 'src' / 'deep'
    nested.mkdir(parents=True)
    assert projects.find_root(nested) == project.root


def test_find_root_outside_project_fails(tmp_path, monkeypatch):
    monkeypatch.delenv('NERV_ROOT', raising=False)
    with pytest.raises(ConfigError):
        projects.find_root(tmp_path)


def test_env_root_wins(project, tmp_path, monkeypatch):
    monkeypatch.setenv('NERV_ROOT', str(project.root))
    assert projects.find_root(tmp_path) == project.root


@pytest.mark.parametrize('members, message', [
    ({'all': {'runtime': 'codex'}}, 'reserved'),
    ({'Bad_ID': {'runtime': 'codex'}}, 'Invalid member id'),
    ({'a': {'runtime': 'gpt'}}, 'runtime must be'),
    ({'a': {'runtime': 'claude', 'codex_home': '~/.x'}}, 'codex_home only'),
    ({'a': {'runtime': 'codex', 'surprise': 1}}, 'unknown keys'),
])
def test_invalid_members_are_rejected(tmp_path, members, message):
    with pytest.raises(ConfigError, match=message):
        parse_config(tmp_path, {'members': members})


def test_steward_must_be_a_member(tmp_path):
    with pytest.raises(ConfigError, match='steward'):
        parse_config(tmp_path, {'project': {'steward': 'ghost'}, 'members': {'a': {'runtime': 'codex'}}})


def test_delivery_overrides(tmp_path):
    project = parse_config(tmp_path, {'members': {}, 'delivery': {'max_attempts': 3}})
    assert project.delivery['max_attempts'] == 3
    with pytest.raises(ConfigError):
        parse_config(tmp_path, {'delivery': {'max_attempts': 0}})


def test_recipients_expand_and_exclude_sender(project):
    assert project.recipients('all', 'lead') == ['builder', 'reviewer']
    assert project.recipients('Builder, user', 'lead') == ['builder', 'user']
    with pytest.raises(ValueError):
        project.recipients('lead', 'lead')
    with pytest.raises(ValueError):
        project.recipients('ghost', 'lead')


def test_session_name_is_stable_and_safe(project):
    name = project.session_name()
    assert name == project.session_name()
    assert name.startswith('nerv-app-')


def test_groups_expand_like_all(tmp_path):
    project = parse_config(tmp_path, {
        'members': {'a': {'runtime': 'codex'}, 'b': {'runtime': 'claude'}, 'c': {'runtime': 'codex'}},
        'groups': {'product': ['a', 'b']}})
    assert project.recipients('product', 'a') == ['b']
    assert project.recipients('product,c', 'user') == ['a', 'b', 'c']


@pytest.mark.parametrize('groups', [{'a': ['b']}, {'all': ['a']}, {'g': []}, {'g': ['ghost']}])
def test_invalid_groups(tmp_path, groups):
    with pytest.raises(ConfigError):
        parse_config(tmp_path, {'members': {'a': {'runtime': 'codex'}, 'b': {'runtime': 'codex'}},
                                'groups': groups})


def test_member_cwd_is_relative_to_root(tmp_path):
    project = parse_config(tmp_path, {'members': {'org': {'runtime': 'opencode', 'cwd': '../org'},
                                                  'x': {'runtime': 'codex'}}})
    assert project.members['org'].workdir(project) == (tmp_path.parent / 'org').resolve()
    assert project.members['x'].workdir(project) == tmp_path
