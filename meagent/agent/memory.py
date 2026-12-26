"""
memory.py —— 记忆系统
作用：
  短期记忆：对话窗口 messages（存 LangGraph state + checkpoint 持久化）。
  长期记忆：向量库（这里用内存向量库 + 可选持久化），存用户画像/历史结论。
  摘要压缩：窗口过长时把旧消息压成摘要，防上下文溢出。
可能面对的情况与微调：
  - 长期记忆召回不准：调 top_k、加 rerank、做混合检索。
  - 摘要丢信息：保留最近 N 条原文 + 更早的做摘要。
  - 多用户隔离：按 user_id 建命名空间/过滤。
"""
from __future__ import annotations
from typing import List
try:
    from langchain_core.messages import BaseMessage, SystemMessage, HumanMessage, AIMessage
    from langchain_core.documents import Document
    from langchain_core.embeddings import Embeddings
except Exception:  # 离线回退：定义最小占位，保证模块可导入
    class BaseMessage:  # type: ignore
        def __init__(self, content=""):
            self.content = content
    class SystemMessage(BaseMessage):  # type: ignore
        pass
    class HumanMessage(BaseMessage):  # type: ignore
        pass
    class AIMessage(BaseMessage):  # type: ignore
        pass
    class Document:  # type: ignore
        def __init__(self, page_content=""):
            self.page_content = page_content
    class Embeddings:  # type: ignore
        pass
import json
import math
import os
import re

# 回答风格类的偏好对所有任务都适用，和具体问题语义上不像，不能按相似度筛掉
STYLE_RE = re.compile(r"回答|回复|格式|表格|语气|简洁|简短|详细|中文|英文|称呼|结论先行|markdown|列表|口语|正式", re.I)
PREFIX_RE = re.compile(r"^(?:请|帮我)?(?:记住|以后都?|今后都?)[:：，,\s]*")
# BGE-M3 余弦相似度：实测相关的 0.50～0.63，无关的 0.25～0.47
MIN_SIMILARITY = float(os.getenv("MEMORY_MIN_SIMILARITY", "0.45"))


def _core(text: str) -> str:
    return PREFIX_RE.sub("", text).strip() or text


def _cos(a: List[float], b: List[float]) -> float:
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return sum(x * y for x, y in zip(a, b)) / (na * nb) if na and nb else 0.0


def _bigrams(text: str) -> set:
    t = re.sub(r"\s+", "", text.lower())
    return {t[i:i + 2] for i in range(len(t) - 1)} or {t}


def _overlap(a: str, b: str) -> float:
    x, y = _bigrams(a), _bigrams(b)
    return len(x & y) / (len(x | y) or 1)


class MemoryStore:
    """长期记忆，按用户隔离。登录用户（整数 id）的记忆持久化在用户库里（含缓存的向量）；
    其他键（命令行、测试用的 "default"）只放在内存里。
    检索：不超过 k 条时全部返回；更多时风格类偏好全带上（最多 k 条），其余按 BGE-M3 语义取最相关的 k 条，
    向量模型不可用时改按字词重合度。"""
    def __init__(self):
        self._docs: dict[str, List[Document]] = {}
        self._vecs: dict[str, List[float]] = {}

    def _items(self, user_id) -> List[dict]:
        if isinstance(user_id, int):
            from meagent.auth import users
            return users.list_memories(user_id, with_vectors=True)
        return [{"id": None, "text": d.page_content, "vec": None} for d in self._docs.get(user_id, [])]

    def _texts(self, user_id) -> List[str]:
        return [m["text"] for m in self._items(user_id)]

    def _vectors(self, items: List[dict]) -> List[List[float]]:
        from meagent.kb import core as kb
        out: List[List[float] | None] = []
        for it in items:
            vec = it.get("vec")
            out.append(json.loads(vec) if isinstance(vec, str) and vec else self._vecs.get(it["text"]))
        missing = [i for i, v in enumerate(out) if v is None]
        if missing:
            fresh = kb.embed([_core(items[i]["text"]) for i in missing])
            saved = {}
            for i, v in zip(missing, fresh):
                out[i] = v
                if items[i].get("id") is None:
                    self._vecs[items[i]["text"]] = v
                else:
                    saved[items[i]["id"]] = v
            if saved:
                from meagent.auth import users
                users.set_memory_vectors(saved)
        return out  # type: ignore[return-value]

    def _rank(self, query: str, items: List[dict]) -> List[dict]:
        try:
            from meagent.kb import core as kb
            q = kb.embed([query])[0]
            scored = [(_cos(q, v), it) for v, it in zip(self._vectors(items), items)]
            scored = [(s, it) for s, it in scored if s >= MIN_SIMILARITY]
        except Exception:
            scored = [(_overlap(query, _core(it["text"])), it) for it in items]
            scored = [(s, it) for s, it in scored if s > 0]
        scored.sort(key=lambda p: -p[0])
        return [it for _, it in scored]

    def add(self, user_id, text: str):
        if isinstance(user_id, int):
            from meagent.auth import users
            users.add_memory(user_id, text)
            return
        self._docs.setdefault(user_id, []).append(Document(page_content=text))

    def count(self, user_id) -> int:
        return len(self._texts(user_id))

    def search(self, user_id, query: str, k: int = 3) -> List[str]:
        items = self._items(user_id)
        if len(items) <= k:
            return [it["text"] for it in items]
        style = [it for it in items if STYLE_RE.search(it["text"])]
        topical = [it for it in items if not STYLE_RE.search(it["text"])]
        return [it["text"] for it in style[-k:]] + [it["text"] for it in self._rank(query, topical)[:k]]


memory = MemoryStore()


def summarize_messages(messages, keep_last: int = 6):
    """上下文压缩：保留最近 keep_last 条，更早的折叠为一条系统摘要。
    微调：keep_last 视模型窗口调整；摘要可用 LLM 生成更高质量版本。
    """
    if len(messages) <= keep_last:
        return messages
    head, tail = messages[:-keep_last], messages[-keep_last:]
    brief = "；".join(m.content[:60] for m in head if hasattr(m, "content"))
    summary = SystemMessage(content=f"[历史摘要] {brief}")
    return [summary] + tail