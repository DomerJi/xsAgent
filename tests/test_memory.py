"""
test_memory.py —— 长期记忆检索的固定测试题
- 条数少时全部返回；风格类偏好总是带上；其余按语义只取相关的；
- 向量只算一次并存进用户库；向量模型不可用时改按字词重合度；
- 真实 BGE-M3：模型文件和 llama-cpp-python 都在时，用真实向量再测一次。
运行：python tests/test_memory.py
"""
import _setup  # noqa: F401

import os
import tempfile

TMP = tempfile.mkdtemp(prefix="memory-test-")
os.environ["USERS_DB"] = os.path.join(TMP, "users.sqlite")
os.environ["AUTH_SECRET_FILE"] = os.path.join(TMP, "auth_secret")

from meagent.agent import memory as memory_mod  # noqa: E402
from meagent.auth import users  # noqa: E402
from meagent.kb import core as kb  # noqa: E402

MEMS = ["记住：回答尽量用表格", "以后都关注河北邯郸的本地新闻", "记住我写代码用 Python 3.12",
        "以后回答简洁，结论先行", "记住我对猫毛过敏", "以后报销单都按财务部新模板来"]
TOPICS = ["邯郸", "python", "猫", "报销"]


def _fake_embed(texts):
    """按话题关键词给出正交向量：同话题相似度 1，不同话题 0。"""
    calls.append(list(texts))
    alias = {"排序": "python", "宠物": "猫", "差旅": "报销", "人口": "邯郸"}
    out = []
    for t in texts:
        low = t.lower()
        hit = next((TOPICS.index(v) for k, v in alias.items() if k in low), None)
        hit = next((i for i, w in enumerate(TOPICS) if w in low), hit)
        v = [0.0] * (len(TOPICS) + 1)
        v[hit if hit is not None else len(TOPICS)] = 1.0
        out.append(v)
    return out


calls: list = []


UID = users.create_root("root", "root-pass-1")["id"]


def test_few_memories_all_returned():
    store = memory_mod.MemoryStore()
    store.add("few", "记住我喜欢猫")
    assert store.search("few", "完全无关的问题") == ["记住我喜欢猫"]


def test_style_always_topic_by_meaning_and_cached():
    original = kb.embed
    kb.embed = _fake_embed
    try:
        for m in MEMS:
            memory_mod.memory.add(UID, m)
        calls.clear()
        hits = memory_mod.memory.search(UID, "推荐一种适合家里养的宠物")
        assert hits[:2] == ["记住：回答尽量用表格", "以后回答简洁，结论先行"], hits
        assert hits[2:] == ["记住我对猫毛过敏"], hits
        assert len(calls) == 2 and "我对猫毛过敏" in calls[1], calls  # 去掉了“记住”前缀
        assert all(m["vec"] for m in users.list_memories(UID, with_vectors=True) if not memory_mod.STYLE_RE.search(m["text"]))
        calls.clear()
        assert memory_mod.memory.search(UID, "差旅费怎么报销")[2:] == ["以后报销单都按财务部新模板来"]
        assert len(calls) == 1, "向量已缓存，只需要算问题本身"
        assert memory_mod.memory.search(UID, "LangGraph 和 LangChain 的区别")[2:] == []
    finally:
        kb.embed = original


def test_fallback_without_vector_model():
    original = kb.embed

    def broken(texts):
        raise kb.KBError("没有向量模型")
    kb.embed = broken
    try:
        store = memory_mod.MemoryStore()
        for m in MEMS:
            store.add("fb", m)
        hits = store.search("fb", "邯郸的新闻有哪些")
        assert "以后都关注河北邯郸的本地新闻" in hits and "记住我对猫毛过敏" not in hits, hits
    finally:
        kb.embed = original


def test_real_bge_m3():
    if not os.path.exists(kb.EMBED_GGUF):
        print("（没有 BGE-M3 模型文件，跳过真实向量测试）")
        return
    try:
        import llama_cpp  # noqa: F401
    except ImportError:
        print("（没有 llama-cpp-python，跳过真实向量测试）")
        return
    store = memory_mod.MemoryStore()
    for m in MEMS:
        store.add("real", m)
    expect = {"河北省邯郸市有多少人口": "以后都关注河北邯郸的本地新闻", "推荐一种适合家里养的宠物": "记住我对猫毛过敏",
              "差旅费怎么报销": "以后报销单都按财务部新模板来", "帮我写个快速排序函数": "记住我写代码用 Python 3.12"}
    for query, want in expect.items():
        topical = store.search("real", query)[2:]
        assert topical[:1] == [want], (query, topical)
    assert store.search("real", "LangGraph 和 LangChain 的区别")[2:] == []


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"✅ {name}")
    print("✅ 长期记忆测试全部通过")
