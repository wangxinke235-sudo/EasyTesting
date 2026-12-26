"""Use a fresh, explicitly authorised identity for Web regression cases."""
import hashlib
import json
import secrets

import pytest
import requests


@pytest.fixture
def identities(tmp_path, monkeypatch):
    users = []
    clients = {}
    for name, project, rights in (
        ("operator", "local", ["read", "run", "manage", "kb.write", "repair", "patch"]),
        ("viewer", "local", ["read"]),
        ("manager", "local", ["read", "common.write"]),
        ("outside", "elsewhere", ["read", "kb.write", "patch", "repair", "run"]),
    ):
        token = secrets.token_hex(32)
        users.append(dict(user=name, sha256=hashlib.sha256(token.encode()).hexdigest(),
                          projects={project: rights}))
        client = requests.Session()
        client.trust_env = False
        client.auth = (name, token)
        clients[name] = client
    path = tmp_path / "grants.json"
    path.write_text(json.dumps(users))
    monkeypatch.setenv("EASYTESTING_ACCESS_FILE", str(path))
    monkeypatch.setenv("FPGA_AUTOTEST_WORKSPACE", str(tmp_path / "empty"))
    yield clients
    for client in clients.values():
        client.close()
