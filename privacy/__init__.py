"""隐私控制层。施工图见仓库根的 `PRIVACY.md`。

## 当前范围（故意很小）

只有 `egress` 一个模块：**模型数据出口**。它管「什么能发给外部模型」，
不管任务级授权、操作范围、审计分类——那些在原稿里属于 Phase 2/3，本机也还缺
本地感知能力（见 PRIVACY.md §2）。

原稿设计了 13 个模块的 `privacy/` 分层，这里**刻意没有照做**：那套结构假设
「UI 树 + 本地 OCR + 本地视觉」三源齐备，而这台机器上后两者都不存在，
建出来的目录一半是空的，反而让人以为能力已经有了。
"""
from __future__ import annotations

from .egress import (
    ENV_NO_SCREENSHOT,
    EgressBlocked,
    assert_outbound,
    has_image,
    no_screenshot_mode,
    sanitize,
)

__all__ = [
    "ENV_NO_SCREENSHOT",
    "EgressBlocked",
    "assert_outbound",
    "has_image",
    "no_screenshot_mode",
    "sanitize",
]
