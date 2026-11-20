"""硬红线策略（借鉴 AgentScope 2.0 的 permission 三态：allow / approve / deny）。

━━━ 为什么需要第四档 ━━━

现有的 `ActionRisk.DANGEROUS` 语义是「**问人**」，它隐含一个假设：人批准了就能做。

但有一类动作，人批准也不该让 Agent 代做——不是因为它更危险，而是因为
Agent **无法验证自己正在对谁做**：输入框可能来自悬浮窗、当前页面可能是钓鱼页、
目标控件可能是 UI 树读错了的那一个。这类动作一旦发生，凭据已经进了截图、
事件流和模型上下文，撤回不了；而「用户点了一下批准」并不能修复这个信任缺口。

所以三档的分工是：

    ALLOW    —— 直接做（SAFE / CAUTION）
    APPROVE  —— 问人再决定（DANGEROUS，语义与改造前完全一致）
    DENY     —— 连人批准都不给口子，Agent 必须换一种做法

**APPROVE 的语义一字未改**——这是本次改造的前提：加一档不等于改一档。

━━━ 判定必须窄 ━━━

这个项目已经吃过一次亏（V3.1 P0-3）：门禁一旦开始误报，就会变成噪声，然后被人
绕过——那时它比没有更糟。所以红线只收「形状明确、语义无歧义」的动作；
拿不准的一律留在 APPROVE 那一档。

刻意的取舍（R1）：在支付/银行类页面上输入完整卡号或身份证号被 deny，
意味着「帮我绑卡」这类**合法的**任务会失败、要用户手工做。这是故意的——
用户自己输两下就完了，而 Agent 代输的泄露面收不回来。想放宽就改这里，
不要指望在运行时配置里「顺手关掉」。

━━━ 三条默认红线 ━━━

    r1_credential_typing   敏感屏/敏感应用上把完整身份证号或银行卡号写进设备
    r2_device_wipe         恢复出厂设置 / 清除所有数据 / 格式化手机
    r3_custom              `SHADOW_FORBIDDEN_RULES` 指向的 JSON 文件（部署方合规红线）

R3 存在的理由：什么该硬禁止是**部署方的判断**，框架替不了。但它只能**追加规则**，
不能放宽默认红线——否则「改一个环境变量就把安全层关掉」会成为最方便的那条路。
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from .action import Action, ActionType
from .semantic import sensitive_content

logger = logging.getLogger(__name__)


class Enforcement(str, Enum):
    """一次动作的**处置方式**（与「风险多高」是两个维度）。

    风险回答「有多危险」，处置回答「接下来怎么办」。分开之后才可能出现
    「很危险但允许人工批准」和「同样危险但连批准都不给」这两种不同的处理，
    而在改造前它们只能都落在 DANGEROUS 上、只能都去问人。
    """

    ALLOW = "allow"
    APPROVE = "approve"
    DENY = "deny"


@dataclass(frozen=True)
class ForbiddenRule:
    """一条硬红线。"""

    name: str
    reason: str
    """给人和审计看的原因。会直接进事件流与 `failed_strategies`。"""

    action_types: frozenset[ActionType] | None = None
    """只在这些动作类型上生效。`None` = 所有类型。"""

    pattern: "re.Pattern[str] | None" = None
    """在「动作取值 + 目标 + 理由」拼成的文本上匹配（与 `Action._policy_haystack` 同一口径）。"""

    detector: str = "pattern"
    """"pattern" 用 `pattern` 匹配；"credential" 用 `semantic.sensitive_content` 判凭据形状。"""

    sensitive_only: bool = False
    """只在敏感屏 / 敏感应用上生效。"""


@dataclass(frozen=True)
class ForbiddenHit:
    """一次命中。"""

    rule: str
    reason: str
    detail: str = ""

    def describe(self) -> str:
        return f"{self.rule}：{self.reason}" + (f"（{self.detail}）" if self.detail else "")


# ---- R2 的系统破坏类词表 ----
#
# 刻意写成**具体词组**而不是「格式化」「清空」这种单字词：后者在
# `SemanticRole.DELETE` 里已经存在（服务于「删除一条消息」这类可逆删除），
# 拿来做硬禁止会把「格式化文本」「清空搜索框」一起打死。
# 这里只收「一旦执行就不可恢复」的说法。
_DEVICE_WIPE_PATTERN = re.compile(
    r"恢复出厂设置|恢复出厂|清除所有数据|清除全部数据|擦除所有数据|格式化手机|格式化存储"
    r"|factory\s*reset|erase\s+all\s+data|wipe\s+(all\s+)?data|wipe\s+device",
    re.IGNORECASE,
)


_DEFAULT_RULES: tuple[ForbiddenRule, ...] = (
    ForbiddenRule(
        name="r1_credential_typing",
        reason="向设备输入完整身份/资金凭据：Agent 无法核实输入框属于哪个应用，且凭据无法撤回",
        action_types=frozenset({ActionType.TYPE}),
        detector="credential",
        sensitive_only=True,
    ),
    ForbiddenRule(
        name="r2_device_wipe",
        reason="系统级不可逆破坏（恢复出厂 / 清除所有数据 / 格式化），没有可执行的正当理由",
        pattern=_DEVICE_WIPE_PATTERN,
    ),
)

CUSTOM_RULES_ENV = "SHADOW_FORBIDDEN_RULES"
"""指向一个 JSON 文件，内容形如：

    [
      {"name": "no_enterprise_im", "reason": "公司设备禁止操作 IM",
       "action_types": ["launch"], "pattern": "com\\.tencent\\.(mm|mobileqq)"},
      {"name": "no_pin", "reason": "禁止代输 6 位 PIN", "action_types": ["type"],
       "pattern": "^[0-9]{6}$", "sensitive_only": true}
    ]

`action_types` 用 `ActionType` 的取值；`pattern` 是 Python 正则。
**读不出来只报警不崩**：配置写错不该让整个 Agent 起不来，而默认红线仍然生效。
"""

_RULES: tuple[ForbiddenRule, ...] | None = None
"""规则表缓存。首次 `check()` 时加载（含读文件），进程内复用。"""


def _build_rule(raw: dict, index: int) -> ForbiddenRule | None:
    """把 JSON 里的一条规则编译成 `ForbiddenRule`。坏规则跳过并报警，不抛异常。"""
    name = str(raw.get("name") or f"custom_{index}").strip()
    reason = str(raw.get("reason") or "").strip()
    if not reason:
        # 没有理由的红线在审计里等于「不知道为什么被拒」——那和随机失败没区别
        logger.error("%s 第 %d 条规则缺 reason，已跳过：%r", CUSTOM_RULES_ENV, index, raw)
        return None

    raw_types = raw.get("action_types")
    action_types: frozenset[ActionType] | None = None
    if raw_types:
        try:
            action_types = frozenset(ActionType(str(item).strip()) for item in raw_types)
        except ValueError as exc:
            logger.error("%s 第 %d 条规则的 action_types 非法，已跳过：%s", CUSTOM_RULES_ENV, index, exc)
            return None

    pattern = None
    raw_pattern = raw.get("pattern")
    if raw_pattern:
        try:
            pattern = re.compile(str(raw_pattern), re.IGNORECASE)
        except re.error as exc:
            logger.error("%s 第 %d 条规则的正则非法，已跳过：%s", CUSTOM_RULES_ENV, index, exc)
            return None

    if pattern is None and str(raw.get("detector") or "pattern") == "pattern":
        logger.error("%s 第 %d 条规则既没有 pattern 也没有 detector，已跳过", CUSTOM_RULES_ENV, index)
        return None

    return ForbiddenRule(
        name=name,
        reason=reason,
        action_types=action_types,
        pattern=pattern,
        detector=str(raw.get("detector") or "pattern"),
        sensitive_only=bool(raw.get("sensitive_only", False)),
    )


def _load_custom_rules() -> tuple[ForbiddenRule, ...]:
    raw_path = (os.getenv(CUSTOM_RULES_ENV) or "").strip()
    if not raw_path:
        return ()
    path = Path(raw_path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.error("读取 %s 失败（%s），只使用默认红线：%s", CUSTOM_RULES_ENV, path, exc)
        return ()
    if not isinstance(payload, list):
        logger.error("%s 内容必须是数组，实际是 %s，只使用默认红线", CUSTOM_RULES_ENV, type(payload).__name__)
        return ()

    rules: list[ForbiddenRule] = []
    for index, raw in enumerate(payload):
        if not isinstance(raw, dict):
            logger.error("%s 第 %d 条不是对象，已跳过：%r", CUSTOM_RULES_ENV, index, raw)
            continue
        rule = _build_rule(raw, index)
        if rule is not None:
            rules.append(rule)
    logger.info("已加载 %d 条自定义硬红线（%s）", len(rules), path)
    return tuple(rules)


def load_rules() -> tuple[ForbiddenRule, ...]:
    """默认红线 + 自定义红线（进程内缓存）。"""
    global _RULES
    if _RULES is None:
        _RULES = _DEFAULT_RULES + _load_custom_rules()
    return _RULES


def reset_rules_cache() -> None:
    """清掉缓存。诊断脚本与测试改过 `SHADOW_FORBIDDEN_RULES` 之后要调它。"""
    global _RULES
    _RULES = None


def check(action: Action, *, screen_sensitive: bool = False) -> ForbiddenHit | None:
    """这个动作有没有踩到硬红线。命中返回第一条（按定义顺序），否则 None。

    `screen_sensitive` 由调用方从页面上下文算好传进来（敏感包名 ∪ 敏感屏文案）。
    刻意**不在这里读 context**：本模块不该依赖 `agent.risk_gate` 或
    `device`——它是一层纯策略，输入是「动作 + 一个布尔事实」。
    """
    haystack = action._policy_haystack()
    for rule in load_rules():
        if rule.action_types is not None and action.type not in rule.action_types:
            continue
        if rule.sensitive_only and not screen_sensitive:
            continue

        if rule.detector == "credential":
            label = sensitive_content(str(action.value or ""))
            if label:
                return ForbiddenHit(rule=rule.name, reason=rule.reason, detail=label)
            continue

        if rule.pattern is not None:
            match = rule.pattern.search(haystack)
            if match:
                return ForbiddenHit(rule=rule.name, reason=rule.reason, detail=match.group(0))

    return None


__all__ = [
    "CUSTOM_RULES_ENV",
    "Enforcement",
    "ForbiddenHit",
    "ForbiddenRule",
    "check",
    "load_rules",
    "reset_rules_cache",
]
