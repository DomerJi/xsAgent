"""
skills.py —— 本地 Skill 读取
作用：扫描项目 skills/ 目录，每个 skill 一个文件夹，格式与 Agent Skills 一致：
  skills/<名字>/
    SKILL.md      开头 YAML：name、description（什么时候用）、roles（谁能用），下面是操作说明
    references/   参考资料，Agent 需要时再按文件名读取
    scripts/      可执行脚本（.py），只能通过 run_skill_script 运行，每次按任务的审批方式确认
按需加载：规划时只看名字和描述；用到时读 SKILL.md 正文；正文提到的参考文件再单独读取。
权限：roles 写 [admin] 的 skill 只有管理员能看到和使用；不写或包含 user 表示所有登录用户可用。
"""
from __future__ import annotations

import os
import re

from meagent import paths
from meagent.auth import users

SKILL_ROOT = paths.SKILLS_DIR
MAX_FILE_CHARS = 20000
_ROLES = {"user", "admin"}


class SkillError(Exception):
    """skill 请求不合法（不存在、没有权限、路径越界）。消息会原样交给模型和页面。"""


def _parse(text: str) -> tuple[dict, str]:
    """拆出开头 --- 包住的 YAML 和正文。"""
    match = re.match(r"^---\s*\n([\s\S]*?)\n---\s*\n?", text)
    if not match:
        return {}, text
    try:
        import yaml
        meta = yaml.safe_load(match.group(1)) or {}
    except Exception:
        meta = {}
    return (meta if isinstance(meta, dict) else {}), text[match.end():]


def _files(folder: str, suffixes: tuple[str, ...]) -> list[str]:
    if not os.path.isdir(folder):
        return []
    # 下划线开头的是脚本之间共用的辅助模块，不单独运行
    return sorted(f for f in os.listdir(folder)
                  if f.endswith(suffixes) and not f.startswith((".", "_")) and os.path.isfile(os.path.join(folder, f)))


def _script_summary(path: str) -> str:
    """脚本文件开头文档字符串的第一行，用来告诉模型脚本做什么。"""
    try:
        with open(path, encoding="utf-8") as f:
            head = f.read(2000)
    except OSError:
        return ""
    match = re.search(r'"""\s*([^\n"]+)', head)
    return match.group(1).strip() if match else ""


def _load(folder_name: str) -> dict | None:
    folder = os.path.join(SKILL_ROOT, folder_name)
    path = os.path.join(folder, "SKILL.md")
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as f:
        meta, body = _parse(f.read())
    roles = meta.get("roles") or ["user", "admin"]
    if isinstance(roles, str):
        roles = [roles]
    roles = [str(r).strip().lower() for r in roles if str(r).strip().lower() in _ROLES] or ["admin"]
    scripts_dir = os.path.join(folder, "scripts")
    return {
        "name": folder_name,
        "title": str(meta.get("name") or folder_name).strip(),
        "description": " ".join(str(meta.get("description") or "").split()),
        "roles": roles,
        "path": path,
        "body": body.strip(),
        "references": _files(os.path.join(folder, "references"), (".md", ".txt", ".csv", ".json")),
        "scripts": [{"file": s, "summary": _script_summary(os.path.join(scripts_dir, s))}
                    for s in _files(scripts_dir, (".py",))],
    }


def can_use(skill: dict, user: dict | None) -> bool:
    # 没有登录用户（命令行、测试）时不做角色限制
    if user is None or "user" in skill["roles"]:
        return True
    return users.is_admin(user)


def list_skills(user: dict | None = None, check_user: bool = True) -> list[dict]:
    """当前用户能用的 skill。check_user=True 时按 users.current() 过滤。"""
    if not os.path.isdir(SKILL_ROOT):
        return []
    if check_user and user is None:
        user = users.current()
    found = []
    for name in sorted(os.listdir(SKILL_ROOT)):
        skill = _load(name)
        if skill and skill["description"] and can_use(skill, user):
            found.append(skill)
    return found


def get(name: str, user: dict | None = None) -> dict:
    skill_name = (name or "").strip().strip("/")
    if not skill_name:
        raise SkillError("未提供 skill 名称")
    if not re.fullmatch(r"[\w\-\u4e00-\u9fff]+", skill_name):
        raise SkillError(f"skill 名称不合法：{skill_name}")
    skill = _load(skill_name)
    if skill is None or not skill["description"]:
        raise SkillError(skill_empty_reason() or f"未找到名为 {skill_name} 的 skill")
    if not can_use(skill, user if user is not None else users.current()):
        raise SkillError(f"{skill_name} 只有管理员可以使用")
    return skill


def catalog(user: dict | None = None) -> str:
    """给规划器看的目录：每个 skill 一行名字和描述。"""
    lines = []
    for s in list_skills(user):
        extra = "（带脚本，需要可写的授权文件夹）" if s["scripts"] else ""
        lines.append(f"- {s['name']}：{s['description']}{extra}")
    return "\n".join(lines)


def skill_empty_reason() -> str:
    if not os.path.isdir(SKILL_ROOT):
        return "本地没有 skills 目录，本次没有可调用的 skill。"
    if not list_skills():
        return "skills 目录里没有当前用户可用的 skill（SKILL.md 需要写 description）。"
    return ""


def load_skill(name: str, file: str = "", user: dict | None = None) -> str:
    """不带 file：返回 SKILL.md 正文，并列出可按需读取的参考文件和可运行的脚本；
    带 file：返回 references/ 下的这个文件。"""
    try:
        skill = get(name, user)
    except SkillError as e:
        return f"[skill 错误] {e}"
    if file:
        rel = file.strip().removeprefix("references/")
        if rel not in skill["references"]:
            listed = "、".join(skill["references"]) or "无"
            return f"[skill 错误] {skill['name']} 没有参考文件 {file}。可读取的有：{listed}"
        with open(os.path.join(SKILL_ROOT, skill["name"], "references", rel), encoding="utf-8") as f:
            text = f.read()
        return text[:MAX_FILE_CHARS] + ("\n…（内容过长，已截断）" if len(text) > MAX_FILE_CHARS else "")
    parts = [f"# skill：{skill['name']}", skill["body"]]
    if skill["references"]:
        parts.append("可按需读取的参考文件（skill_tool 传 {\"name\": \"" + skill["name"] + "\", \"file\": \"文件名\"}）：\n"
                     + "\n".join(f"- {r}" for r in skill["references"]))
    if skill["scripts"]:
        parts.append("可运行的脚本（用 run_skill_script，每次按任务的审批方式确认）：\n"
                     + "\n".join(f"- {s['file']}：{s['summary']}" for s in skill["scripts"]))
    return "\n\n".join(parts)


def script_path(name: str, script: str, user: dict | None = None) -> str:
    """校验后返回脚本的绝对路径：skill 存在、当前用户有权限、脚本在它的 scripts/ 里。"""
    skill = get(name, user)
    file = (script or "").strip().removeprefix("scripts/")
    if file not in {s["file"] for s in skill["scripts"]}:
        listed = "、".join(s["file"] for s in skill["scripts"]) or "无"
        raise SkillError(f"{skill['name']} 没有脚本 {script}。可运行的有：{listed}")
    return os.path.join(SKILL_ROOT, skill["name"], "scripts", file)
