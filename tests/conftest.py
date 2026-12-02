import pytest

from nerv import scaffold


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A fresh project with lead (claude), builder and reviewer (codex)."""
    monkeypatch.delenv('NERV_MEMBER', raising=False)
    monkeypatch.delenv('NERV_ROOT', raising=False)
    monkeypatch.setenv('NERV_COMMAND', 'nerv')
    root = tmp_path / 'app'
    root.mkdir()
    result, _ = scaffold.init(root, name='app', members=['lead=claude', 'builder=codex', 'reviewer=codex'])
    return result


@pytest.fixture(autouse=True)
def no_real_logins(monkeypatch):
    """Never call the real agent CLIs for login checks in tests."""
    from nerv.runtimes import claude, codex, opencode
    for adapter in (claude, codex, opencode):
        monkeypatch.setattr(adapter, 'logged_in', lambda member: None)
