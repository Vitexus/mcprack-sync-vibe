"""Where the client keeps its files, Windows included."""

from pathlib import Path

import pytest

from mcprack_sync_vibe import __main__ as paths


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for name in ("HERMES_HOME", "CLINE_DIR", "CODEX_HOME", "VIBE_HOME", "XDG_CONFIG_HOME",
                 "OMP_PROFILE", "PI_PROFILE", "PI_CONFIG_DIR", "PI_CODING_AGENT_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    return tmp_path


def test_vibe_home(home, monkeypatch):
    assert paths.vibe_config_path() == home / ".vibe" / "config.toml"
    monkeypatch.setenv("VIBE_HOME", str(home / "own"))
    assert paths.vibe_config_path() == home / "own" / "config.toml"
