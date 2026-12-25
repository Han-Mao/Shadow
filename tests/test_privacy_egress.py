"""模型数据出口：截图能不能出去，必须由一个地方说了算。

这里守的不是「功能」而是**边界**。三条约束：

1. 开关打开时，截图一张都不许出去；
2. 开关关着时，什么也不改变（不能因为加了隐私层就偷偷改行为）；
3. **绕过 `_call_vlm` 的路径必须失败**——只靠「调用方记得调」的隐私控制等于没有。

第 3 条最重要，也是最容易被后来的人破坏的一条（加新调用点时最容易漏）。
"""
from __future__ import annotations

import pytest

from privacy import egress
from privacy.egress import EgressBlocked
from vision import vlm


def _messages_with_image(text: str = "看这个界面") -> list[dict]:
    return [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": text},
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64,AAAA", "detail": "high"},
                },
            ],
        }
    ]


def test_images_are_stripped_when_switch_is_on(monkeypatch):
    """开关打开 → 截图必须消失，文字必须留着。"""
    monkeypatch.setenv(egress.ENV_NO_SCREENSHOT, "1")

    cleaned = egress.sanitize(_messages_with_image("下一步该点哪"))

    content = cleaned[0]["content"]
    assert not any(p.get("type") == "image_url" for p in content)
    assert any(p.get("type") == "text" and "下一步该点哪" in p["text"] for p in content)


def test_nothing_changes_when_switch_is_off(monkeypatch):
    """开关关着时**必须原样返回**。

    加隐私层最容易犯的错是「顺便优化一下」——一旦默认行为变了，所有基于旧行为的
    测试都失真，而失真的测试比没有测试更糟。
    """
    monkeypatch.delenv(egress.ENV_NO_SCREENSHOT, raising=False)

    original = _messages_with_image()
    cleaned = egress.sanitize(original)

    assert cleaned is original, "开关关闭时应当原样返回同一个对象，不做任何处理"
    assert egress.has_image({"messages": cleaned}) is True


def test_input_list_is_not_mutated(monkeypatch):
    """不改入参：调用方可能还要把它记进 checkpoint 或审计。"""
    monkeypatch.setenv(egress.ENV_NO_SCREENSHOT, "1")
    original = _messages_with_image()
    snapshot = repr(original)

    egress.sanitize(original)

    assert repr(original) == snapshot, "sanitize 不得就地修改传入的 messages"


def test_empty_content_gets_placeholder(monkeypatch):
    """图片被剥光后必须留占位文本。

    空 content 会被 OpenAI 兼容网关判成 400，而那个报错看起来像「参数写错了」，
    与真实原因（隐私策略移除了截图）完全对不上，排查会跑偏。
    """
    monkeypatch.setenv(egress.ENV_NO_SCREENSHOT, "1")
    only_image = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "x"}}]}]

    cleaned = egress.sanitize(only_image)

    content = cleaned[0]["content"]
    assert content and all(p.get("type") == "text" for p in content), "剥光后必须留一条文本"


def test_outbound_assertion_blocks_images(monkeypatch):
    """出口断言：开关打开时，带图的 payload 必须抛错。"""
    monkeypatch.setenv(egress.ENV_NO_SCREENSHOT, "1")

    with pytest.raises(EgressBlocked):
        egress.assert_outbound({"messages": _messages_with_image()})


def test_outbound_assertion_is_noop_when_switch_is_off(monkeypatch):
    monkeypatch.delenv(egress.ENV_NO_SCREENSHOT, raising=False)
    egress.assert_outbound({"messages": _messages_with_image()})  # 不该抛


def test_direct_post_is_blocked_even_if_call_vlm_is_bypassed(monkeypatch):
    """**最关键的一条**：绕过 `_call_vlm` 直接发请求，必须在真正发出前失败。

    这守的是「以后不会退化」。将来有人加第五个模型入口、只在 `_call_vlm` 那层做了
    脱敏的话，这条用例会立刻红——而不是等到某天发现截图又出去了。

    这里连 httpx 都不该被调用到。
    """
    monkeypatch.setenv(egress.ENV_NO_SCREENSHOT, "1")

    called: list[object] = []

    def _explode(*args, **kwargs):
        called.append((args, kwargs))
        raise AssertionError("不该走到 httpx.post")

    monkeypatch.setattr(vlm.httpx, "post", _explode)

    payload = {
        "model": "x",
        "messages": _messages_with_image(),
    }
    with pytest.raises(EgressBlocked):
        vlm._post_chat_completions("http://127.0.0.1:1/v1", {}, payload)

    assert called == [], "拦截必须发生在真正发请求之前"


def test_blocked_error_is_not_a_vlm_error(monkeypatch):
    """拦截异常不能是 `VlmError`。

    `_call_vlm` 捕获 `VlmError` 后会切备用模型再试一次——隐私拦截重试一万次
    也是同样的结果，还会把「策略不让发」伪装成「网络不稳定」。
    """
    monkeypatch.setenv(egress.ENV_NO_SCREENSHOT, "1")
    assert not issubclass(EgressBlocked, vlm.VlmError)


def test_has_image_detects_nested_and_ignores_text_only():
    """`has_image` 是断言与测试共用的判据，必须两向都准。"""
    assert egress.has_image({"messages": _messages_with_image()}) is True
    assert egress.has_image({"messages": [{"role": "user", "content": "纯文本"}]}) is False
    assert egress.has_image({"messages": []}) is False
    assert egress.has_image({}) is False


def test_call_vlm_really_calls_sanitize(monkeypatch):
    """`_call_vlm` 必须**真的**调 `sanitize`，不能只是「函数写好了放在那」。

    这条守的是一个很具体的事故模式：脱敏函数本身有完整单测、全绿，
    但主链路上那行调用被删了/被重构掉了，于是截图照样原样发出去，而测试毫无反应。
    只测函数、不测「函数有没有被调用」，等于没测。
    """
    monkeypatch.setenv(egress.ENV_NO_SCREENSHOT, "1")
    monkeypatch.setenv("VLM_API_KEY", "test-key")
    monkeypatch.setenv("VLM_MODEL", "test-model")

    seen: dict[str, object] = {}

    def _fake_call_once(config, messages, *, schema=None, max_tokens=None):
        seen["messages"] = messages
        return {"content": "{}", "structured": False}

    monkeypatch.setattr(vlm, "_call_once", _fake_call_once)

    vlm._call_vlm(_messages_with_image())

    forwarded = seen["messages"]
    assert isinstance(forwarded, list)
    assert not egress.has_image({"messages": forwarded}), (
        "_call_vlm 没有把 messages 交给 sanitize，截图会原样发出去"
    )


def test_switch_recognises_common_false_words(monkeypatch):
    """`0/false/no/off` 都要算关闭——配错方向比不配更危险。"""
    for raw in ("0", "false", "OFF", " no ", ""):
        monkeypatch.setenv(egress.ENV_NO_SCREENSHOT, raw)
        assert egress.no_screenshot_mode() is False, f"{raw!r} 应视为关闭"
    for raw in ("1", "true", "yes", "on"):
        monkeypatch.setenv(egress.ENV_NO_SCREENSHOT, raw)
        assert egress.no_screenshot_mode() is True, f"{raw!r} 应视为开启"


def test_no_screenshot_mode_skips_reading_image_file(monkeypatch):
    """开启无图模式后，构造请求时就不再读盘和 base64 编码截图。"""
    monkeypatch.setenv(egress.ENV_NO_SCREENSHOT, "1")
    seen: list[list[dict]] = []

    def _fake_call_vlm(messages, *, schema=None, max_tokens=None):
        seen.append(messages)
        return {"content": '{"action_type": "back", "thought": "ok"}'}

    monkeypatch.setattr(vlm, "_call_vlm", _fake_call_vlm)

    # 传入一个不存在的文件路径：如果代码仍去读盘编码，这里会直接 FileNotFoundError
    decision = vlm.decide_next_action("返回", "/nonexistent/should_not_be_read.png", None)
    assert decision.action.type.value == "back"
    assert seen and not egress.has_image({"messages": seen[0]})
