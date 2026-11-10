import pytest


@pytest.fixture(autouse=True)
def _appdata_temporal(tmp_path, monkeypatch):
    """Les proves no escriuen mai al %APPDATA%\RecomotorAHK de veritat."""
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
