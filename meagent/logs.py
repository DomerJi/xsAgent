"""
logs.py —— 运行日志：data/logs/agent.log，每天零点换一个文件，保留 LOG_KEEP_DAYS 天（默认 14）。
每轮对话结束记一行：谁、什么任务（截断）、用时、工具和大模型调用次数、token 和估算费用、是否本地兜底、出错原因。
日志里有任务原文，和账号库一样放在 data/（权限 700），不打包。
"""
from __future__ import annotations

import json
import logging
import os
from logging.handlers import TimedRotatingFileHandler

from meagent import paths

logger = logging.getLogger("meagent")


def setup() -> logging.Logger:
    if any(isinstance(h, TimedRotatingFileHandler) for h in logger.handlers):
        return logger
    folder = os.path.join(paths.data_dir(), "logs")
    os.makedirs(folder, mode=0o700, exist_ok=True)
    handler = TimedRotatingFileHandler(os.path.join(folder, "agent.log"), when="midnight",
                                       backupCount=int(os.getenv("LOG_KEEP_DAYS", "14")), encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    return logger


def usage(llm_calls: list[dict]) -> dict:
    return {
        "llm": len(llm_calls),
        "llm_failed": sum(1 for c in llm_calls if not c.get("ok", True)),
        "tokens_in": sum(c.get("tokens_in") or 0 for c in llm_calls),
        "tokens_out": sum(c.get("tokens_out") or 0 for c in llm_calls),
        "cost": round(sum(c.get("cost") or 0 for c in llm_calls), 6),
    }


def task_done(user: dict, thread_id: str, task: str, status: str, seconds: float,
              packed: dict | None = None, error: str = "") -> None:
    packed = packed or {}
    calls = packed.get("call_log") or []
    entry = {
        "user": user.get("username"), "thread": thread_id, "status": status, "seconds": round(seconds, 1),
        "task": (task or "")[:80], "tools": len(calls), "tools_failed": sum(1 for c in calls if not c.get("ok", True)),
        **usage(packed.get("llm_calls") or []),
        "local": any(str(c.get("stage")) == "local_answer" for c in packed.get("llm_calls") or []),
    }
    if error:
        entry["error"] = error[:300]
    (logger.warning if status == "error" else logger.info)("task " + json.dumps(entry, ensure_ascii=False))


def feedback(user: dict, thread_id: str, task: str, value: str) -> None:
    entry = {"user": user.get("username"), "thread": thread_id, "task": (task or "")[:80], "value": value or "cancel"}
    logger.info("feedback " + json.dumps(entry, ensure_ascii=False))
