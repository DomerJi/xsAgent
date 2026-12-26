"""
modelconfig.py —— 管理员在页面上设置大模型接口：地址、模型名、API Key。
保存到 config.local.env（权限 600），并立即更新运行中的配置，不用重启。
API Key 只写不读：接口只返回「是否已设置」，页面上留空表示保持原来的 Key。
页面顶部的「云端模型」开关也存在 config.local.env（CLOUD_MODEL_ENABLED），Windows 和 macOS 一样。
"""
from __future__ import annotations

import os
import re
from urllib.parse import urlsplit

from meagent import paths
from meagent.config import settings

PLACEHOLDER_KEYS = {"", "sk-your-key-here", "your-key"}
_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,99}$")
_KEY = re.compile(r"^[\x21-\x7e]{8,300}$")


class ModelConfigError(ValueError):
    pass


def config_file() -> str:
    return os.getenv("AGENT_CONFIG_FILE") or paths.CONFIG_FILE


def key_set() -> bool:
    return (settings.openai_api_key or "").strip() not in PLACEHOLDER_KEYS


def current() -> dict:
    return {
        "base_url": settings.openai_base_url,
        "agent_model": settings.agent_model,
        "planner_model": settings.planner_model,
        "key_set": key_set(),
    }


def _clean(base_url: str, agent_model: str, planner_model: str, api_key: str) -> dict:
    base_url = (base_url or "").strip().rstrip("/")
    parts = urlsplit(base_url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password \
            or parts.query or parts.fragment or any(c.isspace() for c in base_url):
        raise ModelConfigError("接口地址要以 http:// 或 https:// 开头，例如 https://api.deepseek.com/v1")
    agent_model = (agent_model or "").strip()
    planner_model = (planner_model or "").strip() or agent_model
    for name in (agent_model, planner_model):
        if not _MODEL.match(name):
            raise ModelConfigError("模型名只能包含字母、数字和 . _ - : / @ +，例如 deepseek-chat")
    api_key = (api_key or "").strip()
    if api_key and (not _KEY.match(api_key) or api_key in PLACEHOLDER_KEYS or any(c in api_key for c in "\"'#")):
        raise ModelConfigError("API Key 格式不对：不能有空格、引号或 #，长度 8～300")
    return {"OPENAI_BASE_URL": base_url, "AGENT_MODEL_NAME": agent_model,
            "PLANNER_MODEL_NAME": planner_model, "OPENAI_API_KEY": api_key}


def _write(values: dict) -> None:
    path = config_file()
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    else:
        example = os.path.join(paths.PROJECT_ROOT, "config.example.env")
        lines = open(example, encoding="utf-8").read().splitlines() if os.path.exists(example) else []
    done = set()
    out = []
    for line in lines:
        m = re.match(r"^\s*(?:export\s+)?([A-Z0-9_]+)\s*=", line)
        name = m.group(1) if m else ""
        if name in values:
            if name not in done:
                out.append(f"{name}={values[name]}")
                done.add(name)
            continue
        out.append(line)
    out += [f"{name}={value}" for name, value in values.items() if name not in done]
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def save(base_url: str, agent_model: str, planner_model: str, api_key: str = "") -> dict:
    values = _clean(base_url, agent_model, planner_model, api_key)
    if not values["OPENAI_API_KEY"]:
        if not key_set():
            raise ModelConfigError("请填写 API Key")
        values.pop("OPENAI_API_KEY")
    _write(values)
    os.environ.update(values)
    settings.openai_base_url = values["OPENAI_BASE_URL"]
    settings.agent_model = values["AGENT_MODEL_NAME"]
    settings.planner_model = values["PLANNER_MODEL_NAME"]
    if "OPENAI_API_KEY" in values:
        settings.openai_api_key = values["OPENAI_API_KEY"]
    return current()


_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_ENV_VALUE = re.compile(r"^[\x21-\x7e]{0,300}$")


def save_env(values: dict) -> None:
    """安装脚本写本机配置用（如 kb_setup 改用 Ollama 时），保留文件里的其他设置。"""
    for name, value in values.items():
        if not _ENV_NAME.match(name) or not _ENV_VALUE.match(value) or any(c in value for c in "\"'#"):
            raise ModelConfigError(f"配置项格式不对：{name}")
    _write(values)
    os.environ.update(values)


def cloud_enabled() -> bool:
    """页面顶部的「云端模型」开关；关闭后所有对话只用本地模型，不向云端模型发送任何内容。"""
    return (os.getenv("CLOUD_MODEL_ENABLED") or "1").strip().lower() not in ("0", "false", "no", "off")


def setup_script() -> str:
    return "kb_setup.bat" if os.name == "nt" else "kb_setup.command"


def cloud_status() -> dict:
    from meagent.agent import local_llm
    return {"cloud_enabled": cloud_enabled(), "local_available": local_llm.available(),
            "local_model": local_llm.model_name(), "setup_script": setup_script()}


def set_cloud_enabled(enabled: bool) -> dict:
    from meagent.agent import local_llm
    if not enabled and not local_llm.available():
        raise ModelConfigError(f"还没有安装本地模型，不能关闭云端模型。请先双击 {setup_script()} 安装知识库组件")
    value = "1" if enabled else "0"
    _write({"CLOUD_MODEL_ENABLED": value})
    os.environ["CLOUD_MODEL_ENABLED"] = value
    return cloud_status()


def test(base_url: str, agent_model: str, planner_model: str, api_key: str = "") -> str:
    """用填写的值（Key 留空则用已保存的）向模型发一句很短的话，返回模型名；失败抛 ModelConfigError。"""
    values = _clean(base_url, agent_model, planner_model, api_key)
    key = values["OPENAI_API_KEY"] or (settings.openai_api_key if key_set() else "")
    if not key:
        raise ModelConfigError("请填写 API Key")
    try:
        from langchain_openai import ChatOpenAI
    except ImportError as e:
        raise ModelConfigError("没有安装 langchain-openai") from e
    llm = ChatOpenAI(model=values["AGENT_MODEL_NAME"], api_key=key, base_url=values["OPENAI_BASE_URL"],
                     timeout=20, max_retries=0, max_tokens=8)
    try:
        llm.invoke("回复：好")
    except Exception as e:  # noqa: BLE001  把接口错误转成提示，不带出 Key
        msg = str(e).replace(key, "***")
        status = getattr(e, "status_code", None)
        if status == 401:
            msg = "API Key 不正确（401）"
        elif status == 404:
            msg = "接口地址或模型名不对（404）"
        raise ModelConfigError("连接失败：" + msg[:300]) from e
    return values["AGENT_MODEL_NAME"]
