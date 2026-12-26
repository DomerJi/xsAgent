"""
folders.py —— 工具包在任务文件夹里的「工具包同名」文件夹
  任务文件夹/
    月度银行对账/            选择工具包时创建（已存在就不动）
      银行流水/  账簿/       工具包读取的文件夹也一起创建，把要处理的文件放进去
      结果_12_24_09_30/      每次运行完成后新建，放报告.md 和异常清单.xlsx
  - 读取时先找「工具包同名」文件夹里的路径，找不到再找任务文件夹根目录（兼容直接放在根目录的文件）；
  - 只有可写任务才会创建文件夹并保存结果；可读任务仍可分析并在页面查看结果。
"""
from __future__ import annotations

import os
import re
import shutil
import time

from meagent.tools import workspace

RESULT_PREFIX = "结果_"


def dir_name(tk: dict) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", tk["name"]).strip(" .")
    return name or tk["id"]


def input_dirs(tk: dict) -> list[str]:
    """工具包从任务文件夹读取的文件夹（相对路径）。路径写的是单个文件时取它所在的文件夹。"""
    out = []
    for step in tk["steps"]:
        inp = step.get("input") or {}
        if inp.get("source") != "workspace" or not inp.get("path"):
            continue
        path = inp["path"].strip("/")
        if os.path.splitext(path)[1]:
            path = os.path.dirname(path)
        if path and path not in out:
            out.append(path)
    return out


def prepare(tk: dict, folder: str) -> list[str]:
    """创建「工具包同名」文件夹和它要读取的文件夹，返回新建的（相对任务文件夹的）路径。"""
    base = os.path.realpath(folder)
    root = os.path.join(base, dir_name(tk))
    created = []
    for path in [root] + [os.path.join(root, d) for d in input_dirs(tk)]:
        path = workspace.confined_path(path, base)
        if not os.path.isdir(path):
            os.makedirs(path, exist_ok=True)
            created.append(os.path.relpath(path, base))
    return created


def save_results(tk: dict, folder: str, markdown: str, export_file: str = "") -> str:
    """把报告和异常清单写到「工具包同名/结果_月_日_时_分」，返回这个文件夹（相对任务文件夹）。"""
    base = os.path.realpath(folder)
    root = os.path.join(base, dir_name(tk))
    stamp = RESULT_PREFIX + time.strftime("%m_%d_%H_%M")
    target, n = os.path.join(root, stamp), 2
    while True:
        target = workspace.confined_path(target, base)
        try:
            os.makedirs(target)
            break
        except FileExistsError:
            target, n = os.path.join(root, f"{stamp}_{n}"), n + 1
    try:
        with open(os.path.join(target, "报告.md"), "x", encoding="utf-8") as f:
            f.write(re.sub(r"\]\(/toolkits/exports/[^)]+\)", "](./异常清单.xlsx)", markdown))
        if export_file:
            shutil.copyfile(export_file, os.path.join(target, "异常清单.xlsx"))
    except OSError:
        shutil.rmtree(target, ignore_errors=True)
        raise
    return os.path.relpath(target, base)
