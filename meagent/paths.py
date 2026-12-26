"""
paths.py —— 项目里所有固定位置的唯一来源。

  - PROJECT_ROOT：项目根目录（meagent 包的上一级）。工作区安全检查把它整个视为禁区。
  - DATA_DIR：运行时数据（账号库、知识库索引、对话记录、密钥、Elasticsearch 数据、日志），
    默认 data/，可用 AGENT_DATA_DIR 改位置；目录权限 700，不进打包文件。
"""
from __future__ import annotations

import os

PROJECT_ROOT = os.path.realpath(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

CONFIG_FILE = os.path.join(PROJECT_ROOT, "config.local.env")
STATIC_DIR = os.path.join(PROJECT_ROOT, "static")
SKILLS_DIR = os.path.join(PROJECT_ROOT, "skills")
MODELS_DIR = os.path.join(PROJECT_ROOT, "vendor", "models")
KB_DIR = os.path.join(PROJECT_ROOT, "meKnowledge")


def data_dir() -> str:
    path = os.getenv("AGENT_DATA_DIR") or os.path.join(PROJECT_ROOT, "data")
    if not os.path.isdir(path):
        os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def data(name: str) -> str:
    return os.path.join(data_dir(), name)


def backup_dir() -> str:
    return os.getenv("BACKUP_DIR") or os.path.join(data_dir(), "backups")


def protected_dirs() -> list[str]:
    """任何人都不能把这些目录选作任务文件夹，命令沙箱也禁止读写（数据和备份可以放在项目外）。"""
    dirs = []
    for d in (PROJECT_ROOT, data_dir(), backup_dir(), os.getenv("KB_DIR") or KB_DIR):
        real = os.path.realpath(d)
        if real not in dirs:
            dirs.append(real)
    return dirs
