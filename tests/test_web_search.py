"""
test_web_search.py —— 联网搜索：正式搜索接口 + 必应网页兜底
不联网：httpx 请求用假响应代替。
运行：python -m pytest tests/test_web_search.py
"""
import _setup  # noqa: F401
import httpx

from meagent.agent import policy
from meagent.tools import web

BING_HTML = ('<li class="b_algo"><h2><a href="https://bing.example/1">必应标题</a></h2>'
             '<p>必应摘要</p></li>')


class Resp:
    def __init__(self, data=None, text="", status=200):
        self._data, self.text, self.status_code = data, text, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("bad", request=httpx.Request("GET", "https://x"), response=None)

    def json(self):
        return self._data


def _setup_http(monkeypatch, api_resp):
    calls = []

    def fake_post(url, **kw):
        calls.append(("post", url, kw))
        return api_resp

    def fake_get(url, **kw):
        calls.append(("get", url, kw))
        return Resp(text=BING_HTML) if "bing.com" in url else api_resp

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(httpx, "get", fake_get)
    return calls


def test_default_is_bing(monkeypatch):
    monkeypatch.delenv("SEARCH_PROVIDER", raising=False)
    monkeypatch.delenv("SEARCH_API_KEY", raising=False)
    calls = _setup_http(monkeypatch, None)
    assert web.search_provider() == "bing"
    out = web.web_search("测试")
    assert out.startswith("1. 必应标题：必应摘要") and len(calls) == 1


def test_provider_without_key_uses_bing(monkeypatch):
    monkeypatch.setenv("SEARCH_PROVIDER", "bocha")
    monkeypatch.setenv("SEARCH_API_KEY", " ")
    assert web.search_provider() == "bing"


def test_bocha(monkeypatch):
    monkeypatch.setenv("SEARCH_PROVIDER", "bocha")
    monkeypatch.setenv("SEARCH_API_KEY", "k-123")
    data = {"data": {"webPages": {"value": [{"name": "博查标题", "url": "https://a", "summary": "博查摘要"}]}}}
    calls = _setup_http(monkeypatch, Resp(data))
    out = web.web_search("测试")
    assert out == "1. 博查标题：博查摘要（https://a）"
    assert calls[0][2]["headers"]["Authorization"] == "Bearer k-123"


def test_tavily_and_brave(monkeypatch):
    monkeypatch.setenv("SEARCH_API_KEY", "k")
    monkeypatch.setenv("SEARCH_PROVIDER", "tavily")
    _setup_http(monkeypatch, Resp({"results": [{"title": "T", "url": "https://t", "content": "内容"}]}))
    assert web.web_search("q") == "1. T：内容（https://t）"
    monkeypatch.setenv("SEARCH_PROVIDER", "brave")
    _setup_http(monkeypatch, Resp({"web": {"results": [{"title": "B", "url": "https://b", "description": "<b>描述</b>"}]}}))
    assert web.web_search("q") == "1. B：描述（https://b）"


def test_api_failure_falls_back_to_bing(monkeypatch):
    monkeypatch.setenv("SEARCH_PROVIDER", "bocha")
    monkeypatch.setenv("SEARCH_API_KEY", "secret-key")
    _setup_http(monkeypatch, Resp(status=401))
    out = web.web_search("测试")
    assert out.startswith("1. 必应标题") and "改用必应网页" in out and "secret-key" not in out
    assert policy.classify_output("web_search_tool", out) == "ok"


class FakeClient:
    def __init__(self, geo, forecast=None, fail=False):
        self.geo, self.forecast, self.fail, self.calls = geo, forecast, fail, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url, params=None):
        self.calls.append((url, params))
        if self.fail:
            raise httpx.ConnectError("offline")
        return Resp({"results": self.geo} if "geocoding" in url else self.forecast)


FORECAST = {
    "current": {"time": "2026-12-23T15:45", "temperature_2m": 5.5, "apparent_temperature": 2.1,
                "relative_humidity_2m": 55, "weather_code": 0, "wind_speed_10m": 5.7},
    "daily": {"time": ["2026-12-23", "2026-12-24"], "weather_code": [3, 61],
              "temperature_2m_max": [5.9, 5.2], "temperature_2m_min": [-1.7, -1.7],
              "precipitation_probability_max": [0, 80]},
}


def test_weather_picks_most_populous_place(monkeypatch):
    geo = [{"name": "上海市", "country": "美国", "admin1": "伊利诺伊州", "latitude": 1, "longitude": 2, "population": 100},
           {"name": "上海", "country": "中国", "admin1": "上海市", "latitude": 31.2, "longitude": 121.5, "population": 24000000}]
    fake = FakeClient(geo, FORECAST)
    monkeypatch.setattr(httpx, "Client", lambda **kw: fake)
    out = web.weather("上海市的天气")
    assert out.startswith("中国上海市上海"), out
    assert "现在：晴，5.5°C（体感 2.1°C）" in out and "2026-12-24：小雨，-1.7～5.2°C，降水概率 80%" in out
    assert fake.calls[0][1]["name"] == "上海市" and fake.calls[1][1]["name"] == "上海"
    assert fake.calls[-1][1]["latitude"] == 31.2
    assert policy.classify_output("weather_tool", out) == "ok"


def test_weather_not_found_and_offline(monkeypatch):
    monkeypatch.setattr(httpx, "Client", lambda **kw: FakeClient([]))
    out = web.weather("不存在的地方")
    assert out.startswith("没有找到地点") and policy.classify_output("weather_tool", out) == "empty"
    monkeypatch.setattr(httpx, "Client", lambda **kw: FakeClient([], fail=True))
    out = web.weather("邯郸")
    assert out.startswith("天气不可用") and policy.classify_output("weather_tool", out) == "error"
    assert policy.unavailable_reason("weather_tool", "error", out)


def test_weather_tool_only_for_weather_tasks():
    from meagent.tools.registry import TOOLS
    names = [t.name for t in TOOLS]
    assert "weather_tool" in names
    available, _ = policy.tool_availability("邯郸明天天气怎么样，要带伞吗", 0, 0, names)
    assert "weather_tool" in available
    available, unavailable = policy.tool_availability("介绍一下邯郸的历史", 0, 0, names)
    assert "weather_tool" not in available and "天气" in unavailable["weather_tool"]


def test_api_empty_and_bing_empty_is_empty(monkeypatch):
    monkeypatch.setenv("SEARCH_PROVIDER", "tavily")
    monkeypatch.setenv("SEARCH_API_KEY", "k")
    monkeypatch.setattr(httpx, "post", lambda url, **kw: Resp({"results": []}))
    monkeypatch.setattr(httpx, "get", lambda url, **kw: Resp(text="<html></html>"))
    out = web.web_search("测试")
    assert out.startswith("无搜索结果") and policy.classify_output("web_search_tool", out) == "empty"
