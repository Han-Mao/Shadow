"""模型数据出口：所有发往外部模型的请求在这里过一道（PRIVACY.md §3）。

## 为什么要有这个模块

模型的输入是「整屏截图 + UI 树文本」，里面有聊天记录、验证码、余额、账号。
这件事本身不可避免——模型要判断点哪个，就得知道屏幕上有什么。但**「不可避免」
不等于「不该管」**：至少要让「什么能出去」由一个地方统一决定，而不是散在四个入口里
各写各的。

## 设计目标：绕过不可能，而不是「调用方记得调」

原稿（Privacy V1.0）的 INV-01/INV-02 要的是这个性质。实现分两层：

1. `vision/vlm.py::_call_vlm` 调 [sanitize]——**唯一入口**，主备两条路径都覆盖；
2. `vision/vlm.py::_post_chat_completions` 调 [assert_outbound]——**兜底断言**，
   就在 `httpx.post` 前面。将来谁加了新调用点忘了走 `_call_vlm`，会在这里直接失败，
   而不是静悄悄把截图发出去。

第二层才是关键。只做第一层的话，这个模块就退化成「一种建议」。

## 第一阶段只做一件事

`SHADOW_NO_SCREENSHOT_TO_CLOUD=1` 时剥离所有截图。这不是「脱敏」，是「不发」——
最粗但最可靠的一档。它的真正用途是**量化**：打开它跑一个任务，
如果任务仍能完成，说明 UI 树够用；如果失败，正好量出「不看图损失多少」，
这个数字决定后续脱敏规则值得投多少精力。

文本脱敏（手机号/卡号/验证码）是 P0-2，敏感场景降级是 P0-3，都不在这个文件里。
"""
from __future__ import annotations

import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

ENV_NO_SCREENSHOT = "SHADOW_NO_SCREENSHOT_TO_CLOUD"

# 剥离截图后如果这条消息只剩空内容，补一句占位：OpenAI 兼容接口会直接 400。
_PLACEHOLDER = "[截图已按隐私策略移除]"


class EgressBlocked(RuntimeError):
    """请求被隐私策略拦下。

    **刻意不继承 `VlmError`**：`_call_vlm` 捕获 `VlmError` 后会切备用模型再试一次，
    而隐私拦截重试一万次也是同样的结果。让它直接抛出去，调用方能清楚地看到
    「这不是网络问题，是策略不让发」。
    """


def no_screenshot_mode() -> bool:
    """硬开关是否打开。每次现读环境变量，方便同进程内临时切换与测试。"""
    raw = (os.getenv(ENV_NO_SCREENSHOT) or "").strip().lower()
    return raw not in ("", "0", "false", "no", "off")


def sanitize(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """返回可以外发的 messages。**不改入参**——它可能还要被记录或复用。"""
    if not no_screenshot_mode():
        return messages

    cleaned: list[dict[str, Any]] = []
    stripped = 0
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            cleaned.append(message)
            continue
        kept = [part for part in content if part.get("type") != "image_url"]
        if len(kept) == len(content):
            cleaned.append(message)
            continue
        stripped += len(content) - len(kept)
        patched = dict(message)
        # 全被剥光时留一句占位：空 content 会被网关判成非法请求（400），
        # 那个报错看起来像「参数写错了」，与「隐私策略移除了截图」完全对不上。
        patched["content"] = kept or [{"type": "text", "text": _PLACEHOLDER}]
        cleaned.append(patched)

    if stripped:
        logger.info("隐私策略：已从模型请求中移除 %d 张截图（%s=1）", stripped, ENV_NO_SCREENSHOT)
    return cleaned


def assert_outbound(payload: dict[str, Any]) -> None:
    """出口兜底断言，在 `httpx.post` 之前调用。

    只在硬开关打开时生效——开关关着的时候它什么也不做，所以不是「另一个策略」，
    而是「同一策略的最后一道保险」。
    """
    if not no_screenshot_mode():
        return
    if has_image(payload):
        raise EgressBlocked(
            f"{ENV_NO_SCREENSHOT}=1 时不允许发送截图，但请求里仍有 image_url。"
            "这通常意味着有调用点绕过了 _call_vlm（见 PRIVACY.md §3 P0-1）。"
        )


def has_image(payload: dict[str, Any]) -> bool:
    """payload 里是否有图像部分。给断言与测试共用，避免两处各判各的。"""
    for message in payload.get("messages") or []:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, list) and any(
            isinstance(part, dict) and part.get("type") == "image_url" for part in content
        ):
            return True
    return False
