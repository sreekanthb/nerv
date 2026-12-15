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
    """Never call the real agent CLIs for login checks in tests. Returns the real
    functions for tests that exercise them without running a CLI."""
    from nerv.runtimes import claude, codex, opencode
    real = {}
    for adapter in (claude, codex, opencode):
        real[adapter.NAME] = adapter.logged_in
        monkeypatch.setattr(adapter, 'logged_in', lambda member: None)
    return real


@pytest.fixture(autouse=True)
def private_lan_password(tmp_path, monkeypatch):
    """Keep the LAN password out of the real ~/.nerv during tests."""
    from nerv import web
    path = tmp_path / 'home-nerv' / 'lan-password'
    monkeypatch.setattr(web, 'lan_password_path', lambda: path)
    return path
