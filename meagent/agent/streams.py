"""
streams.py —— 正在生成的回答（每轮对话一个缓冲区），给 /answer_stream 实时推给页面。
  - api 在一轮开始时 open、结束（含等待审批）时 close；
  - finalize / local_answer 节点边生成边 push；云端回答不可用、改由本地模型重答时 reset；
  - 页面拿到的只是预览，一轮结束后以保存的完整回答为准。
"""
from __future__ import annotations

import threading
import time

KEEP_SECONDS = 300
_COND = threading.Condition()
_BUFS: dict[str, dict] = {}


def open(sid: str) -> None:  # noqa: A001
    with _COND:
        now = time.time()
        for key in [k for k, b in _BUFS.items() if b["done"] and now - b["t"] > KEEP_SECONDS]:
            del _BUFS[key]
        _BUFS[sid] = {"text": "", "gen": 0, "done": False, "t": now}
        _COND.notify_all()


def push(sid: str | None, delta: str) -> None:
    if not sid or not delta:
        return
    with _COND:
        buf = _BUFS.get(sid)
        if buf and not buf["done"]:
            buf["text"] += delta
            _COND.notify_all()


def reset(sid: str | None, text: str = "") -> None:
    if not sid:
        return
    with _COND:
        buf = _BUFS.get(sid)
        if buf and not buf["done"]:
            buf.update(text=text, gen=buf["gen"] + 1)
            _COND.notify_all()


def close(sid: str) -> None:
    with _COND:
        buf = _BUFS.get(sid)
        if buf:
            buf.update(done=True, t=time.time())
            _COND.notify_all()


def wait(sid: str, gen: int, length: int, timeout: float) -> dict | None:
    """等到有新内容、被重置或结束（最多 timeout 秒），返回快照；缓冲区不存在返回 None。"""
    deadline = time.monotonic() + timeout
    with _COND:
        while True:
            buf = _BUFS.get(sid)
            if buf and (buf["gen"] != gen or len(buf["text"]) > length or buf["done"]):
                return dict(buf)
            left = deadline - time.monotonic()
            if left <= 0:
                return dict(buf) if buf else None
            _COND.wait(left)
