"""VLM 调用：页面理解、计划生成、单步决策、执行验证。不输出 ADB 命令。"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

import httpx

from models.action import COMPLETION_ACTION_TYPES, Action, ActionRisk, ActionType, Decision, Point
from models.task_plan import TaskPlan
from models.task_relation import TaskRelationResult
from privacy import egress

from . import elements

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4o"
VLM_TIMEOUT_SECONDS = 60.0
VLM_MAX_ATTEMPTS = 3
VLM_BACKOFF_SECONDS = 0.8
# 可重试状态：限流与 5xx 属瞬时故障；其余 4xx（如 401 认证失败）重试没有意义
RETRYABLE_STATUS_CODES = frozenset({408, 409, 425, 429, 500, 502, 503, 504})
# 图片精度：坐标决策必须 high；计划与验证只需判断页面语义，low 足够，能省下大量 token 与延迟
_DEFAULT_IMAGE_DETAIL = {"plan": "low", "decide": "high", "verify": "low"}

# ---- 输出上限 ----
#
# 原来写死 512。`generate_plan` 要吐 goal + constraints + success_condition + 3-8 步
# （每步还带 expected_state），中文很容易越过 512 token → 响应被截断 → JSON 不完整
# → `generate_plan` 里 `except: pass` **静默返回空计划**。计划缺失只影响提示质量，
# 所以这个 bug 不会报错，只会让任务「莫名变笨」。
#
# 默认提到 1024；计划单独给更宽的上限（它是一次性调用，且形状最大）。
VLM_MAX_TOKENS = int(os.getenv("VLM_MAX_TOKENS", "1024"))
VLM_PLAN_MAX_TOKENS = int(os.getenv("VLM_PLAN_MAX_TOKENS", "2048"))

# ---- 模型降级链（借鉴 AgentScope 2.0 的 model retry + fallback）----
#
# 改造前只有「同一个模型重试 3 次」：主模型限流、欠费、区域故障时 3 次全废，
# 整个任务就因一次模型故障中断。而长任务动辄几十步、每步都要模型——
# **模型层的稳定性是任务能不能跑完的前提**，不是锦上添花。
#
# 配 `VLM_FALLBACK_MODEL` 即启用：主模型重试用尽 → 换备用模型再试一轮。
# base_url / api_key 不配时沿用主模型的，所以「同网关换模型」只需一个变量，
# 「换区域/换账号」再补另外两个。
VLM_FALLBACK_MODEL_ENV = "VLM_FALLBACK_MODEL"
VLM_FALLBACK_BASE_URL_ENV = "VLM_FALLBACK_BASE_URL"
VLM_FALLBACK_API_KEY_ENV = "VLM_FALLBACK_API_KEY"


@dataclass(frozen=True)
class ModelConfig:
    """一次模型调用的目标端点。主用与备用共用一个形状，调用逻辑才只有一份。"""

    label: str
    base_url: str
    api_key: str
    model: str


# ---- 结构化输出（借鉴 AgentScope 2.0 的 structured output）----
#
# 改造前靠「prompt 里写『请仅返回 JSON』」+ `_extract_json` 正则抠三种候选。
# 模型多句解释、少个引号、多包一层代码块，整次决策就废——而重试一次就是
# 一次额外的模型调用（还带着一张 high detail 的截图）。
#
# `response_format: json_schema` 把约束挪到**解码阶段**，这类失败直接消失。
# 但它不能无条件开：不是所有 OpenAI 兼容网关都实现了它（旧版 Ollama、部分中转
# 服务会直接 400）。所以默认 `auto`——先带上试，被拒就退回纯文本模式并记住，
# 本进程内不再尝试。**降级路径就是改造前的老路径**，行为完全不变。
STRUCTURED_OUTPUT_MODE = os.getenv("VLM_STRUCTURED_OUTPUT", "auto").strip().lower()
_STRUCTURED_OK: bool | None = None
"""三态：None 未定 / True 该网关支持 / False 已确认不支持（本进程内不再尝试）。"""

# ---- Prompt 版本（v4.5 §七 P1）----
#
# Agent 项目最常见的一种「莫名变差」不是模型变差，是 **prompt 漂移**——改了 prompt
# 没有记录，事后没法回答「这个结果是用哪个版本产出的」。所以每个会产出决策/结论的
# prompt 都挂一个版本号，随结果写进事件流。**改 prompt 语义时 +1**（纯措辞微调、
# 不改变产出含义的可以不动），这样复现一条异常轨迹时能一路追到「哪个 prompt 版本」。
#
# 版本号进 `Decision.prompt_version`（decide / replan），随 `ACTION_DISPATCHED` 落库；
# plan / verify 的版本号也在这里声明，等它们的结果有对应落点再接（见各函数的 TODO 注释）。
PROMPT_VERSION_PLAN = "plan_v3"
"""计划 prompt（含任务级三要素 goal/constraints/success_condition，v4.3 §1）。"""

PROMPT_VERSION_DECIDE = "decide_v6"
"""单步决策 prompt（含计划上下文与目标证据，v4.3 §1；v5 起用 element_id 定位；
v6 起带上进度摘要 `agent.digest`）。"""

PROMPT_VERSION_REPLAN = "replan_v2"
"""结构化 Re-plan prompt（v2 起带上元素编号列表，替代手段才真的可执行）。"""

PROMPT_VERSION_VERIFY = "verify_v1"
"""验证 prompt（三层：dispatch / effect / goal）。"""

PROMPT_VERSION_RELATION = "relation_v1"
"""任务关系判定 prompt。"""



def _image_detail(stage: str) -> str:
    """按阶段取图片精度，可用 VLM_DETAIL_PLAN / VLM_DETAIL_DECIDE / VLM_DETAIL_VERIFY 覆盖。"""
    return os.getenv(f"VLM_DETAIL_{stage.upper()}", _DEFAULT_IMAGE_DETAIL[stage])


# ---- JSON Schema（结构化输出用）----
#
# 三条刻意的设计取舍：
#
# 1. **`strict: False`**。strict 模式要求所有属性都进 `required`（可选字段得显式给
#    null），而本项目的动作字段大量依赖「视 action_type 而定」（back 没有 target，
#    type 才有 value）。硬套 strict 会逼模型给一堆 null，反而更容易出错。
#    strict=False 仍能约束**形状与枚举**，这才是我们要的那部分。
# 2. **`target` / `value` 只声明 string**。prompt 里本来就要求字符串；模型历史上
#    偶尔吐 `{"x":..,"y":..}` 对象，`_parse_action` 已经能兜住，不需要 schema 支持。
# 3. **`required` 只放最少的那一个**。多写只会让网关更挑剔，而 `_parse_action`
#    对缺字段本来就有明确处置（缺 action_type 才是硬错误）。

_ACTION_TYPE_VALUES = [t.value for t in ActionType if t is not ActionType.DONE_REQUEST]
"""暴露给模型的 action_type 取值。排除 DONE_REQUEST——它是 DONE 的内部别名，
prompt 里从未出现过，放进来只会让模型有机会输出一个它看不懂的词。"""

_RELATION_VALUES = ["subtask", "super_task", "unrelated", "duplicate", "interrupt"]
"""必须与 `RELATION_PROMPT` 里的五个选项逐字一致。"""

_DECISION_JSON_SCHEMA: dict[str, Any] = {
    "name": "next_action",
    "strict": False,
    "schema": {
        "type": "object",
        "properties": {
            "thought": {"type": "string"},
            "action_type": {"type": "string", "enum": _ACTION_TYPE_VALUES},
            "element_id": {"type": "integer"},
            "target": {"type": "string"},
            "value": {"type": "string"},
            "step_done": {"type": "boolean"},
            "done": {"type": "boolean"},
            "risk_hint": {"type": "string", "enum": ["safe", "caution", "dangerous"]},
            "goal_evidence": {
                "type": "object",
                "properties": {
                    "package": {"type": "string"},
                    "activity": {"type": "string"},
                    "text": {"type": "string"},
                    "resource_id": {"type": "string"},
                },
            },
        },
        "required": ["action_type"],
    },
}

_PLAN_JSON_SCHEMA: dict[str, Any] = {
    "name": "task_plan",
    "strict": False,
    "schema": {
        "type": "object",
        "properties": {
            "goal": {"type": "string"},
            "constraints": {"type": "array", "items": {"type": "string"}},
            "success_condition": {"type": "string"},
            "steps": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "goal": {"type": "string"},
                        "expected_state": {"type": "string"},
                    },
                    "required": ["goal"],
                },
            },
        },
        "required": ["steps"],
    },
}

_VERIFY_JSON_SCHEMA: dict[str, Any] = {
    "name": "verify_result",
    "strict": False,
    "schema": {
        "type": "object",
        "properties": {
            # 取值集合由 `VerifyResult` 决定，见下方同名定义的填充处——
            # 不在本行直接引用，是因为此位置在该类定义之前。
            "result": {"type": "string"},
            "reason": {"type": "string"},
        },
        "required": ["result"],
    },
}

_VERIFY_VALUES = ("ok", "error", "done")
"""与 `VerifyResult` 逐值一致（见下方断言）。改枚举时必须同步这里。"""

_RELATION_JSON_SCHEMA: dict[str, Any] = {
    "name": "task_relation",
    "strict": False,
    "schema": {
        "type": "object",
        "properties": {
            "relation": {"type": "string", "enum": _RELATION_VALUES},
            "confidence": {"type": "number"},
            "reason": {"type": "string"},
        },
        "required": ["relation"],
    },
}


class VlmError(RuntimeError):
    pass


class VlmParseError(VlmError):
    pass


class VlmVerifyError(VlmError):
    """VLM 给了一个**无法解读**的验证结论。

    单独一个异常类型是有意的（V2.2 §七）：以前 `str(data.get("result", "ok")).lower()`
    会把 `{}` 解析成 `"ok"`、把 `{"result": "banana"}` 解析成 `"banana"`，
    而 verifier 对认不出的值一律按成功处理——等于「模型胡说 = 这步过了」。
    现在它必须是一个明确的错误，由调用方按「证据不足」处理。
    """


class VerifyResult(str, Enum):
    """验证结论的**严格**取值集合（V2.2 §七）。"""

    OK = "ok"
    ERROR = "error"
    DONE = "done"


# 枚举一旦改动而 schema 没跟上，模型就会被约束在一个过时的取值集合里——
# 而那类故障（「模型永远吐不出新值」）极难从日志看出来。所以在这里钉一次。
assert tuple(v.value for v in VerifyResult) == _VERIFY_VALUES, "schema 与 VerifyResult 枚举不同步"
_VERIFY_JSON_SCHEMA["schema"]["properties"]["result"]["enum"] = list(_VERIFY_VALUES)


def _encode_image(path: str | Path) -> str:
    data = Path(path).read_bytes()
    return base64.b64encode(data).decode("utf-8")


def _extract_json(text: str) -> dict[str, Any]:
    """从可能包含 markdown 代码块或解释文字的文本中提取 JSON 对象。

    VLM 经常在 JSON 前后附带说明（"好的，我的判断是：{...}"），直接 json.loads 会失败，
    因此按「代码块 → 最外层大括号 → 原文」依次尝试。
    """
    if not isinstance(text, str) or not text.strip():
        raise VlmParseError("VLM 返回内容为空")

    candidates = [m.group(1).strip() for m in re.finditer(r"```(?:json)?\s*([\s\S]*?)```", text)]
    candidates.append(text.strip())
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])

    for candidate in candidates:
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data

    raise VlmParseError(f"无法从 VLM 响应中解析 JSON 对象: {text[:200]!r}")


def _compact_ui_tree(ui_tree: str | None, max_nodes: int = elements.MAX_NODES) -> str:
    """把 XML 压缩成「编号 + 标签 + 坐标」的可点击元素列表。

    过滤与排序的理由（屏幕外元素会占满名额、树序≠视觉序）见 `vision/elements`
    的模块说明——那是唯一实现，这里只做渲染。**不要在这里另写一份排序**：
    模型看到的编号和第 7 号究竟对应哪个元素，必须与 `grounding.resolve_element`
    回查时用的一致，否则点错地方且不报错。
    """
    return elements.render_lines(elements.numbered_nodes(ui_tree, max_nodes))


def build_plan_prompt(instruction: str, screenshot_path: str, ui_tree: str | None) -> str:
    tree = _compact_ui_tree(ui_tree)
    return (
        "你正在控制一部 Android 设备。请根据当前页面截图与可点击元素列表，"
        f"为以下任务制定一份执行计划（3-8 步）：\n{instruction}\n\n"
        "可点击元素（部分）：\n" + (tree or "无") + "\n\n"
        # 规划阶段就得说清「打开应用」怎么做。否则模型会把
        # 「先展开文件夹 → 再找到图标点进去」写成计划步骤，而那条路在真机上很脆：
        # 未展开的文件夹里，预览缩略图也是 clickable 的，点它**不会有任何反应**，
        # 而验证只会说「页面未进入预期状态」（2026-09-18 真机实测，连失败三次）。
        "打开某个应用用 launch 动作，value 直接写应用名（如「拼多多」）或包名；"
        "不要把「展开文件夹 → 找到图标 → 点击」这类步骤写进计划。\n"
        "需要输入文字时，先规划一步「点击输入框」，再规划一步「输入文字」——"
        "type 只对已有焦点的输入框生效。\n\n"
        "请先复述这次任务的三件事，再给步骤（v4.3 §1：任务级的规划上下文）：\n"
        "  `goal`              —— 这一趟到底要达成什么（一句话）\n"
        "  `constraints`       —— 执行过程中**不许做**什么（数组，没有就给空数组）\n"
        "  `success_condition` —— 什么现象出现才算完成（一句话，可被观察到的）\n"
        "然后给每一步：`goal`（这一步要达成什么）与 "
        "`expected_state`（做完之后页面上应该能看到什么，用于事后核对）。\n"
        "请仅返回 JSON：\n"
        "{\n"
        '  "goal": "打开微信给张三发消息",\n'
        '  "constraints": ["不要跳转到浏览器"],\n'
        '  "success_condition": "消息出现在与张三的聊天里",\n'
        '  "steps": [\n'
        '    {"goal": "打开微信", "expected_state": "微信首页出现"},\n'
        '    {"goal": "进入与张三的聊天", "expected_state": "聊天页标题是张三"}\n'
        "  ]\n"
        "}"
    )


def _format_target(target: Any) -> str:
    if isinstance(target, dict):
        return "(" + ",".join(f"{k}={v}" for k, v in target.items()) + ")"
    return str(target)


def _format_action(action: Any) -> str:
    """把 action 压成一行。

    history 里的 action 是 dict，整块 dump 进 prompt 又长又难读；而 action 为 None
    的观察步（如计划阶段的初始截图）直接显示 "None" 会让模型误以为发生了动作。
    """
    if not action:
        return "（无动作，仅观察）"
    if not isinstance(action, dict):
        return str(action)

    parts = [str(action.get("type") or "?")]
    target = action.get("target")
    if target is not None:
        parts.append(_format_target(target))
    value = action.get("value")
    if value is not None:
        parts.append(f"value={value!r}")
    return " ".join(parts)


def build_decision_prompt(
    instruction: str,
    screenshot_path: str,
    ui_tree: str | None,
    history: list[dict[str, Any]],
    plan: list[str],
    current_step_goal: str = "",
    plan_context: str = "",
    progress_digest: str = "",
) -> str:
    steps = "\n".join(
        f"步骤 {o['step']}: {_format_action(o.get('action'))} -> {o.get('status')} "
        f"({o.get('message') or '无说明'})"
        for o in history[-5:]
    )
    plan_text = "\n".join(f"{i+1}. {p}" for i, p in enumerate(plan)) if plan else "无"
    focus = current_step_goal.strip() or "（尚未确定，请自行判断）"
    tree = _compact_ui_tree(ui_tree)
    # 任务级上下文（目标 / 约束 / 完成条件，v4.3 §1）：**空就不占篇幅**——
    # 「约束：无」这种行只会稀释 prompt，而模型对「没写」和「空」的理解是一样的。
    return (
        "你正在控制一部 Android 设备。任务：\n" + instruction + "\n\n"
        + (plan_context + "\n\n" if plan_context else "")
        + "整体计划（[状态] 目标）：\n" + plan_text + "\n\n"
        "当前聚焦步骤：\n" + focus + "\n\n"
        # 进度摘要（`agent.digest`）：走过的页面 / 失败过的做法 / 预算消耗。
        # 它补的是「最近执行记录」之外的那段记忆——第 6 步之后，模型不必再从零
        # 理解局面；而「已经失败过的做法」以前根本进不了决策 prompt，只在 Re-plan
        # 时出现，于是常规决策会反复重试同一条走不通的路。
        # 空就不占篇幅（与 plan_context 同一原则：写「无」只会稀释 prompt）。
        + (progress_digest + "\n\n" if progress_digest else "")
        + "最近执行记录：\n" + (steps or "无") + "\n\n"
        "当前页面可点击元素（行首数字就是它的 element_id）：\n" + (tree or "无") + "\n\n"
        "请以 JSON 格式返回下一步操作，不要包含其他解释：\n"
        "{\n"
        '  "thought": "对当前页面的简短分析",\n'
        '  "action_type": "tap|long_press|type|swipe|back|home|launch|wait|done",\n'
        '  "element_id": 3,\n'
        '  "target": "备用的定位方式：点击坐标 x,y；swipe 填起终点 x1,y1,x2,y2；launch 时留空",\n'
        '  "value": "type 时填要输入的文本；wait 时填毫秒；swipe 时填滑动时长（毫秒）；launch 时填应用名或包名",\n'
        '  "step_done": false,\n'
        '  "done": false,\n'
        '  "risk_hint": "safe|caution|dangerous（仅建议，最终风险由服务端策略裁定）",\n'
        '  "goal_evidence": {"package": "当前应在的包名", "activity": "当前应在的 Activity", "text": "页面上应出现的文字"}\n'
        "}\n"
        "step_done 表示「做完这个动作后，当前聚焦步骤是否已经达成」；done 表示整个任务是否已经完成。\n"
        "注意：done 只是**申请**完成——服务端会用截图、UI 树与包名独立核验，"
        "核验不通过会把任务打回来继续做。所以声称完成时请把 goal_evidence 填上，"
        "否则这次完成申请会因为没有独立证据而被记为「未验证」。\n"
        # ── 定位方式（2026-09-16 / 09-17 / 09-18 三次真机失败换来的教训）──
        #
        # ① 改造前只有一条路：`target` 填坐标、或填一段元素描述。而描述只有在
        #    **恰好是 UI 文本的子串**时才匹配得上（见 `parser._text_score`），
        #    模型写「拼多多应用图标」就永远匹配不上，而报错只说「没找到元素」，
        #    指向了完全无关的方向。当时加的对策是「**不要**编描述，直接抄坐标」——
        #    那是**用 prompt 补工具设计的缺陷**：它让模型少了一条能力，
        #    而不是让它更准，代价是坐标只有视觉估算的精度。
        #
        #    现在有 `element_id`：编号由服务端生成，模型只能引用一个**已经存在**的
        #    编号（编不出不存在的元素），服务端拿它回查同一棵 UI 树就能取到控件
        #    bounds 的中心，中间不需要任何估算。于是变成「优先编号，坐标兜底」。
        "要点击/长按列表里的某个元素时，**优先填 `element_id`**：那一行开头的数字就是它"
        "（列表第 7 行 → 填 7）。这条路是服务端回查真实控件边界，比你估的坐标准。"
        "编号超出列表范围会直接失败，所以只填你在上面看得到的行号。\n"
        "**不要**自己编「XX图标」「XX按钮」这类描述填进 target——"
        "它只有恰好是列表文本的子串时才匹配得上，编出来的名字会直接失败。\n"
        "确实要按坐标点（列表里没有目标、或需要点空白区域）时，把 `x,y` 填进 `target`。\n"
        # ② 打开应用原本靠点桌面图标，而桌面图标可能在文件夹里、
        #    或者只是文件夹预览的缩略图——后者点了不会有任何反应，
        #    且失败信息含糊（`VLM 判定页面未进入预期状态`）。
        #    launch 现在支持直接写应用名（AppResolver），所以把它明说出来。
        "打开某个应用用 launch，**value 直接写应用名（如「拼多多」）或包名，两种都支持**；"
        "不要去点桌面上的应用图标——它可能在文件夹里，或只是文件夹预览的缩略图，点了不会有反应。\n"
        # ③ 输入文字前必须先点输入框（2026-09-18 真机：模型直接 type，被设备层拒绝，
        #    报「没有可输入的控件」；而它 replan 时又跑回去重新启动应用，越修越远）。
        #    type 只对**已有焦点**的输入框生效，这一步不能省。
        "需要输入文字时，**先用一个 tap 动作点中输入框**（填它的 element_id）让它获得焦点，"
        "再单独发一个 type 动作；type 不会自己去找输入框，没焦点时会直接失败。"
        )


def build_replan_prompt(context: dict[str, Any], ui_tree: str | None = None) -> str:
    """结构化 Re-plan prompt（V2 §十六）。

    明确告诉模型「是这种执行方式失败，不是任务失败」，并列出已经试过的做法，
    否则它极大概率把同一个动作原样重发一遍。
    """
    previous = _format_action(context.get("previous_action"))
    tried = context.get("failed_strategies") or []
    tried_text = "\n".join(f"- {item}" for item in tried) if tried else "（暂无）"
    alternatives = context.get("available_alternatives") or []
    alternatives_text = "\n".join(f"- {item}" for item in alternatives) if alternatives else "（无）"

    return (
        "你正在控制一部 Android 设备。**任务本身没有失败**，失败的是下面这种执行方式。\n"
        "请换一种做法，不要重复已经失败过的动作。\n\n"
        f"任务：{context.get('task', '')}\n"
        f"当前步骤：{context.get('current_step', '')}\n"
        f"上一次动作：{previous}\n"
        f"失败原因：{context.get('failure_reason') or '未知'}\n\n"
        "已经失败过的做法：\n" + tried_text + "\n\n"
        "可以尝试的替代手段：\n" + alternatives_text + "\n\n"
        # 元素列表原来**没有**出现在 Re-plan prompt 里：模型只能看截图，
        # 于是「换一种定位方式」这件事它其实做不到——它没有可引用的元素清单，
        # 只能再描述一遍（而描述匹配正是上一轮失败的常见原因）。
        # 现在与决策 prompt 用同一份编号列表，替代手段里的「改用 UI 树定位」才真的可行。
        "当前页面可点击元素（行首数字就是它的 element_id）：\n"
        + (elements.render_lines(elements.numbered_nodes(ui_tree)) or "无")
        + "\n\n"
        "请以 JSON 格式返回下一步操作：\n"
        "{\n"
        '  "thought": "这次改用哪种定位/路径，以及为什么上次会失败",\n'
        '  "action_type": "tap|long_press|type|swipe|back|home|launch|wait|done",\n'
        '  "element_id": 3,\n'
        '  "target": "备用的定位方式：点击坐标 x,y；swipe 填 x1,y1,x2,y2",\n'
        '  "value": "type 时填文本；wait 时填毫秒；swipe 时填滑动时长",\n'
        '  "step_done": false,\n'
        '  "done": false\n'
        "}\n"
        "定位优先填 `element_id`（上面列表行首的数字），坐标只在列表里没有目标时用。"
    )


def _post_chat_completions(url: str, headers: dict[str, str], payload: dict[str, Any]) -> httpx.Response:
    """带指数退避的 VLM 请求。

    主循环的重试只作用于 action 维度；VLM 自己若不重试，一次限流或网络抖动就会
    连锁触发无谓的 Re-plan，甚至让整个任务失败。
    """
    # 出口兜底断言（PRIVACY.md P0-1）。放在重试循环**之外**：策略拦截重试没有意义，
    # 而且这里就在 `httpx.post` 前面——任何绕过 `_call_vlm` 的新调用点都会撞在这里，
    # 而不是把截图静悄悄发出去。
    egress.assert_outbound(payload)

    last_error = ""
    for attempt in range(1, VLM_MAX_ATTEMPTS + 1):
        try:
            resp = httpx.post(url, headers=headers, json=payload, timeout=VLM_TIMEOUT_SECONDS)
        except httpx.TimeoutException as exc:
            last_error = f"请求超时: {exc}"
        except httpx.TransportError as exc:
            last_error = f"网络错误: {exc}"
        else:
            if resp.status_code not in RETRYABLE_STATUS_CODES:
                return resp
            last_error = f"HTTP {resp.status_code}"

        if attempt < VLM_MAX_ATTEMPTS:
            delay = VLM_BACKOFF_SECONDS * (2 ** (attempt - 1))
            logger.warning(
                "VLM 请求失败（第 %d/%d 次，%s），%.1fs 后重试",
                attempt,
                VLM_MAX_ATTEMPTS,
                last_error,
                delay,
            )
            time.sleep(delay)

    raise VlmError(f"VLM 请求失败（已重试 {VLM_MAX_ATTEMPTS} 次）: {last_error}")


def _primary_config() -> ModelConfig:
    """主模型端点（沿用改造前的三个环境变量，默认值不变）。"""
    return ModelConfig(
        label="primary",
        base_url=os.getenv("VLM_BASE_URL", DEFAULT_BASE_URL).rstrip("/"),
        api_key=os.getenv("VLM_API_KEY") or "",
        model=os.getenv("VLM_MODEL", DEFAULT_MODEL),
    )


def _fallback_config(primary: ModelConfig) -> ModelConfig | None:
    """备用端点。未配 `VLM_FALLBACK_MODEL` 时返回 None——即**默认不启用**，
    行为与改造前完全一致，不会因为多了这条链路而多打一次请求。"""
    model = (os.getenv(VLM_FALLBACK_MODEL_ENV) or "").strip()
    if not model:
        return None
    return ModelConfig(
        label="fallback",
        base_url=(os.getenv(VLM_FALLBACK_BASE_URL_ENV) or primary.base_url).rstrip("/"),
        api_key=os.getenv(VLM_FALLBACK_API_KEY_ENV) or primary.api_key,
        model=model,
    )


def _wants_structured_output(schema: dict[str, Any] | None) -> bool:
    """这次调用要不要带 `response_format`。

    `auto`（默认）先用、被拒再退；`on` 强制带（调私有网关时想早点发现不支持）；
    `off` 一律不带（调试解析问题时用它把变量收敛掉）。
    """
    if schema is None:
        return False
    mode = STRUCTURED_OUTPUT_MODE
    if mode in ("off", "0", "false", "none"):
        return False
    if mode in ("on", "1", "true", "force"):
        return True
    return _STRUCTURED_OK is not False


_SCHEMA_REJECTION_HINTS = ("response_format", "json_schema", "structured", "schema")


def _is_schema_rejection(resp: httpx.Response) -> bool:
    """这个 4xx 是不是「不认 response_format」造成的。

    只认 400/404/422 且报文里出现相关字样——非 schema 类的 400（模型名写错、
    参数非法）不该被当成「网关不支持结构化输出」，否则会误关掉一个本来能用的能力。
    判错的代价只是多一次请求，比误判沉默地降级要好。
    """
    if resp.status_code not in (400, 404, 422):
        return False
    body = (resp.text or "")[:600].lower()
    return any(hint in body for hint in _SCHEMA_REJECTION_HINTS)


def _extract_message(resp: httpx.Response) -> dict[str, Any]:
    """从响应里取出 message 对象（兼容 content 为列表的新型 multimodal 格式）。"""
    try:
        data = resp.json()
        choice = data["choices"][0]
        message = choice["message"]
        # 兼容 content 为列表的新型 multimodal 格式，如果第一个块有文本就取它
        if isinstance(message.get("content"), list) and len(message["content"]) > 0:
            for block in message["content"]:
                if block.get("type") == "text":
                    message["content"] = block.get("text", "")
                    break
        # 确保 content 为字符串，否则取空
        if not isinstance(message.get("content"), str):
            message["content"] = ""
        return message
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        # ValueError 覆盖 resp.json() 对非法 JSON 的解码失败，统一收敛为 VlmError
        raise VlmError(f"无法解析 VLM 响应结构: {exc}") from exc


def _call_once(
    config: ModelConfig,
    messages: list[dict],
    *,
    schema: dict[str, Any] | None = None,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    """向**一个**端点发一次完整的请求（含重试与结构化输出降级）。"""
    global _STRUCTURED_OK

    if not config.api_key:
        if config.label == "primary":
            # 文案保持一致：既有测试与排障脚本按这句话判断「没配 key」。
            raise VlmError("未设置 VLM_API_KEY 环境变量")
        raise VlmError(f"未设置备用模型的 API Key（{VLM_FALLBACK_API_KEY_ENV} 或 VLM_API_KEY）")

    payload: dict[str, Any] = {
        "model": config.model,
        "messages": messages,
        "max_tokens": VLM_MAX_TOKENS if max_tokens is None else max_tokens,
    }
    if _wants_structured_output(schema):
        payload["response_format"] = {"type": "json_schema", "json_schema": schema}

    url = f"{config.base_url}/chat/completions"
    headers = {
        "Authorization": f"Bearer {config.api_key}",
        "Content-Type": "application/json",
    }

    def _post(body: dict[str, Any]) -> httpx.Response:
        """发包，并把「哪个模型失败了」写进错误信息。

        必须带上模型标识：有主备两个模型时，`_post_chat_completions` 抛出的
        「已重试 3 次」本身不说是谁——排障时看到这句话只能靠猜。
        """
        try:
            return _post_chat_completions(url, headers, body)
        except VlmError as exc:
            raise VlmError(f"模型 {config.model}（{config.label}）：{exc}") from exc

    resp = _post(payload)

    # 网关不认 response_format → 去掉它重发一次，而不是让整次决策失败。
    # 这是本次改造的核心保证：**改造前的老路径必须随时可用**。否则「换个网关就跑不起来」
    # 会比原来偶尔的解析失败糟糕得多。
    if "response_format" in payload and _is_schema_rejection(resp):
        _STRUCTURED_OK = False
        logger.warning(
            "模型 %s 的网关不支持 response_format（HTTP %s），已退化为纯文本 JSON 模式，"
            "本进程内不再尝试结构化输出",
            config.model,
            resp.status_code,
        )
        payload.pop("response_format", None)
        resp = _post(payload)

    try:
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        # 走到这里的是不可重试的 4xx（认证失败、请求非法等），直接暴露给上层
        raise VlmError(f"VLM 请求失败（{config.label}:{config.model}）: {exc}") from exc

    if "response_format" in payload:
        # 带上并成功了 → 记下这个网关支持，后续调用不必再试探
        _STRUCTURED_OK = True

    return _extract_message(resp)


def _call_vlm(
    messages: list[dict],
    *,
    schema: dict[str, Any] | None = None,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    """调用模型。**主模型重试用尽后切备用模型**（借鉴 AgentScope 2.0 的 fallback）。

    `schema` 给了就走结构化输出（网关不支持会自动退化，见 `_call_once`），
    不给就是改造前的纯文本行为——老调用点一行不用改。
    """
    primary = _primary_config()
    # 隐私出口（PRIVACY.md P0-1/P0-4）：在这里做一次，主备两条路径都覆盖。
    # 放进 `_call_once` 会因为主备切换而重复处理（幂等但白做一遍，审计也会记两遍）。
    messages = egress.sanitize(messages)
    try:
        return _call_once(primary, messages, schema=schema, max_tokens=max_tokens)
    except VlmError as exc:
        fallback = _fallback_config(primary)
        if fallback is None:
            raise
        logger.warning(
            "主模型 %s 调用失败（%s），切换到备用模型 %s", primary.model, exc, fallback.model
        )
        try:
            return _call_once(fallback, messages, schema=schema, max_tokens=max_tokens)
        except VlmError as fallback_exc:
            raise VlmError(
                f"主备模型均失败：primary({primary.model}) → {exc}；"
                f"fallback({fallback.model}) → {fallback_exc}"
            ) from fallback_exc


def generate_plan(instruction: str, screenshot_path: str, ui_tree: str | None) -> "TaskPlan":
    """根据首屏生成一份计划（`TaskPlan{goal, constraints, success_condition, steps}`）。

    归一化放在这里而不是让每个调用方自己判类型（v4.2 §三 P1 / v4.3 §1）：
    `Task.set_plan` 要能吃「完整 dict」「纯步骤列表」「TaskPlan」三种形状，
    而那三种形状的解析只该有一份（`TaskPlan.from_payload`）。

    模型不按 prompt 给（只给步骤数组、或干脆只给字符串）时**降级而不是报错**：
    计划缺失只影响提示质量，不该让任务直接失败。
    """
    image_b64 = _encode_image(screenshot_path)
    prompt = build_plan_prompt(instruction, screenshot_path, ui_tree)
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/png;base64,{image_b64}", "detail": _image_detail("plan")},
                },
            ],
        }
    ]

    try:
        content = _call_vlm(
            messages, schema=_PLAN_JSON_SCHEMA, max_tokens=VLM_PLAN_MAX_TOKENS
        )["content"]
        data = _extract_json(content)
        if isinstance(data, dict):
            return TaskPlan.from_payload(data)
        if isinstance(data, list):
            return TaskPlan.from_payload(data)
    except (VlmError, json.JSONDecodeError, KeyError) as exc:
        # 计划缺失只影响提示质量，不该让任务直接失败——这一点不变。
        # 但它**必须留下痕迹**：改造前这里是 `pass`，于是「截断/解析失败 → 空计划」
        # 完全静默，表现成「任务莫名变笨」，日志里一个字都没有。
        logger.warning("计划生成失败，本次任务将在无计划状态下执行：%s", exc)
    return TaskPlan()


def _normalize_plan_item(item: Any) -> dict:
    """计划里的一项 → `{"goal": …, "expected_state": …}`（模型给字符串也认）。

    保留给旧调用点与用例；新代码走 `TaskPlan.from_payload` →
    `models.task_step.build_steps`（同一条归一化路径）。
    """
    if isinstance(item, dict):
        return {
            "goal": str(item.get("goal") or item.get("description") or "").strip(),
            "expected_state": str(item.get("expected_state") or item.get("expect") or "").strip(),
        }
    return {"goal": str(item).strip(), "expected_state": ""}


def decide_next_action(
    instruction: str,
    screenshot_path: str,
    ui_tree: str | None,
    history: list[dict[str, Any]] | None = None,
    plan: list[str] | None = None,
    current_step_goal: str = "",
    plan_context: str = "",
    progress_digest: str = "",
) -> Action:
    """根据截图与任务历史，调用 VLM 返回下一步 Action。

    `plan_context` 是任务级的目标/约束/完成条件（v4.3 §1），
    由 `Task.plan_context_lines()` 渲染——每一步决策都看得到「别跑偏、别越约束」。

    `progress_digest` 是「这一趟走过什么」的有界摘要（`agent.digest`），
    补「最近 5 步」够不着的那段记忆。
    """
    image_b64 = _encode_image(screenshot_path)
    prompt = build_decision_prompt(
        instruction, screenshot_path, ui_tree, history or [], plan or [], current_step_goal,
        plan_context, progress_digest,
    )
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/png;base64,{image_b64}", "detail": _image_detail("decide")},
                },
            ],
        }
    ]

    try:
        content = _call_vlm(messages, schema=_DECISION_JSON_SCHEMA)["content"]
        data = _extract_json(content)
    except VlmParseError:
        raise
    except (VlmError, json.JSONDecodeError) as exc:
        raise VlmParseError(f"无法解析 VLM 响应: {exc}") from exc

    return _parse_decision(data, prompt_version=PROMPT_VERSION_DECIDE)


def replan_action(
    context: dict[str, Any],
    screenshot_path: str,
    ui_tree: str | None,
    history: list[dict[str, Any]] | None = None,
) -> Action:
    """结构化 Re-plan：换一种执行方式，而不是重发同一个动作。"""
    image_b64 = _encode_image(screenshot_path)
    prompt = build_replan_prompt(context, ui_tree)
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/png;base64,{image_b64}", "detail": _image_detail("decide")},
                },
            ],
        }
    ]

    try:
        content = _call_vlm(messages, schema=_DECISION_JSON_SCHEMA)["content"]
        data = _extract_json(content)
    except VlmParseError:
        raise
    except (VlmError, json.JSONDecodeError) as exc:
        raise VlmParseError(f"无法解析 Re-plan 响应: {exc}") from exc

    return _parse_decision(data, prompt_version=PROMPT_VERSION_REPLAN)


def _parse_element_id(raw: Any) -> int | None:
    """解析模型给的元素编号（1-based，见 `vision/elements`）。

    「读宽写严」：
    - `None` / 空串 = **没给**，走 `target` 兜底。这是常见情形，不能当错误。
    - 给了就必须是正整数。0、负数、`"第七个"`、`true` 一律报错。

    为什么越界值要报错而不是忽略：编号这条路径存在的**全部意义**是「模型只能引用
    一个已存在的元素」。一旦允许它给个 0 或负数再被静默忽略，它就又回到了「随手编
    一个东西，服务端兜底」的老样子——而那种静默容错正是 09-16 那几次真机失败的成因。

    注意这里只校验「形状」，**范围**（是否超出当前列表）由 `grounding.resolve_element`
    在真正回查时判——那里才知道这一屏究竟有几个元素。
    """
    if raw is None:
        return None
    if isinstance(raw, str) and not raw.strip():
        return None
    if isinstance(raw, bool):
        # bool 是 int 的子类，不拦的话 `true` 会变成 1，静默点错元素
        raise VlmParseError(f"element_id 必须是整数，收到布尔值 {raw!r}")
    if isinstance(raw, float) and not raw.is_integer():
        # `int(3.7)` 静默变 3 —— 落在一个真实存在的元素上，于是「点错了但不报错」。
        # 这正是编号这条路径存在的意义要避免的事，所以有小数就拒。
        raise VlmParseError(f"element_id 必须是整数（收到小数 {raw!r}），不要四舍五入")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise VlmParseError(f"element_id 必须是整数，收到 {raw!r}") from exc
    if value < 1:
        raise VlmParseError(f"element_id 从 1 开始计数，收到 {value}")
    return value


def _parse_action(data: dict[str, Any]) -> Action:
    action_type_str = data.get("action_type")
    if not action_type_str:
        raise VlmParseError("VLM 未返回 action_type")

    try:
        action_type = ActionType(action_type_str)
    except ValueError as exc:
        raise VlmParseError(f"VLM 返回未知 action_type: {action_type_str}") from exc

    target = data.get("target")
    if isinstance(target, dict):
        # 保留浮点，归一化坐标(0,1)交由 grounding 依据屏幕尺寸换算，避免 int() 截断成 0
        target = Point(x=target.get("x", 0), y=target.get("y", 0))

    element_id = _parse_element_id(data.get("element_id"))

    value = data.get("value")
    reason = data.get("thought", "")

    if data.get("done") and action_type not in COMPLETION_ACTION_TYPES:
        action_type = ActionType.DONE

    # 模型的风险表态写进 `risk_hint`（**建议**），而不是 `risk`（权威标注）。
    # 两者在 effective_risk 里等价（都只能抬不能降），但分开存之后，
    # 审计能一眼看出「这级风险是模型说的还是策略判的」（V2.2 §一）。
    hint = data.get("risk_hint", data.get("risk"))
    risk_hint = hint if hint in ("safe", "caution", "dangerous") else None

    return Action(
        type=action_type,
        target=target,
        element_id=element_id,
        value=value,
        reason=reason,
        risk_hint=ActionRisk(risk_hint) if risk_hint else None,
        goal_evidence=_parse_goal_evidence(data.get("goal_evidence")),
    )


def _parse_goal_evidence(raw: Any) -> dict[str, str]:
    """解析模型对「目标已达成」的可核验声明（V2.2 §四）。

    只接受白名单键——模型多写的字段不参与核验，避免它用一堆没人看的键
    把「有证据」这件事伪装出来。
    """
    if not isinstance(raw, dict):
        return {}
    allowed = {"package", "activity", "text", "resource_id"}
    return {
        str(key): str(value)
        for key, value in raw.items()
        if key in allowed and value not in (None, "")
    }


def _parse_decision(data: dict[str, Any], *, prompt_version: str = "") -> Decision:
    """把 VLM 的 JSON 解析成 Decision（动作 + 当前步骤是否达成 + prompt 版本）。"""
    action = _parse_action(data)
    return Decision(
        action=action,
        step_done=bool(data.get("step_done")),
        thought=str(data.get("thought") or action.reason or ""),
        prompt_version=prompt_version,
    )


def verify_transition(
    pre_screenshot_path: str | Path,
    post_screenshot_path: str | Path,
    instruction: str,
    action: dict[str, Any],
) -> VerifyResult:
    """比较执行前后截图，返回严格的 `VerifyResult`。

    解析不出合法取值时抛 `VlmVerifyError`——**绝不**默认当成功。
    空对象、乱码、未知枚举都会走这条路，由 verifier 按「证据不足」处置。
    """
    pre_b64 = _encode_image(pre_screenshot_path)
    post_b64 = _encode_image(post_screenshot_path)
    prompt = (
        "你正在评估一次 Android 设备操作是否有效。\n"
        f"任务：{instruction}\n"
        f"执行动作：{action}\n\n"
        "请比较两张截图，判断操作是否让页面进入预期状态。"
        "返回 JSON：{\"result\": \"ok|error|done\", \"reason\": \"简短原因\"}"
    )
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/png;base64,{pre_b64}", "detail": _image_detail("verify")},
                },
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/png;base64,{post_b64}", "detail": _image_detail("verify")},
                },
            ],
        }
    ]

    try:
        content = _call_vlm(messages, schema=_VERIFY_JSON_SCHEMA)["content"]
        data = _extract_json(content)
    except (VlmError, json.JSONDecodeError, KeyError) as exc:
        raise VlmVerifyError(f"无法解析 VLM 验证结果: {exc}") from exc

    raw = data.get("result")
    if raw is None:
        raise VlmVerifyError(f"VLM 未返回 result 字段（原文：{data!r}）")
    try:
        return VerifyResult(str(raw).strip().lower())
    except ValueError as exc:
        raise VlmVerifyError(f"VLM 返回未知验证结论：{raw!r}") from exc


RELATION_PROMPT = """你在判断用户新说的话与\"正在执行的任务\"是什么关系。

正在执行的任务：{current}
用户新说：{new}

关系只能从下面五个里选一个：
- subtask：新指令是当前任务的一部分或前置步骤（例如「先帮我查一下酒店」）
- super_task：新指令改变了当前任务的目标，需要重做
- unrelated：与当前任务无关，是另一件事
- duplicate：与当前任务重复，没必要再做一遍
- interrupt：需要立刻打断当前任务，优先做这件

仅返回 JSON，不要解释：
{{"relation": "subtask", "confidence": 0.0, "reason": "简短理由"}}
"""


def classify_relation(instruction: str, current_instruction: str) -> TaskRelationResult:
    """让 LLM 判断新指令与当前任务的关系（Classifier 的第三层信号）。

    纯文本调用、不需要截图，成本远低于决策与验证，可以放心在每次注入时调用。
    """
    from models.task_relation import TaskRelation, TaskRelationResult

    prompt = RELATION_PROMPT.format(current=current_instruction or "（当前没有正在执行的任务）", new=instruction)
    try:
        content = _call_vlm(
            [{"role": "user", "content": prompt}], schema=_RELATION_JSON_SCHEMA
        )["content"]
        data = _extract_json(content)
    except (VlmError, json.JSONDecodeError) as exc:
        raise VlmError(f"关系判定失败: {exc}") from exc

    raw_relation = str(data.get("relation", "")).strip().lower()
    try:
        relation = TaskRelation(raw_relation)
    except ValueError:
        return TaskRelationResult(reason=f"LLM 返回了未知关系：{raw_relation!r}")

    try:
        confidence = float(data.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.5

    return TaskRelationResult(
        relation=relation,
        confidence=max(0.0, min(1.0, confidence)),
        reason=str(data.get("reason") or ""),
    )
