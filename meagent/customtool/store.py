"""
store.py —— 工具包的保存、读取、权限与删除
  - 每个工具包一个 JSON 文件，放在 data/customtools/（权限 700，不打包）；
  - 第一次使用时把 examples/ 里的示例装进去，之后删掉也不会再自动出现；
  - 谁能用：和知识库权限一致。scope 里的知识库文件夹，用户有其中任意一个（或它的上级）的查阅权限即可；
    scope 为空表示所有登录用户；private 表示只有创建人能用。管理员能看到全部，用来管理；
  - 谁能建：所有登录用户。普通用户只能共享给自己有权限的知识库文件夹（不写 scope 就是只有自己能用），
    读取的知识库路径和用到的接口连接也要有权限；
  - 谁能改、删：创建人和管理员。删除前要再输入一次自己的登录密码。
"""
from __future__ import annotations

import json
import os
import shutil
import time

from meagent import paths
from meagent.auth import users
from meagent.customtool import folders
from meagent.customtool.model import ToolkitError, validate

EXAMPLES_DIR = os.path.join(os.path.dirname(__file__), "examples")
PRESET_LABEL = {"invoice": "发票常用字段", "contract": "合同常用字段"}


def folder() -> str:
    return _dir()


def _dir() -> str:
    path = os.getenv("CUSTOMTOOL_DIR") or paths.data("customtools")
    os.makedirs(path, mode=0o700, exist_ok=True)
    marker = os.path.join(path, ".examples_installed")
    installed: list[str] = []
    if os.path.exists(marker):
        with open(marker, encoding="utf-8") as f:
            text = f.read().strip()
        try:
            installed = json.loads(text) if text.startswith("[") else ["bank_reconcile.json"]
        except ValueError:
            installed = ["bank_reconcile.json"]
    new = [n for n in sorted(os.listdir(EXAMPLES_DIR)) if n.endswith(".json") and n not in installed]
    if new:
        for name in new:
            target = os.path.join(path, name)
            if not os.path.exists(target):
                shutil.copy(os.path.join(EXAMPLES_DIR, name), target)
                os.chmod(target, 0o600)
        with open(marker, "w", encoding="utf-8") as f:
            json.dump(installed + new, f)
    return path


def install_examples() -> list[str]:
    """把自带的示例工具包重新装回来（已存在的不覆盖），返回装上的 id。"""
    added = []
    for name in sorted(os.listdir(EXAMPLES_DIR)):
        target = os.path.join(_dir(), name)
        if name.endswith(".json") and not os.path.exists(target):
            shutil.copy(os.path.join(EXAMPLES_DIR, name), target)
            os.chmod(target, 0o600)
            added.append(name[:-5])
    return added


def _path(tid: str) -> str:
    validate({"id": tid, "name": "x", "steps": [{"id": "r", "op": "report"}]})  # 只用来检查 id 格式
    return os.path.join(_dir(), f"{tid}.json")


def _load_all() -> list[dict]:
    out = []
    for name in sorted(os.listdir(_dir())):
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(_dir(), name), encoding="utf-8") as f:
                out.append(validate(json.load(f)))
        except (OSError, ValueError, ToolkitError):
            continue  # 配置坏了的工具包不显示，也不影响其他工具包
    return out


def in_scope(user: dict | None, scope: list[str]) -> bool:
    if not user:
        return False
    if users.is_admin(user):
        return True
    scope = [s.strip("/") for s in scope or []]
    if not scope or "" in scope:
        return True
    mine = list(user.get("kb_folders") or [])
    return "" in mine or any(s == f or s.startswith(f + "/") for s in scope for f in mine)


def can_use(user: dict | None, tk: dict) -> bool:
    if not user:
        return False
    if tk.get("private"):
        return users.is_admin(user) or tk.get("created_by") == user.get("username")
    return in_scope(user, tk.get("scope") or [])


def can_edit(user: dict | None, tk: dict) -> bool:
    return bool(user) and (users.is_admin(user) or (tk.get("created_by") or "") == user.get("username"))


def summary(tk: dict, user: dict | None = None) -> dict:
    if tk.get("private"):
        labels = [f"仅 {tk.get('created_by') or '创建人'} 自己"]
    else:
        labels = [users.folder_label(s) for s in tk["scope"]] or ["所有用户"]
    return {
        "id": tk["id"], "name": tk["name"], "description": tk["description"],
        "scope": tk["scope"], "scope_labels": labels, "private": tk.get("private", False),
        "steps": [{"id": s["id"], "title": s["title"], "op": s["op"], "input": s.get("input"),
                   "fields": list((s.get("fields") or {}).keys()) or ([PRESET_LABEL[s["preset"]]] if s.get("preset") else [])}
                  for s in tk["steps"]],
        "folder": folders.dir_name(tk), "folder_inputs": folders.input_dirs(tk),
        "version": tk["version"], "created_by": tk.get("created_by") or "",
        "can_edit": can_edit(user, tk),
    }


def list_for(user: dict | None) -> list[dict]:
    return [summary(tk, user) for tk in _load_all() if can_use(user, tk)]


def config_for(tid: str, user: dict | None) -> dict:
    tk = get(tid, user)
    if not can_edit(user, tk):
        raise ToolkitError("只有创建人和管理员可以修改这个工具包")
    return tk


def check_permissions(actor: dict, tk: dict) -> None:
    """普通用户建的工具包：只能共享给自己有权限的知识库文件夹，读取的知识库路径、用到的接口都要有权限。"""
    from meagent.customtool import connectors
    admin = users.is_admin(actor)
    if not admin:
        mine = list(actor.get("kb_folders") or [])
        if not tk["scope"] or "" in [s.strip("/") for s in tk["scope"]]:
            if "" not in mine:
                tk["private"] = True
        else:
            outside = [s for s in tk["scope"] if not in_scope(actor, [s])]
            if outside:
                raise ToolkitError(f"你没有这些知识库文件夹的权限，不能共享给它们：{'、'.join(outside)}")
    for step in tk["steps"]:
        inp = step.get("input") or {}
        if inp.get("source") == "kb" and not users.can_read_kb(actor, inp["path"] + "/_"):
            if not users.can_read_kb(actor, inp["path"]):
                raise ToolkitError(f"「{step['title']}」：你没有知识库「{inp['path']}」的查阅权限")
        if step["op"] == "api":
            conn = connectors.get(step["connector"])
            if not connectors.can_use(actor, conn):
                raise ToolkitError(f"「{step['title']}」：你没有使用接口「{conn['name']}」的权限")
            if step["endpoint"] not in conn["endpoints"]:
                raise ToolkitError(f"「{step['title']}」：接口「{conn['name']}」没有 {step['endpoint']}，"
                                   f"现有：{'、'.join(conn['endpoints'])}")


def get(tid: str, user: dict | None) -> dict:
    path = _path(tid)
    try:
        with open(path, encoding="utf-8") as f:
            tk = validate(json.load(f))
    except FileNotFoundError:
        raise ToolkitError(f"没有这个工具包：{tid}（可能已被删除）") from None
    except ValueError as e:
        raise ToolkitError(f"工具包配置损坏：{e}") from e
    if not can_use(user, tk):
        raise ToolkitError(f"你没有使用工具包「{tk['name']}」的权限（需要知识库文件夹：{'、'.join(tk['scope'])}）")
    return tk


def save(actor: dict, raw: dict, new: bool = False) -> dict:
    """新建（new=True，id 已存在时报错）或修改。创建人和创建时间以文件里已有的为准，不能靠提交的内容改掉。"""
    if not actor:
        raise ToolkitError("请先登录")
    tk = validate(raw)
    path = _path(tk["id"])
    if os.path.exists(path):
        if new:
            raise ToolkitError(f"已经有 id 为 {tk['id']} 的工具包，换一个 id")
        with open(path, encoding="utf-8") as f:
            old = json.load(f)
        if not can_edit(actor, old):
            raise ToolkitError("只有创建人和管理员可以修改这个工具包")
        tk["version"] = int(old.get("version") or 1) + 1
        tk["created_by"], tk["created_at"] = old.get("created_by") or "", old.get("created_at") or 0
    else:
        tk["version"], tk["created_by"], tk["created_at"] = 1, actor["username"], time.time()
    check_permissions(actor, tk)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(tk, f, ensure_ascii=False, indent=2)
    return tk


def delete(actor: dict, tid: str, password: str) -> None:
    path = _path(tid)
    if not os.path.exists(path):
        raise ToolkitError(f"没有这个工具包：{tid}")
    with open(path, encoding="utf-8") as f:
        try:
            owner_ok = can_edit(actor, json.load(f))
        except ValueError:
            owner_ok = users.is_admin(actor)
    if not owner_ok:
        raise ToolkitError("只有创建人和管理员可以删除这个工具包")
    try:
        users.confirm_password(actor["id"], password)
    except users.UserError as e:
        raise ToolkitError(str(e)) from e
    os.remove(path)
