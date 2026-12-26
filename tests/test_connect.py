"""
test_connect.py —— 局域网访问和「连接」二维码
运行：python tests/test_connect.py
"""

import _setup  # noqa: F401
import os
import tempfile

TMP = tempfile.mkdtemp(prefix="connect-test-")
os.environ["USERS_DB"] = os.path.join(TMP, "users.sqlite")
os.environ["AUTH_SECRET_FILE"] = os.path.join(TMP, "auth_secret")
os.environ["KB_DIR"] = os.path.join(TMP, "meKnowledge")
os.environ["WORKSPACE_GRANTS_FILE"] = os.path.join(TMP, "grants.json")
os.environ["PORT"] = "8000"
os.makedirs(os.environ["KB_DIR"], exist_ok=True)

from meagent.config import settings  # noqa: E402

settings.openai_api_key = "sk-your-key-here"
settings.checkpoint_db = os.path.join(TMP, "checkpoints.sqlite")

from fastapi.testclient import TestClient  # noqa: E402
from meagent import api, netinfo  # noqa: E402

BASE = "http://127.0.0.1:8000"


def client():
    return TestClient(api.app, base_url=BASE)


def test_lan_host_is_accepted_and_foreign_host_is_not():
    c = client()
    assert c.get("/health").status_code == 200
    assert c.get("/health", headers={"Host": "evil.example"}).status_code == 403
    ips = netinfo.lan_ips()
    if not ips:
        return
    host = f"{ips[0]}:8000"
    ok = c.get("/health", headers={"Host": host})
    assert ok.status_code == 200, ok.text
    denied = c.post("/auth/login", json={"username": "nobody", "password": "x"},
                    headers={"Host": host, "Origin": "https://evil.example"})
    assert denied.status_code == 403
    allowed = c.get("/auth/status", headers={"Host": host, "Origin": f"http://{ips[0]}:8000"})
    assert allowed.status_code == 200


def test_connect_qr_points_at_the_lan_address():
    c = client()
    info = c.get("/connect")
    assert info.status_code == 200
    data = info.json()
    assert data["local"].startswith("http://127.0.0.1:")
    svg = c.get("/connect.svg")
    if not data["urls"]:
        assert svg.status_code == 404
        return
    assert data["url"] == data["urls"][0]
    assert data["url"].startswith("http://") and data["url"].endswith(":8000/")
    assert netinfo.lan_ips()[0] in data["url"]
    assert svg.status_code == 200 and "image/svg+xml" in svg.headers["content-type"]
    assert b"<svg" in svg.content
    assert c.get("/connect", headers={"Host": "evil.example"}).status_code == 403


if __name__ == "__main__":
    test_lan_host_is_accepted_and_foreign_host_is_not()
    test_connect_qr_points_at_the_lan_address()
    print("ok")
