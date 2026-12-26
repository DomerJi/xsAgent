"""
test_calibrate.py —— 知识库相关度阈值自动校准
不依赖 Elasticsearch：检索得分用假数据代替，只测阈值怎么算、怎么保存、优先级是否正确。
运行：python -m pytest tests/test_calibrate.py
"""
import _setup  # noqa: F401
import json
import os
import tempfile

TMP = tempfile.mkdtemp(prefix="cal-test-")
os.environ["KB_DB"] = os.path.join(TMP, "kb.sqlite")
os.environ.pop("KB_MIN_RELEVANCE", None)
os.environ.pop("KB_STRONG_RELEVANCE", None)

from meagent.kb import calibrate, core as kb  # noqa: E402


def _fake(monkeypatch, chunks, noise, rel):
    scores = iter(noise + rel)
    monkeypatch.setattr(kb, "_es", lambda *a, **k: {"count": chunks})
    monkeypatch.setattr(kb, "embed", lambda texts: [[0.0]] * len(texts))
    monkeypatch.setattr(calibrate, "_probes", lambda: ["q"] * len(noise))
    monkeypatch.setattr(calibrate, "_sample_fragments", lambda n: ["f"] * len(rel))
    monkeypatch.setattr(calibrate, "_best_score", lambda v: next(scores))


def test_defaults_without_calibration():
    kb._meta("calibration", "{}")
    assert kb.thresholds() == (kb.DEFAULT_MIN_RELEVANCE, kb.DEFAULT_STRONG_RELEVANCE)


def test_separated_scores(monkeypatch):
    noise = [0.68, 0.69, 0.70, 0.70, 0.71, 0.71, 0.72, 0.72, 0.73, 0.74]
    rel = [0.80, 0.82, 0.84, 0.85, 0.86, 0.88, 0.90, 0.91, 0.92, 0.95]
    _fake(monkeypatch, 100, noise, rel)
    r = calibrate.calibrate()
    assert r["ok"] and r["separated"], r
    assert r["noise_p90"] < r["min"] < r["relevant_p10"], r
    assert r["strong"] == round(r["min"] + calibrate.STRONG_GAP, 3) and r["recall"] == 1.0
    assert kb.thresholds() == (r["min"], r["strong"])
    assert json.loads(kb._meta("calibration"))["min"] == r["min"]


def test_overlapping_scores_are_clamped(monkeypatch):
    _fake(monkeypatch, 100, [0.88] * 10, [0.86] * 10)
    r = calibrate.measure()
    assert r["ok"] and not r["separated"] and r["min"] == calibrate.CEILING, r


def test_too_few_chunks_keeps_previous(monkeypatch):
    kb._meta("calibration", json.dumps({"ok": True, "min": 0.76, "strong": 0.785}))
    _fake(monkeypatch, 5, [0.7], [0.9])
    r = calibrate.calibrate()
    assert not r["ok"] and "片段" in r["reason"]
    assert kb.thresholds() == (0.76, 0.785)


def test_env_overrides_calibration(monkeypatch):
    kb._meta("calibration", json.dumps({"ok": True, "min": 0.76, "strong": 0.785}))
    monkeypatch.setenv("KB_MIN_RELEVANCE", "0.8")
    assert kb.thresholds() == (0.8, 0.825)
    assert kb.relevant([{"relevance": 0.79}, {"relevance": 0.81}]) == ([{"relevance": 0.81}], False)


def test_fragment():
    text = "短句。差旅报销制度规定出差回来十五天内必须提交报销单并附上发票原件。好的"
    frag = calibrate._fragment(text)
    assert 10 <= len(frag) <= 20 and frag in text
    assert calibrate._fragment("太短") == ""
