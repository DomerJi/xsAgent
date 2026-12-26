"""
connectors.py —— 接口连接：工具包里的 api 步骤只能调用管理员配置好的接口
{
  "id": "erp", "name": "ERP 系统", "description": "...",
  "base_url": "https://erp.example.com/api",      # 只能访问这个地址下的路径，不跟随跳转
  "auth": {"type": "none|bearer|header|query|basic", "env": "ERP_TOKEN", "name": "X-API-Key", "user_env": "ERP_USER"},
  "headers": {"Accept": "application/json"},
  "allow_private": false,                          # 内网系统要打开；默认不允许访问内网 / 本机地址
  "timeout": 15, "scope": ["财务"],                 # 谁能在工具包里用，和知识库权限一致；[] 表示所有人
  "endpoints": {
    "supplier": {"method": "GET", "path": "/suppliers/{code}", "params": {"lang": "zh"}, "rows": "data.items",
                 "description": "按编码查供应商"}
  }
}
  - 密钥不写进配置：auth.env 写环境变量名，值放在 config.local.env，页面和日志里都看不到；
  - path 里的 {参数} 用工具包步骤给的参数填（会做 URL 编码），其余参数 GET 放查询串、POST 放 JSON 正文；
  - rows：返回 JSON 里记录列表的位置（点号分隔）；指向 {键: 值} 时每个键一行，字段路径用 $key / $value 取。
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import time
from urllib.parse import quote, urlsplit

from meagent.auth import users
from meagent.customtool.model import ToolkitError

AUTH_TYPES = ("none", "bearer", "header", "query", "basic")
METHODS = ("GET", "POST")
MAX_BYTES = 5 * 1024 * 1024
MAX_TIMEOUT = 30
_ID = re.compile(r"^[A-Za-z0-9_\-]{1,40}$")
_ENV = re.compile(r"^[A-Z][A-Z0-9_]{1,60}$")
_BLOCKED_ENV = ("OPENAI_API_KEY", "VISION_API_KEY", "SEARCH_API_KEY", "AUTH_SECRET", "ES_PASSWORD")
EXAMPLES_DIR = os.path.join(os.path.dirname(__file__), "examples", "connectors")


def _dir() -> str:
    from meagent.customtool import store
    path = os.path.join(store.folder(), "connectors")
    os.makedirs(path, mode=0o700, exist_ok=True)
    marker = os.path.join(path, ".examples_installed")
    if not os.path.exists(marker) and os.path.isdir(EXAMPLES_DIR):
        for name in sorted(os.listdir(EXAMPLES_DIR)):
            target = os.path.join(path, name)
            if name.endswith(".json") and not os.path.exists(target):
                with open(os.path.join(EXAMPLES_DIR, name), encoding="utf-8") as src, open(target, "w", encoding="utf-8") as dst:
                    dst.write(src.read())
        with open(marker, "w", encoding="utf-8") as f:
            f.write(str(time.time()))
    return path


def validate(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise ToolkitError("接口配置必须是 JSON 对象")
    cid = str(raw.get("id") or "")
    if not _ID.match(cid):
        raise ToolkitError("接口 id 只能用字母、数字、下划线和短横线")
    name = str(raw.get("name") or "").strip()
    if not name:
        raise ToolkitError("接口要有名称（name）")
    base = str(raw.get("base_url") or "").rstrip("/")
    parts = urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        raise ToolkitError("base_url 要是 http:// 或 https:// 开头的地址，且不能带账号密码")
    auth = dict(raw.get("auth") or {"type": "none"})
    if auth.get("type", "none") not in AUTH_TYPES:
        raise ToolkitError(f"auth.type 只能是 {' / '.join(AUTH_TYPES)}")
    auth["type"] = auth.get("type", "none")
    for key in ("env", "user_env"):
        if auth.get(key) and (not _ENV.match(auth[key]) or auth[key] in _BLOCKED_ENV):
            raise ToolkitError(f"auth.{key} 要写环境变量名（大写字母、数字、下划线），不能用系统自己的密钥变量")
    if auth["type"] != "none" and not auth.get("env"):
        raise ToolkitError("要写明密钥放在哪个环境变量里（auth.env），密钥本身不要写进配置")
    if auth["type"] in ("header", "query") and not auth.get("name"):
        raise ToolkitError("auth.type 是 header / query 时要写明参数名（auth.name）")
    headers = {str(k): str(v) for k, v in (raw.get("headers") or {}).items()}
    if any(k.lower() in ("authorization", "cookie", "host") for k in headers):
        raise ToolkitError("headers 里不能写 Authorization / Cookie / Host，认证请用 auth")
    endpoints = {}
    for ename, ep in (raw.get("endpoints") or {}).items():
        if not _ID.match(str(ename)) or not isinstance(ep, dict):
            raise ToolkitError(f"接口名 {ename} 只能用字母、数字、下划线")
        method = str(ep.get("method") or "GET").upper()
        path = "/" + str(ep.get("path") or "").lstrip("/")
        if method not in METHODS or ".." in path or "://" in path:
            raise ToolkitError(f"接口 {ename}：method 只能是 GET / POST，path 是 base_url 下的相对路径")
        endpoints[ename] = {"method": method, "path": path, "params": dict(ep.get("params") or {}),
                            "body": ep.get("body") if isinstance(ep.get("body"), dict) else None,
                            "rows": str(ep.get("rows") or ""), "description": str(ep.get("description") or "")}
    if not endpoints:
        raise ToolkitError("至少要配置一个接口（endpoints）")
    scope = raw.get("scope") or []
    if not isinstance(scope, list):
        raise ToolkitError("scope 必须是知识库文件夹列表")
    return {"id": cid, "name": name, "description": str(raw.get("description") or ""), "base_url": base,
            "auth": {k: auth[k] for k in ("type", "env", "name", "user_env") if auth.get(k)}, "headers": headers,
            "allow_private": bool(raw.get("allow_private")),
            "timeout": max(1, min(int(raw.get("timeout") or 15), MAX_TIMEOUT)),
            "scope": [str(s) for s in scope], "endpoints": endpoints}


def _path(cid: str) -> str:
    if not _ID.match(cid or ""):
        raise ToolkitError(f"接口 id 不正确：{cid}")
    return os.path.join(_dir(), f"{cid}.json")


def list_all() -> list[dict]:
    out = []
    for name in sorted(os.listdir(_dir())):
        if name.endswith(".json"):
            try:
                with open(os.path.join(_dir(), name), encoding="utf-8") as f:
                    out.append(validate(json.load(f)))
            except (OSError, ValueError, ToolkitError):
                continue
    return out


def get(cid: str) -> dict:
    try:
        with open(_path(cid), encoding="utf-8") as f:
            return validate(json.load(f))
    except FileNotFoundError:
        raise ToolkitError(f"没有这个接口连接：{cid}") from None
    except ValueError as e:
        raise ToolkitError(f"接口配置损坏：{e}") from e


def can_use(user: dict | None, conn: dict) -> bool:
    from meagent.customtool import store
    return store.in_scope(user, conn["scope"])


def secret_ready(conn: dict) -> str:
    """密钥没配好时返回说明，配好了返回空字符串。"""
    auth = conn["auth"]
    missing = [auth[k] for k in ("env", "user_env") if auth.get(k) and not os.getenv(auth[k])]
    return f"接口「{conn['name']}」的密钥还没配置：请在 config.local.env 里设置 {'、'.join(missing)}，然后重启" if missing else ""


def summary(conn: dict, full: bool = False) -> dict:
    out = {"id": conn["id"], "name": conn["name"], "description": conn["description"],
           "endpoints": {k: {"method": v["method"], "path": v["path"], "description": v["description"]}
                         for k, v in conn["endpoints"].items()}}
    if full:
        out.update(config=conn, secret_problem=secret_ready(conn))
    return out


def list_for(user: dict | None) -> list[dict]:
    admin = users.is_admin(user)
    return [summary(c, full=admin) for c in list_all() if admin or can_use(user, c)]


def save(actor: dict, raw: dict) -> dict:
    if not users.is_admin(actor):
        raise ToolkitError("只有管理员可以配置接口连接")
    conn = validate(raw)
    fd = os.open(_path(conn["id"]), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(conn, f, ensure_ascii=False, indent=2)
    return conn


def delete(actor: dict, cid: str, password: str) -> None:
    if not users.is_admin(actor):
        raise ToolkitError("只有管理员可以删除接口连接")
    path = _path(cid)
    if not os.path.exists(path):
        raise ToolkitError(f"没有这个接口连接：{cid}")
    try:
        users.confirm_password(actor["id"], password)
    except users.UserError as e:
        raise ToolkitError(str(e)) from e
    os.remove(path)


# ---------------------------------------------------------------- 调用
def _check_host(conn: dict, host: str) -> None:
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as e:
        raise ToolkitError(f"接口「{conn['name']}」连不上：找不到 {host}") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            raise ToolkitError(f"接口「{conn['name']}」的地址 {host} 不允许访问")
        if (ip.is_private or ip.is_loopback or ip.is_reserved) and not conn["allow_private"]:
            raise ToolkitError(f"接口「{conn['name']}」的地址 {host} 是内网或本机地址；确实要访问内网系统，请管理员在接口配置里打开 allow_private")


def _fill(value, params: dict):
    if isinstance(value, str):
        return re.sub(r"\{([^{}]+)\}", lambda m: str(params.get(m.group(1), m.group(0))), value)
    if isinstance(value, dict):
        return {k: _fill(v, params) for k, v in value.items()}
    if isinstance(value, list):
        return [_fill(v, params) for v in value]
    return value


def request(conn: dict, endpoint: str, params: dict) -> object:
    """调用一次接口，返回解析后的 JSON。出错抛 ToolkitError（不包含密钥）。"""
    import httpx
    ep = conn["endpoints"].get(endpoint)
    if not ep:
        raise ToolkitError(f"接口「{conn['name']}」没有 {endpoint}，现有：{'、'.join(conn['endpoints'])}")
    problem = secret_ready(conn)
    if problem:
        raise ToolkitError(problem)
    params = {**ep["params"], **{k: v for k, v in params.items() if v is not None}}
    used = set(re.findall(r"\{([^{}]+)\}", ep["path"]))
    missing = [p for p in used if p not in params]
    if missing:
        raise ToolkitError(f"接口「{conn['name']}」的 {endpoint} 缺少参数：{'、'.join(missing)}")
    path = re.sub(r"\{([^{}]+)\}", lambda m: quote(str(params[m.group(1)]), safe=""), ep["path"])
    url = conn["base_url"] + path
    if urlsplit(url).hostname != urlsplit(conn["base_url"]).hostname:
        raise ToolkitError("接口地址不合法")
    _check_host(conn, urlsplit(url).hostname)
    rest = {k: v for k, v in params.items() if k not in used}
    headers, query = dict(conn["headers"]), {}
    auth, kwargs = conn["auth"], {}
    secret = os.getenv(auth.get("env") or "") or ""
    if auth["type"] == "bearer":
        headers["Authorization"] = f"Bearer {secret}"
    elif auth["type"] == "header":
        headers[auth["name"]] = secret
    elif auth["type"] == "query":
        query[auth["name"]] = secret
    elif auth["type"] == "basic":
        kwargs["auth"] = (os.getenv(auth.get("user_env") or "") or "", secret)
    if ep["method"] == "GET":
        query.update({k: v for k, v in rest.items()})
    else:
        kwargs["json"] = {**_fill(ep["body"] or {}, params), **rest}
    try:
        with httpx.Client(timeout=conn["timeout"], follow_redirects=False) as client:
            with client.stream(ep["method"], url, params=query, headers=headers, **kwargs) as resp:
                if resp.status_code >= 300:
                    raise ToolkitError(f"接口「{conn['name']}」返回 {resp.status_code}")
                body = b""
                for chunk in resp.iter_bytes():
                    body += chunk
                    if len(body) > MAX_BYTES:
                        raise ToolkitError(f"接口「{conn['name']}」返回的数据超过 5 MB")
    except httpx.HTTPError as e:
        raise ToolkitError(f"接口「{conn['name']}」调用失败（{type(e).__name__}）") from None
    try:
        return json.loads(body.decode("utf-8-sig"))
    except ValueError:
        raise ToolkitError(f"接口「{conn['name']}」返回的不是 JSON") from None


def dig(data, path: str):
    for part in [p for p in (path or "").split(".") if p]:
        if isinstance(data, dict):
            data = data.get(part)
        elif isinstance(data, list) and part.isdigit() and int(part) < len(data):
            data = data[int(part)]
        else:
            return None
    return data


def records(data, rows_path: str) -> list[dict]:
    """把返回的 JSON 变成记录列表。"""
    data = dig(data, rows_path)
    if isinstance(data, list):
        return [d if isinstance(d, dict) else {"$value": d} for d in data]
    if isinstance(data, dict):
        if data and all(not isinstance(v, (dict, list)) for v in data.values()) and rows_path:
            return [{"$key": k, "$value": v} for k, v in data.items()]
        if data and all(isinstance(v, dict) for v in data.values()) and rows_path:
            return [{"$key": k, **v} for k, v in data.items()]
        return [data]
    return [] if data is None else [{"$value": data}]


def pick(record: dict, path: str):
    if path in ("$key", "$value"):
        return record.get(path)
    return dig(record, path)


def test(actor: dict, cid: str, endpoint: str, params: dict) -> dict:
    if not users.is_admin(actor):
        raise ToolkitError("只有管理员可以测试接口连接")
    conn = get(cid)
    rows = records(request(conn, endpoint, params or {}), conn["endpoints"].get(endpoint, {}).get("rows", ""))
    return {"count": len(rows), "sample": json.loads(json.dumps(rows[:3], ensure_ascii=False, default=str))}
