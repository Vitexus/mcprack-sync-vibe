import os
import argparse
import hashlib

import pytest
import tomli

from mcprack_sync_vibe import __main__ as vibe

SETTINGS = argparse.Namespace(url="https://m.example", token="tok", trusted_origins=(), allow_insecure=False)
URL = "https://m.example/proxy/mcp/"


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    remote = {}
    monkeypatch.setattr("mcprack_client.cli.fetch_client_config", lambda *a, **k: {"mcpServers": dict(remote)})

    def _run(servers, remove_missing=False):
        remote.clear()
        remote.update(servers)
        args = argparse.Namespace(remove_missing=remove_missing)
        config, code, _ = vibe.build_config_and_report(SETTINGS, args)
        if code == 0:
            vibe._write_vibe_config(config)
            vibe._save_managed(args.managed_names)
        return code

    return _run


def servers():
    with vibe.vibe_config_path().open("rb") as fp:
        return {s["name"]: s for s in tomli.load(fp)["mcp_servers"]}


def entry(n):
    return {"type": "http", "url": URL + str(n)}


def test_remove_missing_adds_updates_and_removes_only_managed(run):
    assert run({"a": entry(1)}, remove_missing=True) == 0
    path = vibe.vibe_config_path()
    path.write_text(path.read_text() + '\n[[mcp_servers]]\nname = "mine"\nurl = "http://x"\n')
    assert run({"b": entry(2)}, remove_missing=True) == 0
    assert sorted(servers()) == ["b", "mine"]


def test_oauth_entry_gets_the_token(run):
    run({"a": entry(1)})
    assert servers()["a"]["auth"]["headers"] == {"Authorization": "Bearer tok"}
    assert os.name == "nt" or vibe.vibe_config_path().stat().st_mode & 0o777 == 0o600


def test_sse_is_written_as_http(run):
    run({"a": {"type": "sse", "url": URL + "1"}})
    assert servers()["a"]["transport"] == "http"


def test_local_login_and_settings_survive(run):
    path = vibe.vibe_config_path()
    path.parent.mkdir(parents=True)
    path.write_text(f'''[[mcp_servers]]
name = "a"
url = "{URL}1"
disabled = true
auth = {{ type = "oauth" }}
''')
    run({"a": entry(1)})
    assert servers()["a"]["auth"] == {"type": "oauth"}
    assert servers()["a"]["disabled"] is True


@pytest.mark.parametrize("bad", [
    {"type": "stdio", "command": "sh"},
    {"type": "http", "url": "https://evil.example/mcp"},
])
def test_unsafe_answer_writes_nothing(run, bad):
    assert run({"a": bad}) == 3
    assert not vibe.vibe_config_path().exists()


def test_sync_writes_the_selected_skills_into_vibe_home(tmp_path, monkeypatch):
    content = "---\nname: demo\ndescription: A demo skill.\n---\nBody.\n"
    sha = hashlib.sha256(content.encode()).hexdigest()
    bundle = {
        "id": "demo",
        "digest": hashlib.sha256(f"SKILL.md\0{sha}\0text\n".encode()).hexdigest(),
        "files": [{"path": "SKILL.md", "content": content, "sha256": sha, "kind": "text", "executable": False}],
    }
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "vibe-home"))
    monkeypatch.setenv("MCPRACK_URL", "https://m.example")
    monkeypatch.setenv("MCPRACK_TOKEN", "tok")
    monkeypatch.setattr("mcprack_client.cli.fetch_client_config", lambda *a, **k: {"mcpServers": {}})
    monkeypatch.setattr("mcprack_client.cli.fetch_skills", lambda *a, **k: [{"id": "demo", "has_scripts": False}])
    monkeypatch.setattr("mcprack_client.cli.fetch_skill_bundle", lambda *a, **k: bundle)
    argv = ["--config", str(tmp_path / "client.env"), "sync"]
    target = tmp_path / "vibe-home" / "skills" / "demo" / "SKILL.md"

    assert vibe.main([*argv, "--no-skills"]) == 0
    assert not target.exists()
    assert vibe.main(argv) == 0
    assert target.read_text() == content

    def no_config(*args, **kwargs):
        raise vibe.McprackApiError('HTTP 404: {"error":{"code":"no_config"}}', status=404)

    monkeypatch.setattr("mcprack_client.cli.fetch_client_config", no_config)
    target.unlink()
    target.parent.joinpath(".mcprack-managed").unlink()
    target.parent.rmdir()
    assert vibe.main(argv) == 0
    assert target.read_text() == content
