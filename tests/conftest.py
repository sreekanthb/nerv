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
