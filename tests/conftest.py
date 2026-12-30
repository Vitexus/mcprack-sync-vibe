"""The user has one confirmed server group (selection is tested in mcprack-client)."""

import pytest

from mcprack_client import api


@pytest.fixture(autouse=True)
def one_group(monkeypatch):
    group = {"id": 1, "name": "g", "server_names": []}
    for module in ("mcprack_client.cli", "mcprack_sync_vibe.__main__"):
        monkeypatch.setattr(f"{module}.fetch_groups", lambda *a, **kw: [group])
        monkeypatch.setattr(f"{module}.choose_groups", lambda *a, **kw: [group])
    real = api._api_get

    def confirmed(base_url, token, path, **kwargs):
        payload = real(base_url, token, path, **kwargs)
        if path.startswith("/api/v1/me/config/"):
            payload["data"]["group"] = 1
        return payload

    monkeypatch.setattr(api, "_api_get", confirmed)
