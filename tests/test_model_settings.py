"""
test_model_settings.py —— 管理员在页面上设置大模型（地址、模型名、API Key）
配置写到临时文件，不碰真实的 config.local.env；不连真实模型。
运行：python tests/test_model_settings.py
"""

import _setup  # noqa: F401
import os
import stat
import tempfile

TMP = tempfile.mkdtemp(prefix="model-settings-test-")
CONFIG = os.path.join(TMP, "config.local.env")
os.environ["USERS_DB"] = os.path.join(TMP, "users.sqlite")
os.environ["AUTH_SECRET_FILE"] = os.path.join(TMP, "auth_secret")
os.environ["KB_DIR"] = os.path.join(TMP, "meKnowledge")
os.environ["WORKSPACE_GRANTS_FILE"] = os.path.join(TMP, "grants.json")
os.environ["AGENT_CONFIG_FILE"] = CONFIG
os.makedirs(os.environ["KB_DIR"], exist_ok=True)
with open(CONFIG, "w", encoding="utf-8") as f:
    f.write("# 本机配置\nOPENAI_API_KEY=sk-your-key-here\nOPENAI_BASE_URL=https://api.deepseek.com/v1\n"
            "AGENT_MODEL_NAME=deepseek-flash\nPORT=8000\nERP_TOKEN=keep-me\n")

from meagent.config import settings  # noqa: E402

settings.openai_api_key = "sk-your-key-here"
settings.checkpoint_db = os.path.join(TMP, "checkpoints.sqlite")

from fastapi.testclient import TestClient  # noqa: E402
from meagent import api  # noqa: E402
from meagent.agent import llm  # noqa: E402

BASE = "http://127.0.0.1:8000"
KEY = "sk-test-abcdef123456"
STATE = {}


def client():
    return TestClient(api.app, base_url=BASE)


def test_only_admins_can_see_or_change():
    anon = client()
    assert anon.get("/settings/model").status_code == 401
    root = client()
    assert root.post("/auth/setup", json={"username": "root", "password": "root-pass-1"}).status_code == 200
    STATE["root"] = root
    r = root.post("/users", json={"username": "alice", "password": "alice-init-1", "role": "user"})
    assert r.status_code == 200
    alice = client()
    alice.post("/auth/login", json={"username": "alice", "password": "alice-init-1"})
    alice.post("/auth/password", json={"old_password": "alice-init-1", "new_password": "alice-pass-1"})
    assert alice.get("/settings/model").status_code == 403
    body = {"base_url": "https://evil.example/v1", "agent_model": "x", "api_key": KEY}
    assert alice.post("/settings/model", json=body).status_code == 403
    assert alice.post("/settings/model/test", json=body).status_code == 403


def test_first_save_needs_key_and_validates():
    root = STATE["root"]
    cfg = root.get("/settings/model").json()
    assert cfg == {"base_url": "https://api.deepseek.com/v1", "agent_model": settings.agent_model,
                   "planner_model": settings.planner_model, "key_set": False}
    good = {"base_url": "https://api.deepseek.com/v1", "agent_model": "deepseek-chat"}
    assert "API Key" in root.post("/settings/model", json=good).json()["detail"]
    bad = [
        dict(good, base_url="ftp://x/v1", api_key=KEY),
        dict(good, base_url="https://api.deepseek.com/v1\nOPENAI_API_KEY=stolen", api_key=KEY),
        dict(good, agent_model="deepseek chat", api_key=KEY),
        dict(good, api_key="sk-has space-123"),
        dict(good, api_key="sk-x\nPORT=1"),
        dict(good, api_key="sk-your-key-here"),
    ]
    for body in bad:
        assert root.post("/settings/model", json=body).status_code == 400, body
    assert llm._use_mock_llm()


def test_save_writes_config_and_applies_without_restart():
    root = STATE["root"]
    body = {"base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1/", "agent_model": "qwen-plus",
            "planner_model": "", "api_key": KEY}
    r = root.post("/settings/model", json=body)
    assert r.status_code == 200, r.text
    assert r.json() == {"base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1", "agent_model": "qwen-plus",
                        "planner_model": "qwen-plus", "key_set": True}
    assert KEY not in r.text and KEY not in root.get("/settings/model").text
    assert settings.openai_api_key == KEY and not llm._use_mock_llm()
    assert settings.openai_base_url.endswith("/compatible-mode/v1")
    with open(CONFIG, encoding="utf-8") as f:
        text = f.read()
    assert f"OPENAI_API_KEY={KEY}\n" in text and "PLANNER_MODEL_NAME=qwen-plus\n" in text
    assert "# 本机配置" in text and "PORT=8000" in text and "ERP_TOKEN=keep-me" in text
    assert text.count("OPENAI_API_KEY=") == 1
    assert stat.S_IMODE(os.stat(CONFIG).st_mode) == 0o600


def test_blank_key_keeps_the_saved_one():
    root = STATE["root"]
    r = root.post("/settings/model", json={"base_url": "https://api.deepseek.com/v1", "agent_model": "deepseek-chat",
                                           "planner_model": "deepseek-reasoner", "api_key": ""})
    assert r.status_code == 200 and r.json()["planner_model"] == "deepseek-reasoner"
    assert settings.openai_api_key == KEY
    with open(CONFIG, encoding="utf-8") as f:
        assert f"OPENAI_API_KEY={KEY}" in f.read()


def test_connection_test_rejects_bad_input_before_calling():
    root = STATE["root"]
    r = root.post("/settings/model/test", json={"base_url": "not a url", "agent_model": "deepseek-chat"})
    assert r.status_code == 400 and "http" in r.json()["detail"]


def test_cloud_switch():
    from meagent.agent import local_llm
    root = STATE["root"]
    alice = client()
    alice.post("/auth/login", json={"username": "alice", "password": "alice-pass-1"})
    assert client().get("/settings/cloud").status_code == 401
    assert alice.get("/settings/cloud").json()["cloud_enabled"] is True
    assert alice.post("/settings/cloud", json={"enabled": False}).status_code == 403
    saved = local_llm.available
    try:
        local_llm.available = lambda: False
        r = root.post("/settings/cloud", json={"enabled": False})
        assert r.status_code == 400 and "kb_setup" in r.json()["detail"]
        local_llm.available = lambda: True
        r = root.post("/settings/cloud", json={"enabled": False})
        assert r.status_code == 200 and r.json()["cloud_enabled"] is False
        assert alice.get("/settings/cloud").json()["cloud_enabled"] is False
        assert isinstance(llm.build_llm(), llm._LocalLLM), "关闭后不能再构建云端模型"
        with open(CONFIG, encoding="utf-8") as f:
            text = f.read()
        assert "CLOUD_MODEL_ENABLED=0\n" in text and f"OPENAI_API_KEY={KEY}" in text
        assert root.post("/settings/cloud", json={"enabled": True}).json()["cloud_enabled"] is True
        assert not isinstance(llm.build_llm(), llm._LocalLLM)
    finally:
        local_llm.available = saved
        os.environ.pop("CLOUD_MODEL_ENABLED", None)


def test_save_env_for_setup_scripts():
    from meagent import modelconfig
    try:
        modelconfig.save_env({"EMBED_BACKEND": "ollama", "LOCAL_LLM_OLLAMA_MODEL": "modelscope.cn/unsloth/gemma-3-4b-it-GGUF:Q4_K_M"})
        with open(CONFIG, encoding="utf-8") as f:
            text = f.read()
        assert "EMBED_BACKEND=ollama\n" in text and "LOCAL_LLM_OLLAMA_MODEL=modelscope.cn/unsloth/gemma-3-4b-it-GGUF:Q4_K_M\n" in text
        assert "ERP_TOKEN=keep-me" in text and os.environ["EMBED_BACKEND"] == "ollama"
        for bad in ({"bad name": "x"}, {"EMBED_MODEL": "a b"}, {"EMBED_MODEL": "x\nPORT=1"}):
            try:
                modelconfig.save_env(bad)
                raise AssertionError(bad)
            except modelconfig.ModelConfigError:
                pass
    finally:
        for k in ("EMBED_BACKEND", "LOCAL_LLM_OLLAMA_MODEL"):
            os.environ.pop(k, None)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("ok")
