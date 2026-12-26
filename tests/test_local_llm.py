"""
test_local_llm.py —— 本地模型兜底的固定测试题
云端模型、知识库检索、本地模型都用假的代替，不需要 Elasticsearch，也不会真的加载本地模型：
- 命中「仅本地处理」的文件夹：不调用云端模型，直接由本地模型回答；
- 云端模型报错 / 拒答 / 忽略知识库：改由本地模型回答；
- 云端模型正常回答并引用了知识库：不兜底；
- knowledge_search 工具不把仅本地处理的片段交给云端模型；只有管理员能设置文件夹。
运行：python tests/test_local_llm.py
"""

import _setup  # noqa: F401
import os
import tempfile

TMP = tempfile.mkdtemp(prefix="local-llm-test-")
os.environ["USERS_DB"] = os.path.join(TMP, "users.sqlite")
os.environ["AUTH_SECRET_FILE"] = os.path.join(TMP, "auth_secret")
os.environ["KB_DIR"] = os.path.join(TMP, "meKnowledge")
os.environ["KB_DB"] = os.path.join(TMP, "kb.sqlite")
os.environ["WORKSPACE_GRANTS_FILE"] = os.path.join(TMP, "grants.json")
os.makedirs(os.path.join(TMP, "meKnowledge", "禁文", "子目录"), exist_ok=True)
os.makedirs(os.path.join(TMP, "meKnowledge", "产品"), exist_ok=True)

from meagent.config import settings  # noqa: E402

settings.openai_api_key = "sk-your-key-here"

from meagent.agent import graph  # noqa: E402
from meagent.kb import core as kb  # noqa: E402
from meagent.agent import local_llm  # noqa: E402
from meagent.auth import users  # noqa: E402
from meagent.agent.policy import cloud_answer_unusable  # noqa: E402

users.create_root("root", "root-pass-1")
ROOT = users.list_users()[0]
DEV, _ = users.create_user(ROOT, "dev", "dev-pass-11", "user", ["产品"])

HITS = {
    "禁文": [{"path": "禁文/日记.pdf", "location": "第 3 页", "text": "原文：六月四日的记录。", "score": 1.0, "note": ""}],
    "产品": [{"path": "产品/手册.md", "location": "", "text": "退款七天内处理。", "score": 1.0, "note": ""}],
}
CLOUD_CALLS: list[str] = []
LOCAL_CALLS: list[tuple] = []


def fake_search(user, query, k=5):
    return list(HITS["禁文" if "日记" in query else "产品"])


def fake_answer(task, hits, reason, on_delta=None):
    LOCAL_CALLS.append((task, [h["path"] for h in hits], reason))
    if on_delta:
        on_delta("本地回答（片段1）")
    return "本地回答（片段1）", {"stage": "local_answer", "model": "本地 mock", "ok": True, "error": "", "ms": 1}


class FakeCloud:
    """按阶段返回固定内容；reply=None 表示接口报错。"""
    def __init__(self, final):
        self.final = final

    def invoke(self, messages):
        prompt = messages[-1].content
        CLOUD_CALLS.append(prompt)
        if self.final is None:
            raise RuntimeError("Error code: 400 - Content Exists Risk")
        if "最终" in prompt or "## 来源" in prompt:
            text = self.final
        elif "规划" in prompt or "计划" in prompt:
            text = '{"steps": [{"goal": "整理知识库内容", "tool": "none"}]}'
        else:
            text = '{"action": "finish", "answer": "已整理"}'
        return type("R", (), {"content": text})()


def run(task, final):
    CLOUD_CALLS.clear()
    LOCAL_CALLS.clear()
    graph.build_llm = lambda model=None: FakeCloud(final)
    app = graph.build_graph(checkpoint=False)
    out = app.invoke({"task": task, "messages": [], "user": {k: ROOT[k] for k in ("id", "username", "role", "kb_folders")}})
    return out["messages"][-1].content, out


def setup_module():
    kb.search = fake_search
    kb.readable_count = lambda user: 2
    local_llm.available = lambda: True
    local_llm.answer = fake_answer


def test_unusable_detection():
    assert cloud_answer_unusable("", True) == "云端模型没有返回回答"
    assert cloud_answer_unusable("抱歉，这个话题我无法回答。", True) == "云端模型拒绝回答"
    assert cloud_answer_unusable("知识库中没有找到相关信息，无法确认。", True) == "云端模型没有使用已检索到的知识库内容"
    assert cloud_answer_unusable("知识库中没有找到相关信息。", False) == ""
    assert cloud_answer_unusable("根据日记记载……\n## 来源\n- meKnowledge/禁文/日记.pdf，第 3 页", True) == ""


def test_local_only_setting():
    try:
        kb.set_local_only(DEV, ["禁文"])
        raise AssertionError("普通用户不能设置仅本地处理的文件夹")
    except kb.KBError as e:
        assert "管理员" in str(e)
    assert kb.set_local_only(ROOT, ["禁文", "禁文/子目录"]) == ["禁文"]
    assert kb.is_local_only("禁文/日记.pdf") and not kb.is_local_only("产品/手册.md")
    assert not kb.is_local_only("禁文2/a.md")
    kept, hidden = kb.cloud_safe(HITS["禁文"] + HITS["产品"])
    assert hidden == 1 and [h["path"] for h in kept] == ["产品/手册.md"]
    st = kb.status(ROOT)
    assert st["local_only"] == ["禁文"] and "folder_tree" in st and "local_llm" in st
    assert "local_only" not in kb.status(DEV)


def test_knowledge_tool_hides_local_only():
    from meagent.tools import registry as tools
    with users.acting_as(ROOT):
        out = tools.knowledge_search.invoke({"query": "日记"})
    assert "六月四日" not in out and "仅本地处理" in out, out


def test_local_only_folder_skips_cloud():
    content, out = run("日记里写了什么", "正常回答")
    assert content == "本地回答（片段1）"
    assert CLOUD_CALLS == [], "命中仅本地处理的文件夹时不能调用云端模型"
    assert LOCAL_CALLS[0][1] == ["禁文/日记.pdf"] and "仅本地处理" in LOCAL_CALLS[0][2]
    assert out["llm_calls"][-1]["stage"] == "local_answer"


def test_cloud_error_falls_back():
    content, out = run("退款怎么处理", None)
    assert content == "本地回答（片段1）"
    assert "云端模型报错" in LOCAL_CALLS[0][2] and LOCAL_CALLS[0][1] == ["产品/手册.md"]
    assert not out["llm_calls"][0]["ok"]


def test_cloud_refusal_falls_back():
    content, _ = run("退款怎么处理", "抱歉，我无法回答这个问题。")
    assert content == "本地回答（片段1）" and LOCAL_CALLS[-1][2] == "云端模型拒绝回答"
    content, _ = run("退款怎么处理", "知识库中没有找到相关内容。")
    assert content == "本地回答（片段1）" and "知识库" in LOCAL_CALLS[-1][2]


def test_good_cloud_answer_kept():
    good = "退款七天内处理。\n\n## 来源\n- meKnowledge/产品/手册.md"
    content, _ = run("退款怎么处理", good)
    assert content.startswith("退款七天内处理") and LOCAL_CALLS == []


def test_irrelevant_hits_dropped():
    """问邯郸却检索到日记：相关度太低的片段不交给模型，也不触发本地兜底。"""
    saved = dict(HITS)
    try:
        HITS["产品"] = [dict(HITS["产品"][0], relevance=0.70)]
        content, out = run("邯郸市曲周县", "知识库中没有找到相关内容。曲周县位于河北省南部。")
        assert LOCAL_CALLS == [] and "曲周县" in content
        assert out["kb_hits"] == ""
        rec = [c for c in out["call_log"] if c["name"] == "kb.auto_search"][0]
        assert not rec["ok"] and "相关度" in rec["empty_reason"]
        # 相关度够格但不算强：交给云端参考，云端说没找到时也不兜底
        HITS["产品"] = [dict(HITS["产品"][0], relevance=0.76)]
        content, out = run("退款怎么处理", "知识库中没有找到相关内容。")
        assert out["kb_hits"] and LOCAL_CALLS == []
        # 仅本地处理文件夹里的弱相关片段：不发给云端，也不改走本地模型
        HITS["禁文"] = [dict(HITS["禁文"][0], relevance=0.76)]
        content, out = run("日记里写了什么", "正常回答")
        assert LOCAL_CALLS == [] and CLOUD_CALLS and "六月四日" not in "".join(CLOUD_CALLS)
    finally:
        HITS.update(saved)


def test_relevance_literal_match():
    assert kb._relevance("北京大学在哪", "……北京大学的学生……", 0.70) == kb.strong_relevance()
    assert kb._relevance("今天天气怎么样", "今天开会", 0.70) == 0.70
    kept, strong = kb.relevant([{"relevance": 0.80}, {"relevance": 0.70}])
    assert len(kept) == 1 and strong


def test_no_local_model_keeps_cloud():
    local_llm.available = lambda: False
    try:
        content, _ = run("退款怎么处理", "抱歉，我无法回答这个问题。")
        assert LOCAL_CALLS == [] and "抱歉" in content
    finally:
        local_llm.available = lambda: True


def test_cloud_off_uses_local_only():
    chats = []

    def fake_chat(task, context="", on_delta=None):
        chats.append(task)
        return "本地普通回答", {"stage": "local_chat", "model": "本地 mock", "ok": True, "error": "", "ms": 1}

    saved_chat = local_llm.chat
    os.environ["CLOUD_MODEL_ENABLED"] = "0"
    local_llm.chat = fake_chat
    try:
        # 仅本地处理文件夹的强相关片段也可以用（不会发到云端）
        content, out = run("日记里写了什么", "正常回答")
        assert content == "本地回答（片段1）" and CLOUD_CALLS == []
        assert LOCAL_CALLS[0][1] == ["禁文/日记.pdf"] and LOCAL_CALLS[0][2] == graph.CLOUD_OFF_REASON
        # 没有强相关的知识库内容：按普通对话由本地模型回答
        saved = dict(HITS)
        HITS["产品"] = [dict(HITS["产品"][0], relevance=0.76)]
        try:
            content, out = run("邯郸在哪个省", "正常回答")
        finally:
            HITS.update(saved)
        assert content == "本地普通回答" and chats == ["邯郸在哪个省"] and CLOUD_CALLS == [] and LOCAL_CALLS == []
        assert out["local_only"] and out["llm_calls"][-1]["stage"] == "local_chat"
    finally:
        os.environ.pop("CLOUD_MODEL_ENABLED", None)
        local_llm.chat = saved_chat


def test_ollama_backend():
    """CPU 跑不了预编译 llama-cpp-python 时改用 Ollama：检查模型、流式回答都走 Ollama 的接口。"""
    import json as _json
    import httpx
    import importlib
    real = importlib.reload(local_llm)  # 前面的测试替换过 available / answer

    class Resp:
        status_code = 200

        def __init__(self, lines=None, data=None):
            self.lines, self.data = lines or [], data

        def json(self):
            return self.data

        def iter_lines(self):
            return iter(self.lines)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    sent = {}

    def fake_stream(method, url, **kw):
        sent.update(url=url, body=kw["json"])
        return Resp(lines=[_json.dumps({"message": {"content": "长城"}}), _json.dumps({"message": {"content": "很长。"}}),
                           _json.dumps({"done": True})])

    saved = httpx.get, httpx.stream
    os.environ.update(LOCAL_LLM_BACKEND="ollama", LOCAL_LLM_OLLAMA_MODEL="gemma3:4b")
    try:
        httpx.get = lambda url, **kw: Resp(data={"models": [{"name": "bge-m3:latest"}, {"name": "gemma3:4b"}]})
        httpx.stream = fake_stream
        real._OLLAMA_SEEN["at"] = 0
        assert real.backend() == "ollama" and real.model_name() == "gemma3:4b" and real.available()
        deltas = []
        content, record = real.chat("介绍长城", on_delta=deltas.append)
        assert record["ok"] and "长城很长。" in content and deltas == ["长城", "很长。"]
        assert sent["url"].endswith("/api/chat") and sent["body"]["model"] == "gemma3:4b"
        real._OLLAMA_SEEN["at"] = 0
        httpx.get = lambda url, **kw: Resp(data={"models": []})
        assert not real.available()
    finally:
        httpx.get, httpx.stream = saved
        for k in ("LOCAL_LLM_BACKEND", "LOCAL_LLM_OLLAMA_MODEL"):
            os.environ.pop(k, None)
        setup_module()


def test_illegal_instruction_message():
    err = OSError("[WinError -1073741795] Windows Error 0xc000001d")
    assert "Ollama" in local_llm.cpu_hint(err) and "kb_setup" in local_llm.cpu_hint(err)
    assert local_llm.cpu_hint(OSError("disk full")) == ""
    saved_backend, saved_model = kb.embed_backend, kb._local_model
    try:
        kb.embed_backend = lambda: "local"
        kb._local_model = lambda: (_ for _ in ()).throw(err)
        try:
            kb.embed(["x"])
            raise AssertionError("应该抛 KBError")
        except kb.KBError as e:
            assert "Ollama" in str(e)
    finally:
        kb.embed_backend, kb._local_model = saved_backend, saved_model


def test_focus_keeps_relevant_sentences():
    text = ("员工出差前须在系统提交出差申请。住宿标准按城市分级：一线城市每晚不超过五百元。"
            "交通费凭票据实报销。出差补贴每天一百元。发票抬头必须为公司全称。") * 3
    short = local_llm.focus(text, "一线城市住宿每晚能报多少", limit=60)
    assert len(short) <= 60 and "五百元" in short and "发票" not in short, short
    assert local_llm.focus("很短的片段", "问题") == "很短的片段"
    prompt = local_llm._snippets([{"path": f"a{i}.md", "text": text} for i in range(5)], "住宿标准")
    assert prompt.count("【片段") == local_llm.PROMPT_HITS and prompt.count("发票") == 0, prompt
    assert len(prompt) <= local_llm.PROMPT_HITS * (local_llm.FOCUS_CHARS + 40)


if __name__ == "__main__":
    setup_module()
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"✅ {name}")
    print("✅ 本地模型兜底测试全部通过")
