"""
local_llm.py —— 本地小模型（Gemma 3 4B，llama.cpp 在 CPU 上运行；CPU 不支持预编译包时改用本机 Ollama）
主要用途是根据知识库检索到的原文片段整理回答。三种情况会用到：
  - 命中的文件夹被管理员标记为「仅本地处理」：片段不发给云端模型，直接由本地模型回答；
  - 云端模型拒答、报错，或没有用上已检索到的知识库内容：改由本地模型兜底；
  - 管理员在页面顶部关闭了云端模型：所有对话都由本地模型回答（没有相关知识库内容时按普通对话回答，见 chat）。
本地模型不联网、知识很少，所以只让它转述原文，并把原文片段附在回答后面方便核对。
在这台 i7-4870HQ 上每次回答约 20～40 秒：读入原文约每秒 27 个 token（最慢的一步，所以片段只读和问题相关的句子，
并在检索到知识库时提前加载模型、读好系统提示词），之后每秒生成 5～7 个字词。
"""
from __future__ import annotations

import os
import re
import threading
import time

from meagent import paths

MODEL_PATH = os.getenv("LOCAL_LLM_GGUF") or os.path.join(paths.MODELS_DIR, "gemma-3-4b-it-Q4_K_M.gguf")
# CPU 不支持预编译 llama-cpp-python 的指令集时（Windows 上报 0xc000001d），kb_setup 会改用 Ollama 并写入这两项
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
OLLAMA_CHECK_SECONDS = 30
MAX_HITS = 4          # 回答末尾附上的原文片段数
HIT_CHARS = 400
PROMPT_HITS = 3       # 交给模型读的片段数
FOCUS_CHARS = 160     # 每个片段只读和问题最相关的这么多字（实测 i7-4870HQ 读入约 27 token/秒）
MAX_TOKENS = 600

SYSTEM = (
    "你是资料整理助手。只根据用户给出的原文片段，用简体中文回答，先给一句结论，再按要点组织。\n"
    "规则：\n"
    "1. 每个要点后面用括号注明出处，如（片段2，第 14 页）；\n"
    "2. 原文里常有多人发言，转述观点时写清楚是谁说的；看不出说话人时写“原文记载”，不要算到别人头上；\n"
    "3. 片段里没有的信息就说明片段中没有，不要编造，也不要补充你自己的看法；\n"
    "4. 如果片段和问题无关，只回答一句“知识库片段里没有与这个问题相关的内容”，不要转述无关片段。"
)
CHAT_SYSTEM = (
    "你是在这台电脑上本地运行的助手，不联网，不能搜索、读写文件或执行命令。用简体中文简洁回答，先给结论。\n"
    "需要最新信息、联网查询或操作文件的问题，直接说明本地模型做不到；不确定的内容要说明不确定，不要编造。"
)
CHAT_CONTEXT_CHARS = 1200   # 普通对话时带上的近期对话
PROMPT_CHARS = 3000         # n_ctx=4096，留出系统提示词和回答的位置

_MODEL = None
_LOCK = threading.Lock()
_OLLAMA_SEEN = {"at": 0.0, "ok": False}


def backend() -> str:
    """llama：本进程用 llama-cpp-python 运行 GGUF；ollama：调用本机 Ollama 服务。"""
    return "ollama" if os.getenv("LOCAL_LLM_BACKEND", "llama").strip().lower() == "ollama" else "llama"


def _ollama_model() -> str:
    return os.getenv("LOCAL_LLM_OLLAMA_MODEL") or "gemma3:4b"


def model_name() -> str:
    if backend() == "ollama":
        return _ollama_model()
    return os.path.basename(MODEL_PATH).replace(".gguf", "")


def _ollama_has_model() -> bool:
    """查一次 Ollama 里有没有模型，结果缓存一会儿（页面和每轮对话都会问）。"""
    if time.time() - _OLLAMA_SEEN["at"] < OLLAMA_CHECK_SECONDS:
        return _OLLAMA_SEEN["ok"]
    import httpx
    want = _ollama_model()
    try:
        r = httpx.get(f"{OLLAMA_URL}/api/tags", timeout=3, trust_env=False)
        names = {m.get("name", "") for m in r.json().get("models", [])}
        ok = want in names or f"{want}:latest" in names
    except Exception:
        ok = False
    _OLLAMA_SEEN.update(at=time.time(), ok=ok)
    return ok


def available() -> bool:
    if backend() == "ollama":
        return _ollama_has_model()
    if not os.path.exists(MODEL_PATH):
        return False
    import importlib.util
    return importlib.util.find_spec("llama_cpp") is not None


def _model():
    global _MODEL
    if _MODEL is None:
        from llama_cpp import Llama
        _MODEL = Llama(model_path=MODEL_PATH, n_ctx=4096, n_batch=512,
                       n_threads=max(1, min(4, (os.cpu_count() or 2) // 2)), verbose=False)
    return _MODEL


def warm_up() -> None:
    """后台加载模型并读入固定的系统提示词。llama.cpp 会复用相同开头的计算结果，之后真正回答时只需读片段和问题。"""
    if os.getenv("LOCAL_LLM_WARMUP", "1") == "0" or not available() or not _LOCK.acquire(blocking=False):
        return
    _LOCK.release()

    def run():
        with _LOCK:
            try:
                if backend() == "ollama":  # 只让 Ollama 把模型载入内存
                    import httpx
                    httpx.post(f"{OLLAMA_URL}/api/generate", json={"model": _ollama_model(), "keep_alive": "30m"},
                               timeout=300, trust_env=False)
                else:
                    _model().create_chat_completion(messages=[{"role": "system", "content": SYSTEM},
                                                              {"role": "user", "content": "原文片段：\n"}], max_tokens=1)
            except Exception:  # 预热失败不影响正常回答
                pass
    threading.Thread(target=run, name="local-llm-warmup", daemon=True).start()


_SENTENCE_END = re.compile(r"(?<=[。！？；!?;])|\n+")


def _bigrams(text: str) -> set:
    t = re.sub(r"\W+", "", text.lower())
    return {t[i:i + 2] for i in range(len(t) - 1)}


def focus(text: str, question: str, limit: int = FOCUS_CHARS) -> str:
    """只留下片段里和问题字词重合最多的几句（保持原顺序）。读入原文是本地模型最慢的一步，耗时和字数成正比。"""
    text = text[:HIT_CHARS]
    if len(text) <= limit:
        return text
    sentences = [s.strip() for s in _SENTENCE_END.split(text) if s and s.strip()]
    want = _bigrams(question)
    score = [len(_bigrams(s) & want) for s in sentences]
    ranked = sorted(range(len(sentences)), key=lambda i: -score[i])
    keep, used = set(), 0
    for i in ranked:
        if keep and score[i] == 0:  # 已有相关的句子，不拿无关的凑字数
            break
        if used and used + len(sentences[i]) > limit:
            continue
        if sentences[i] in {sentences[k] for k in keep}:
            continue
        keep.add(i)
        used += len(sentences[i])
        if used >= limit:
            break
    return "…".join(sentences[i] for i in sorted(keep))[:limit]


def _snippets(hits: list[dict], question: str = "") -> str:
    return "\n\n".join(
        f"【片段{i}：meKnowledge/{h['path']}{' ' + h['location'] if h.get('location') else ''}】\n"
        + (focus(h["text"], question) if question else h["text"][:HIT_CHARS])
        for i, h in enumerate(hits[:PROMPT_HITS], 1)
    )


def cpu_hint(e: Exception) -> str:
    """预编译的 llama-cpp-python 用到了这台 CPU 没有的指令（AVX2 等）时，Windows 抛 OSError 0xc000001d。"""
    text = str(e)
    if isinstance(e, OSError) and ("0xc000001d" in text.lower() or "-1073741795" in text):
        script = "kb_setup.bat" if os.name == "nt" else "kb_setup.command"
        return f"这台电脑的 CPU 不支持预编译的 llama-cpp-python（非法指令 0xc000001d）。请重新运行 {script}，会自动改用 Ollama"
    return ""


def _ollama_chat(messages: list[dict], on_delta=None) -> str:
    import json
    import httpx
    body = {"model": _ollama_model(), "messages": messages, "stream": True, "keep_alive": "30m",
            "options": {"temperature": 0.3, "num_predict": MAX_TOKENS, "num_ctx": 4096}}
    parts = []
    with httpx.stream("POST", f"{OLLAMA_URL}/api/chat", json=body, timeout=600, trust_env=False) as r:
        if r.status_code != 200:
            raise RuntimeError(f"Ollama 返回 {r.status_code}：{r.read().decode('utf-8', 'replace')[:200]}")
        for line in r.iter_lines():
            if not line.strip():
                continue
            data = json.loads(line)
            if data.get("error"):
                raise RuntimeError(f"Ollama 出错：{data['error']}")
            text = (data.get("message") or {}).get("content") or ""
            if text:
                parts.append(text)
                if on_delta:
                    on_delta(text)
    return "".join(parts).strip()


def _generate(system: str, prompt: str, on_delta=None, stage: str = "local_answer") -> tuple[str, dict]:
    """返回（生成的文字，llm_calls 记录）；出错时文字为空，错误写在记录里。"""
    record = {"stage": stage, "model": f"本地 {model_name()}", "step": "", "ok": True, "error": "", "at": time.time()}
    started = time.perf_counter()
    messages = [{"role": "system", "content": system}, {"role": "user", "content": prompt[-PROMPT_CHARS:]}]
    try:
        if not available():
            raise RuntimeError("本地模型没有安装" if backend() == "llama" else
                               f"Ollama 没有运行，或还没有 {_ollama_model()} 模型")
        with _LOCK:
            if backend() == "ollama":
                body = _ollama_chat(messages, on_delta)
            elif on_delta:
                parts = []
                for chunk in _model().create_chat_completion(messages=messages, max_tokens=MAX_TOKENS,
                                                             temperature=0.3, stream=True):
                    text = chunk["choices"][0].get("delta", {}).get("content") or ""
                    if text:
                        parts.append(text)
                        on_delta(text)
                body = "".join(parts).strip()
            else:
                out = _model().create_chat_completion(messages=messages, max_tokens=MAX_TOKENS, temperature=0.3)
                body = (out["choices"][0]["message"]["content"] or "").strip()
    except Exception as e:
        record["ok"], record["error"] = False, (cpu_hint(e) or str(e))[:200]
        body = ""
    record["ms"] = int((time.perf_counter() - started) * 1000)
    return body, record


def complete(prompt: str, on_delta=None) -> str:
    """关闭云端模型后，原本发给云端的调用（工具包分析等）改由这里回答；失败抛 RuntimeError。"""
    body, record = _generate(CHAT_SYSTEM, prompt, on_delta, stage="local")
    if not record["ok"]:
        raise RuntimeError(record["error"])
    return body


def chat(task: str, context: str = "", on_delta=None) -> tuple[str, dict]:
    """关闭云端模型、又没有相关知识库内容时的普通对话。返回（Markdown 回答，llm_calls 记录）。"""
    context = (context or "").strip()
    prompt = (f"近期对话（供参考）：\n{context[-CHAT_CONTEXT_CHARS:]}\n\n" if context else "") + f"问题：{task}"
    body, record = _generate(CHAT_SYSTEM, prompt, on_delta, stage="local_chat")
    if not body:
        body = "本地模型没有生成回答" + (f"：{record['error']}" if record["error"] else "") + "。"
    return f"> 由本地模型 {model_name()} 回答（已关闭云端模型）。本地模型较小、不联网，回答仅供参考。\n\n{body}", record


def answer(task: str, hits: list[dict], reason: str, on_delta=None) -> tuple[str, dict]:
    """返回（Markdown 回答，llm_calls 记录）。reason 说明为什么由本地模型回答，会写在回答开头。
    给了 on_delta 时边生成边交出文字。"""
    snippets = _snippets(hits, task)
    body, record = _generate(SYSTEM, f"原文片段：\n{snippets}\n\n问题：{task}", on_delta)
    if not body:
        body = "本地模型没有生成回答，下面是知识库检索到的原文片段。"
    sources = "\n".join(
        f"- meKnowledge/{h['path']}{'，' + h['location'] if h.get('location') else ''}" for h in hits[:MAX_HITS]
    )
    quoted = "\n\n".join(
        f"**片段{i}**（meKnowledge/{h['path']}{' ' + h['location'] if h.get('location') else ''}）\n\n"
        + "\n".join(f"> {line}" for line in h["text"][:HIT_CHARS].splitlines() if line.strip())
        for i, h in enumerate(hits[:MAX_HITS], 1)
    )
    content = (
        f"> 由本地模型 {model_name()} 根据知识库原文整理（{reason}）。本地模型较小，"
        f"转述可能有误，请以下方原文为准。\n\n{body}\n\n## 来源\n\n{sources}\n\n## 原文片段\n\n{quoted}"
    )
    return content, record
