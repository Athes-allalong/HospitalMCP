"""Model rotation: round robin per turn, fail over on 429 / 404 / 5xx, cooldowns, clear error when all are busy."""
from dataclasses import replace

import pytest

from hospital_mcp import llm as llm_mod
from hospital_mcp.llm import Entry, LLMPool, RateLimitedError

OK = {"choices": [{"message": {"content": "hi"}}]}


class FakeClock:
    t = 1000.0

    def __call__(self):
        return self.t


def pool(*labels, keys=None, clock=None):
    entries = [Entry(*l.split(":", 1)) for l in labels]
    return LLMPool(entries, keys or {"groq": "g", "openrouter": "o"}, clock=clock or FakeClock())


def test_round_robin_across_turns(monkeypatch):
    used = []
    monkeypatch.setattr(llm_mod, "send", lambda p, k, m, b, timeout=60: (used.append(m), (200, {}, OK))[1])
    p = pool("groq:a", "groq:b", "openrouter:c")
    for _ in range(4):
        p.turn()([{"role": "user", "content": "x"}], [])
    assert used == ["a", "b", "c", "a"]


def test_rate_limited_model_is_skipped_and_cooled_down(monkeypatch):
    clock = FakeClock()
    calls = []

    def send(p, k, m, b, timeout=60):
        calls.append(m)
        return (429, {"retry-after": "30"}, {"error": "rate"}) if m == "a" else (200, {}, OK)
    monkeypatch.setattr(llm_mod, "send", send)
    p = pool("groq:a", "groq:b", clock=clock)
    assert p.turn()([], [])["content"] == "hi"
    assert calls == ["a", "b"]
    p.turn()([], [])                       # turn 2 starts at b
    p.turn()([], [])                       # turn 3 would start at a, but a is cooling down
    assert calls == ["a", "b", "b", "b"]
    clock.t += 31
    p.turn()([], [])
    p.turn()([], [])
    assert "a" in calls[-2:]               # back in rotation after the cooldown


def test_unknown_model_is_parked_for_an_hour(monkeypatch):
    monkeypatch.setattr(llm_mod, "send", lambda p, k, m, b, timeout=60:
                        (404, {}, {"error": {"code": "model_not_found"}}) if m == "gone" else (200, {}, OK))
    p = pool("groq:gone", "groq:ok")
    p.turn()([], [])
    assert [s for s in p.status() if s["model"] == "groq:gone"][0]["cooldown_seconds"] >= 3500


def test_all_busy_gives_a_friendly_error(monkeypatch):
    monkeypatch.setattr(llm_mod, "send", lambda *a, **k: (429, {"retry-after": "60"}, {}))
    with pytest.raises(RateLimitedError):
        pool("groq:a", "openrouter:b").turn()([], [])


def test_entries_without_a_key_are_dropped(settings):
    p = LLMPool.from_settings(replace(settings, groq_api_key="g", openrouter_api_key=None, llm_models=""))
    assert p.configured and all(s["model"].startswith("groq:") for s in p.status())
    assert not LLMPool.from_settings(replace(settings, groq_api_key=None, openrouter_api_key=None)).configured
    with pytest.raises(RuntimeError):
        LLMPool.from_settings(replace(settings, groq_api_key="g", llm_models="badformat"))


def test_ollama_needs_no_key_and_is_offline(settings, monkeypatch):
    seen = {}

    def send(p, k, m, b, timeout=60):
        seen.update(provider=p, model=m)
        return 200, {}, OK
    monkeypatch.setattr(llm_mod, "send", send)
    p = LLMPool.from_settings(replace(settings, groq_api_key=None, openrouter_api_key=None,
                                      llm_models="ollama:qwen2.5:7b"))
    assert p.configured
    p.turn()([], [])
    assert seen == {"provider": "ollama", "model": "qwen2.5:7b"}
    assert llm_mod.PROVIDERS["ollama"].startswith("http://localhost:11434")
