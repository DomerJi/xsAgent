"""
kb/calibrate.py —— 按当前知识库内容自动定相关度阈值
  - 无关问题：内置一组和公司资料无关的问题（可在 data/kb_probes.json 里换成自己的），看它们在知识库里最高能拿到多少分；
  - 相关问题：从知识库随机抽片段，截取其中一句话当问题，看它能拿到多少分；
  - 阈值放在两者之间、偏向无关一侧（真实提问是换了说法的，比截取的原句难匹配）；
  - 每次更新 / 重建知识库后自动运行；环境变量 KB_MIN_RELEVANCE / KB_STRONG_RELEVANCE 手动设置时以手动为准。
用法：python -m meagent.kb calibrate
"""
from __future__ import annotations

import json
import re
import time

from meagent import paths
from meagent.kb import core

IRRELEVANT_PROBES = [
    "河北省邯郸市有多少人口", "红烧肉怎么做才好吃", "世界杯历史上夺冠次数最多的国家", "量子纠缠是什么原理",
    "怎么给猫剪指甲", "推荐几部科幻电影", "珠穆朗玛峰有多高", "如何治疗普通感冒",
    "Python 快速排序怎么写", "唐诗三百首里有哪些名篇", "明天适合去爬山吗", "比特币的价格走势",
    "怎样提高跑步速度", "火星上有没有水", "吉他入门先学什么和弦", "法国大革命的起因",
    "如何种植多肉植物", "光合作用的过程", "钢琴和小提琴哪个难学", "长城是哪个朝代修建的",
    "怎么挑选西瓜", "黑洞是怎么形成的", "马拉松全程多少公里", "如何学习一门外语",
]
MIN_CHUNKS = 20        # 片段太少时统计不稳定，不校准
RELEVANT_SAMPLES = 24
TOWARD_NOISE = 0.35    # 阈值在「无关上限」和「相关下限」之间的位置，越小越宽松
FLOOR, CEILING = 0.70, 0.85
STRONG_GAP = 0.025


def _probes() -> list[str]:
    try:
        with open(paths.data("kb_probes.json"), encoding="utf-8") as f:
            custom = json.load(f).get("irrelevant") or []
        return [str(q) for q in custom if str(q).strip()] or IRRELEVANT_PROBES
    except (OSError, ValueError, AttributeError):
        return IRRELEVANT_PROBES


def _best_score(vector: list[float]) -> float:
    hits = core._es("POST", f"/{core.ALIAS}/_search", {
        "size": 1, "_source": False, "knn": {"field": "vector", "query_vector": vector, "k": 1, "num_candidates": 100},
    }).get("hits", {}).get("hits", [])
    return float(hits[0]["_score"]) if hits else 0.0


def _fragment(text: str) -> str:
    sentences = sorted((s.strip() for s in re.split(r"[。！？；\n!?;]+", text) if len(s.strip()) >= 10),
                       key=len, reverse=True)
    if not sentences:
        return ""
    s = sentences[0]
    start = max(0, len(s) // 2 - 10)
    return s[start:start + 20]


def _sample_fragments(n: int) -> list[str]:
    hits = core._es("POST", f"/{core.ALIAS}/_search", {
        "size": n * 2, "_source": ["content"],
        "query": {"function_score": {"query": {"match_all": {}}, "random_score": {"seed": int(time.time()), "field": "_seq_no"}}},
    }).get("hits", {}).get("hits", [])
    out = [f for f in (_fragment(h["_source"].get("content", "")) for h in hits) if f]
    return out[:n]


def _quantile(values: list[float], q: float) -> float:
    s = sorted(values)
    return s[min(len(s) - 1, max(0, int(round(q * (len(s) - 1)))))]


def measure() -> dict:
    """只计算，不保存。"""
    chunks = core._es("GET", f"/{core.ALIAS}/_count", ok=(200, 404)).get("count", 0)
    if chunks < MIN_CHUNKS:
        return {"ok": False, "reason": f"知识库只有 {chunks} 个片段，少于 {MIN_CHUNKS} 个，暂不校准", "chunks": chunks}
    probes = _probes()
    fragments = _sample_fragments(RELEVANT_SAMPLES)
    vectors = core.embed(probes + fragments)
    noise = [_best_score(v) for v in vectors[:len(probes)]]
    rel = [_best_score(v) for v in vectors[len(probes):]]
    low, high = _quantile(noise, 0.9), _quantile(rel, 0.1) if rel else 1.0
    separated = high > low
    minimum = low + (high - low) * TOWARD_NOISE if separated else (low + high) / 2
    minimum = round(min(CEILING, max(FLOOR, minimum)), 3)
    return {
        "ok": True, "min": minimum, "strong": round(minimum + STRONG_GAP, 3), "separated": separated,
        "noise_p90": round(low, 4), "noise_max": round(max(noise), 4),
        "relevant_p10": round(high, 4), "relevant_median": round(_quantile(rel, 0.5), 4) if rel else None,
        "recall": round(sum(1 for r in rel if r >= minimum) / len(rel), 3) if rel else None,
        "probes": len(probes), "samples": len(rel), "chunks": chunks, "at": time.time(),
    }


def calibrate() -> dict:
    result = measure()
    if result["ok"]:
        core._meta("calibration", json.dumps(result))
    return result


def saved() -> dict | None:
    try:
        return json.loads(core._meta("calibration") or "null")
    except ValueError:
        return None
