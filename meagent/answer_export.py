"""
answer_export.py —— 把一轮回答导出成 Word：复用 office-docs 的 make_docx.py（标题、列表、表格、代码块、加粗）。
回答里的图片链接不下载，换成「[图片：说明]」文字。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile

from meagent import paths

SCRIPT = os.path.join(paths.PROJECT_ROOT, "skills", "office-docs", "scripts", "make_docx.py")
IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
TIMEOUT = 60


class ExportError(Exception):
    pass


def file_stem(task: str) -> str:
    """下载文件名：取提问的前 30 个字，去掉文件名里不能用的字符。"""
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", task or "").strip(" .")
    return (name[:30].strip() or "回答")


def to_docx(task: str, answer: str) -> bytes:
    markdown = IMAGE.sub(lambda m: f"[图片：{m.group(1) or '无说明'}]", answer or "").strip()
    if not markdown:
        raise ExportError("这轮没有回答内容，无法导出")
    with tempfile.TemporaryDirectory(prefix="answer-docx-") as tmp:
        payload = {"path": "answer.docx", "title": file_stem(task), "markdown": markdown}
        try:
            proc = subprocess.run([sys.executable, SCRIPT], input=json.dumps(payload, ensure_ascii=False),
                                  capture_output=True, text=True, cwd=tmp, timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            raise ExportError("生成 Word 超时")
        out = os.path.join(tmp, "answer.docx")
        if proc.returncode != 0 or not os.path.isfile(out):
            detail = (proc.stdout.strip() or proc.stderr.strip().splitlines()[-1:] or ["未知错误"])
            raise ExportError(f"生成 Word 失败：{detail if isinstance(detail, str) else detail[0]}"[:300])
        with open(out, "rb") as f:
            return f.read()
