"""
test_stream.py —— 回答边生成边显示的固定测试题
- 缓冲区：追加、重置（本地模型重答）、结束、等待超时；
- finalize 节点把云端模型的流式输出逐段推进缓冲区，并记下 token 用量；
- /answer_stream 只给本人看，推完整段回答后发 done。
云端模型用假的代替，不需要网络。
运行：python tests/test_stream.py
"""
import _setup  # noqa: F401

import json
import os
import tempfile
import threading
import time

TMP = tempfile.mkdtemp(prefix="stream-test-")
os.environ["USERS_DB"] = os.path.join(TMP, "users.sqlite")
os.environ["AUTH_SECRET_FILE"] = os.path.join(TMP, "auth_secret")
os.environ["KB_DIR"] = os.path.join(TMP, "meKnowledge")
os.environ["WORKSPACE_GRANTS_FILE"] = os.path.join(TMP, "grants.json")

from meagent.config import settings  # noqa: E402

settings.openai_api_key = "sk-your-key-here"
settings.checkpoint_db = os.path.join(TMP, "checkpoints.sqlite")

from fastapi.testclient import TestClient  # noqa: E402
from meagent import api  # noqa: E402
from meagent.agent import graph, streams  # noqa: E402

BASE = "http://127.0.0.1:8000"
CHUNKS = ["## 结论\n\n", "邯郸市", "位于河北省南部。"]


class Chunk:
    def __init__(self, content, usage=None):
        self.content = content
        self.usage_metadata = usage


class StreamingLLM:
    model_name = "fake-stream"

    def stream(self, messages):
        for c in CHUNKS:
            time.sleep(0.05)
            yield Chunk(c)
        yield Chunk("", {"input_tokens": 1200, "output_tokens": 30, "total_tokens": 1230})

    def invoke(self, messages):
        raise AssertionError("finalize 有 stream_id 时应走流式")


def test_buffer_lifecycle():
    streams.open("b1")
    streams.push("b1", "你好")
    snap = streams.wait("b1", 0, 0, timeout=1)
    assert snap["text"] == "你好" and not snap["done"]
    t0 = time.monotonic()
    assert streams.wait("b1", 0, 2, timeout=0.3)["text"] == "你好" and time.monotonic() - t0 >= 0.25
    threading.Timer(0.1, lambda: streams.reset("b1", "改由本地模型")).start()
    snap = streams.wait("b1", 0, 2, timeout=2)
    assert snap["gen"] == 1 and snap["text"] == "改由本地模型"
    streams.close("b1")
    streams.push("b1", "结束后不再追加")
    assert streams.wait("b1", 1, 99, timeout=1)["done"] and streams.wait("b1", 1, 0, 0)["text"] == "改由本地模型"
    assert streams.wait("nope", 0, 0, timeout=0.1) is None


def test_finalize_streams_and_counts_tokens():
    streams.open("f1")
    original = graph.build_llm
    graph.build_llm = lambda model=None, temperature=None: StreamingLLM()
    seen = []
    reader = threading.Thread(target=lambda: seen.extend(_drain("f1")))
    reader.start()
    try:
        out = graph.finalize({"task": "邯郸在哪", "plan": [], "stream_id": "f1", "llm_calls": []})
    finally:
        graph.build_llm = original
        streams.close("f1")
    reader.join(3)
    assert out["messages"][0].content == "".join(CHUNKS).strip()
    assert len(seen) >= 2 and "".join(seen) == "".join(CHUNKS), seen  # 分多段到达，而不是最后一次性
    record = out["llm_calls"][-1]
    assert record["tokens_in"] == 1200 and record["tokens_out"] == 30 and record["cost"] > 0


def _drain(sid):
    got, sent = [], 0
    while True:
        snap = streams.wait(sid, 0, sent, timeout=2)
        if snap is None:
            return got
        if len(snap["text"]) > sent:
            got.append(snap["text"][sent:])
            sent = len(snap["text"])
        if snap["done"]:
            return got


def test_sse_endpoint_owner_only():
    root = TestClient(api.app, base_url=BASE)
    assert root.post("/auth/setup", json={"username": "root", "password": "root-pass-1"}).status_code == 200
    r = root.post("/run", json={"task": "计算 (17+25)*3", "folder": ""})
    assert r.status_code == 200, r.text
    tid = r.json()["thread_id"]
    with root.stream("GET", f"/answer_stream?thread_id={tid}") as resp:
        assert resp.headers["content-type"].startswith("text/event-stream")
        body = "".join(resp.iter_text())
    data = [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: {\"")]
    assert "".join(d["text"] for d in data).strip() and "event: done" in body, body
    other = TestClient(api.app, base_url=BASE)
    assert other.get(f"/answer_stream?thread_id={tid}").status_code == 401


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"✅ {name}")
    print("✅ 流式回答测试全部通过")
