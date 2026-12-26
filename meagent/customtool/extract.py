"""
extract.py —— 从文档文字里提取字段（发票、合同等）
  1. docs.document_text 读出文字（图片和扫描件走文字识别）；
  2. 大模型按字段说明输出 JSON；同时用规则（「字段名：值」和发票、合同的常见写法）提取一遍，
     大模型没给出的字段用规则的结果补上，大模型不可用时也能得到大部分字段；
  3. 大模型成功提取的结果按「文件内容 + 字段」缓存，同一份文件不重复花钱，暂停询问后恢复时也不会重新调用。
"""
from __future__ import annotations

import hashlib
import json
import os
import re

from meagent import paths
from meagent.customtool.docs import document_text
from meagent.customtool.readers import to_date, to_number

PRESETS = {
    "invoice": ({"发票代码": "10 或 12 位数字，全电发票没有", "发票号码": "8 位或 20 位数字", "开票日期": "",
                 "购买方名称": "", "销售方名称": "", "金额": "不含税金额合计", "税额": "税额合计", "价税合计": "小写金额"},
                {"开票日期": "date", "金额": "number", "税额": "number", "价税合计": "number"}),
    "contract": ({"合同编号": "", "合同名称": "", "甲方": "", "乙方": "", "合同金额": "合同总金额（元）",
                  "签订日期": "", "生效日期": "", "到期日期": "合同终止或到期的日期", "付款方式": ""},
                 {"合同金额": "number", "签订日期": "date", "生效日期": "date", "到期日期": "date"}),
}
_DATE = r"(\d{4}\s*[年\-/.]\s*\d{1,2}\s*[月\-/.]\s*\d{1,2}\s*日?)"
_MONEY = r"[¥￥]?\s*(-?[\d,]+(?:\.\d{1,2})?)"
_PRESET_RULES = {
    "invoice": {
        "发票代码": [r"发票代码[:：]?\s*(\d{10,12})"],
        "发票号码": [r"发票号码[:：]?\s*(\d{8,20})"],
        "开票日期": [r"开票日期[:：]?\s*" + _DATE],
        "价税合计": [r"[(（]\s*小写\s*[)）]\s*" + _MONEY, r"价税合计[^\d¥￥\n]*" + _MONEY],
        "金额": [r"合\s*计\s*[¥￥]\s*([\d,]+\.\d{2})"],
        "税额": [r"合\s*计\s*[¥￥]\s*[\d,]+\.\d{2}\s+[¥￥]\s*([\d,]+\.\d{2})"],
        "购买方名称": [r"购买方[\s\S]{0,20}?名\s*称[:：]\s*([^\s:：]+)", r"购\s*名\s*称[:：]\s*([^\s:：]+)"],
        "销售方名称": [r"销售方[\s\S]{0,20}?名\s*称[:：]\s*([^\s:：]+)", r"销\s*名\s*称[:：]\s*([^\s:：]+)"],
    },
    "contract": {
        "合同编号": [r"合同编号[:：]\s*([A-Za-z0-9\-_/]+)"],
        "合同名称": [r"^\s*([^\n:：]{2,30}合同)\s*$"],
        "甲方": [r"甲\s*方[^:：\n]{0,10}[:：]\s*([^\s，,。]+)"],
        "乙方": [r"乙\s*方[^:：\n]{0,10}[:：]\s*([^\s，,。]+)"],
        "合同金额": [r"合同(?:总)?(?:金额|价款)[^\d¥￥\n]{0,12}" + _MONEY],
        "签订日期": [r"签订日期[:：]?\s*" + _DATE],
        "生效日期": [r"生效日期[:：]?\s*" + _DATE],
        "到期日期": [r"(?:到期|终止|截止)日期[:：]?\s*" + _DATE, r"至\s*" + _DATE + r"\s*止"],
    },
}


def fields_for(step: dict) -> tuple[dict, dict]:
    """（字段说明，字段类型）：preset 的字段加上自定义字段，自定义的优先。"""
    fields, types = dict(PRESETS.get(step.get("preset") or "", ({}, {}))[0]), {}
    types.update(PRESETS.get(step.get("preset") or "", ({}, {}))[1])
    fields.update(step.get("fields") or {})
    types.update(step.get("types") or {})
    return fields, types


def _by_rules(text: str, fields: dict, preset: str) -> dict:
    rules = _PRESET_RULES.get(preset, {})
    out = {}
    for name in fields:
        patterns = rules.get(name, []) + [re.escape(name) + r"\s*[:：]\s*([^\n]+?)(?:\s{2,}|$)"]
        for pattern in patterns:
            m = re.search(pattern, text, re.M)
            if m and m.group(1).strip():
                out[name] = m.group(1).strip()
                break
    return out


def _parse_json(text: str):
    text = (text or "").strip()
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if m:
        text = m.group(1)
    start = min([i for i in (text.find("{"), text.find("[")) if i >= 0], default=-1)
    if start < 0:
        return None
    try:
        return json.loads(text[start:])
    except ValueError:
        end = max(text.rfind("}"), text.rfind("]"))
        try:
            return json.loads(text[start:end + 1])
        except ValueError:
            return None


def _prompt(text: str, fields: dict, multi: bool) -> str:
    lines = "\n".join(f"- {k}" + (f"：{v}" if v else "") for k, v in fields.items())
    shape = ('{"items": [{字段: 值, ...}, ...]}（文档里每一条记录一项）' if multi else "{字段: 值, ...}")
    return ("从下面的文档文字里提取字段，只输出 JSON，格式：" + shape + "。\n"
            "要求：字段名用下面给的名字；文档里找不到的填 null，不要猜；金额只写数字（不带货币符号和千分位）；"
            "日期写成 YYYY-MM-DD。\n字段：\n" + lines + "\n\n文档文字：\n" + text)


def _cache_path(key: str) -> str:
    folder = os.getenv("CUSTOMTOOL_CACHE_DIR") or paths.data("customtool_cache")
    os.makedirs(folder, mode=0o700, exist_ok=True)
    return os.path.join(folder, key + ".json")


def _cache_key(path: str, fields: dict, multi: bool) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    h.update(json.dumps([fields, multi], ensure_ascii=False, sort_keys=True).encode())
    return h.hexdigest()[:40]


def _typed(item: dict, fields: dict, types: dict, label: str, how: str) -> dict:
    row, bad = {"_src": label, "_how": how}, []
    for name in fields:
        raw = item.get(name)
        raw = None if raw in ("", "null", "无", "-") else raw
        kind = types.get(name, "text")
        if raw is None:
            row[name] = None
        elif kind == "number":
            row[name] = to_number(raw)
            if row[name] is None:
                row[name] = raw
                bad.append(name)
        elif kind == "date":
            row[name] = to_date(re.sub(r"\s", "", str(raw)))
            if row[name] is None:
                row[name] = raw
                bad.append(name)
        else:
            row[name] = str(raw).strip()
    row["_bad"] = bad
    return row


def extract_rows(path: str, label: str, step: dict, llm=None, *, local_only: bool = False) -> tuple[list[dict], dict]:
    """返回（行，说明 {how: 文字/文字识别, by: 大模型/规则/缓存}）。llm(prompt) -> 回复文字，不可用时返回空字符串。"""
    fields, types = fields_for(step)
    multi = bool(step.get("multi"))
    cache = "" if local_only else _cache_path(_cache_key(path, fields, multi))
    if cache and os.path.exists(cache):
        with open(cache, encoding="utf-8") as f:
            saved = json.load(f)
        return [_typed(it, fields, types, label, saved["how"]) for it in saved["items"]], {"how": saved["how"], "by": "缓存"}
    text, how = document_text(path, local_only=local_only)
    if not text.strip():
        return [_typed({}, fields, types, label, how)], {"how": how, "by": "没有读到文字"}
    ruled = _by_rules(text, fields, step.get("preset") or "")
    parsed = _parse_json(llm(_prompt(text, fields, multi))) if llm and not local_only else None
    if multi:
        items = parsed.get("items") if isinstance(parsed, dict) else parsed if isinstance(parsed, list) else None
        items = [it for it in items or [] if isinstance(it, dict) and any(it.get(k) not in (None, "") for k in fields)]
    else:
        items = [parsed] if isinstance(parsed, dict) and any(parsed.get(k) not in (None, "") for k in fields) else []
    by = "大模型" if items else "规则"
    if not items:
        items = [ruled]
    elif not multi:
        items = [{**ruled, **{k: v for k, v in items[0].items() if v not in (None, "")}}]
    if by == "大模型":
        fd = os.open(cache, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"how": how, "items": items}, f, ensure_ascii=False, default=str)
    return [_typed(it, fields, types, label if len(items) == 1 else f"{label} 第 {i} 条", how)
            for i, it in enumerate(items, 1)], {"how": how, "by": by}
