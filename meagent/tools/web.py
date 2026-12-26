"""
tools_helpers.py —— 工具底层实现
作用：把「安全计算 / 联网搜索 / 百科」的真实逻辑隔离出来，便于替换与单测。
注意：全部带异常兜底，返回可读错误，方便 LLM 决策。
"""
from __future__ import annotations
import ast
import html
import operator
import os
import re

_OPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.Pow: operator.pow, ast.Mod: operator.mod,
    ast.USub: operator.neg, ast.UAdd: operator.pos,
}


def safe_eval(expr: str) -> float:
    """安全表达式求值：只允许数字与四则/幂运算，杜绝 eval 注入风险。"""
    node = ast.parse(expr, mode="eval").body

    def _ev(n):
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            return n.value
        if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](_ev(n.left), _ev(n.right))
        if isinstance(n, ast.UnaryOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](_ev(n.operand))
        raise ValueError("不支持的表达式")

    return _ev(node)


BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
# 维基百科要求请求带上能识别的 User-Agent，否则返回错误页
WIKI_UA = "meAgent/1.0 (local knowledge assistant)"


def _strip_html(s: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", s or "")).strip()


def _format(items: list[tuple[str, str, str]], top_k: int) -> str:
    lines = [f"{i}. {title}：{body}（{url}）" for i, (title, body, url) in enumerate(items[:top_k], 1)]
    return "\n".join(lines)


def _bocha(query: str, key: str, top_k: int) -> list[tuple[str, str, str]]:
    import httpx
    r = httpx.post("https://api.bochaai.com/v1/web-search", headers={"Authorization": f"Bearer {key}"},
                   json={"query": query, "count": top_k, "summary": True}, timeout=15)
    r.raise_for_status()
    pages = ((r.json().get("data") or {}).get("webPages") or {}).get("value") or []
    return [(p.get("name", ""), (p.get("summary") or p.get("snippet") or "")[:300], p.get("url", "")) for p in pages]


def _tavily(query: str, key: str, top_k: int) -> list[tuple[str, str, str]]:
    import httpx
    r = httpx.post("https://api.tavily.com/search", headers={"Authorization": f"Bearer {key}"},
                   json={"query": query, "max_results": top_k}, timeout=20)
    r.raise_for_status()
    return [(p.get("title", ""), (p.get("content") or "")[:300], p.get("url", "")) for p in r.json().get("results") or []]


def _brave(query: str, key: str, top_k: int) -> list[tuple[str, str, str]]:
    import httpx
    r = httpx.get("https://api.search.brave.com/res/v1/web/search", params={"q": query, "count": top_k},
                  headers={"X-Subscription-Token": key, "Accept": "application/json"}, timeout=15)
    r.raise_for_status()
    results = (r.json().get("web") or {}).get("results") or []
    return [(p.get("title", ""), _strip_html(p.get("description", ""))[:300], p.get("url", "")) for p in results]


SEARCH_PROVIDERS = {"bocha": _bocha, "tavily": _tavily, "brave": _brave}


def search_provider() -> str:
    """config.local.env 里配了 SEARCH_PROVIDER 和 SEARCH_API_KEY 时用正式搜索接口，否则用必应网页。"""
    name = os.getenv("SEARCH_PROVIDER", "").strip().lower()
    return name if name in SEARCH_PROVIDERS and os.getenv("SEARCH_API_KEY", "").strip() else "bing"


def web_search(query: str, top_k: int = 5) -> str:
    """联网搜索：优先用配置的正式搜索接口，失败或没有结果时退回必应网页解析。不抛异常。"""
    provider = search_provider()
    note = ""
    if provider != "bing":
        try:
            items = SEARCH_PROVIDERS[provider](query, os.environ["SEARCH_API_KEY"].strip(), top_k)
            if items:
                return _format(items, top_k)
            note = f"（{provider} 没有结果，改用必应网页）"
        except Exception as e:
            note = f"（{provider} 搜索接口不可用：{type(e).__name__}，改用必应网页）"
    # 提示放在末尾：policy 按开头判断「无搜索结果 / 搜索不可用」
    return _bing(query, top_k) + ("\n" + note if note else "")


def _bing(query: str, top_k: int) -> str:
    """必应搜索（cn.bing.com）网页解析，返回标题、摘要和链接。"""
    try:
        import httpx
        r = httpx.get("https://cn.bing.com/search", params={"q": query, "setlang": "zh-Hans"},
                      headers={"User-Agent": BROWSER_UA, "Accept-Language": "zh-CN,zh;q=0.9"},
                      timeout=15, follow_redirects=True)
        r.raise_for_status()
        items = []
        for block in re.findall(r'<li class="b_algo"[\s\S]*?</li>', r.text):
            title = re.search(r"<h2[^>]*>([\s\S]*?)</h2>", block)
            link = re.search(r'<a[^>]+href="(https?://[^"]+)"', block)
            body = re.search(r"<p[^>]*>([\s\S]*?)</p>", block)
            if not title:
                continue
            items.append(f"{len(items) + 1}. {_strip_html(title.group(1))}：{_strip_html(body.group(1)) if body else ''}"
                         f"（{html.unescape(link.group(1)) if link else ''}）")
            if len(items) >= top_k:
                break
        return "\n".join(items) if items else "无搜索结果。"
    except Exception as e:
        return f"搜索不可用：{type(e).__name__}: {e}"[:300]


# Open-Meteo：免费、不需要 key（非商用每天 1 万次以内）
_WEATHER_CODES = {
    0: "晴", 1: "大部晴朗", 2: "多云", 3: "阴", 45: "雾", 48: "冻雾",
    51: "小毛毛雨", 53: "毛毛雨", 55: "大毛毛雨", 56: "冻毛毛雨", 57: "强冻毛毛雨",
    61: "小雨", 63: "中雨", 65: "大雨", 66: "冻雨", 67: "强冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "米雪",
    80: "阵雨", 81: "强阵雨", 82: "暴雨", 85: "阵雪", 86: "强阵雪",
    95: "雷阵雨", 96: "雷阵雨伴小冰雹", 99: "雷阵雨伴大冰雹",
}
_PLACE_SUFFIX = re.compile(r"(特别行政区|自治区|自治州|地区|省|市|县|区)$")


def _geocode(client, place: str) -> dict | None:
    """同名地点很多（如美国也有「上海市」），取人口最多的那个。"""
    names = [place]
    short = _PLACE_SUFFIX.sub("", place)
    if short and short != place:
        names.append(short)
    candidates = []
    for name in names:
        r = client.get("https://geocoding-api.open-meteo.com/v1/search",
                       params={"name": name, "count": 10, "language": "zh", "format": "json"})
        r.raise_for_status()
        candidates += r.json().get("results") or []
    return max(candidates, key=lambda x: x.get("population") or 0) if candidates else None


def weather(place: str, days: int = 3) -> str:
    """查询地点的当前天气和未来几天预报。找不到地点时以「没有找到地点」开头，网络异常时以「天气不可用」开头。"""
    place = re.sub(r"(的)?(天气|气温|预报).*$", "", (place or "").strip()).strip(" ，,。")
    if not place:
        return "没有找到地点：请提供城市名，例如「邯郸」。"
    days = max(1, min(7, int(days or 3)))
    try:
        import httpx
        with httpx.Client(timeout=15, headers={"User-Agent": WIKI_UA}) as c:
            loc = _geocode(c, place)
            if not loc:
                return f"没有找到地点「{place}」，请换成城市名再试（国外城市用英文名，如 New York）。"
            r = c.get("https://api.open-meteo.com/v1/forecast", params={
                "latitude": loc["latitude"], "longitude": loc["longitude"], "timezone": "auto", "forecast_days": days,
                "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m",
                "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
            })
            r.raise_for_status()
            data = r.json()
    except Exception as e:
        return f"天气不可用：{type(e).__name__}: {e}"[:300]
    where = "".join(x for x in (loc.get("country"), loc.get("admin1"), loc.get("name")) if x)
    cur, daily = data.get("current") or {}, data.get("daily") or {}
    lines = [f"{where}（数据来源 Open-Meteo，当地时间 {str(cur.get('time', '')).replace('T', ' ')}）"]
    if cur:
        lines.append(f"现在：{_WEATHER_CODES.get(cur.get('weather_code'), '未知')}，{cur.get('temperature_2m')}°C"
                     f"（体感 {cur.get('apparent_temperature')}°C），湿度 {cur.get('relative_humidity_2m')}%，"
                     f"风速 {cur.get('wind_speed_10m')} km/h")
    for i, day in enumerate(daily.get("time") or []):
        rain = (daily.get("precipitation_probability_max") or [None] * (i + 1))[i]
        lines.append(f"{day}：{_WEATHER_CODES.get(daily['weather_code'][i], '未知')}，"
                     f"{daily['temperature_2m_min'][i]}～{daily['temperature_2m_max'][i]}°C"
                     + (f"，降水概率 {rain}%" if rain is not None else ""))
    return "\n".join(lines)


def wiki_lookup(topic: str) -> str:
    """中文维基百科摘要：先按词条名取，取不到再搜索最接近的词条。"""
    try:
        import httpx
        from urllib.parse import quote
        headers = {"User-Agent": WIKI_UA}
        with httpx.Client(headers=headers, timeout=15, follow_redirects=True) as c:
            def summary(title: str) -> str:
                r = c.get(f"https://zh.wikipedia.org/api/rest_v1/page/summary/{quote(title, safe='')}")
                return (r.json().get("extract") or "").strip() if r.status_code == 200 else ""

            text = summary(topic.strip())
            if not text:
                r = c.get("https://zh.wikipedia.org/w/api.php", params={
                    "action": "query", "list": "search", "srsearch": topic, "srlimit": 1, "format": "json"})
                hits = r.json().get("query", {}).get("search", []) if r.status_code == 200 else []
                if hits:
                    text = summary(hits[0]["title"])
                    if text:
                        text = f"（最接近的词条：{hits[0]['title']}）{text}"
        return text[:1200] if text else "百科里没有找到这个词条。"
    except Exception as e:
        return f"百科不可用：{type(e).__name__}: {e}"[:300]