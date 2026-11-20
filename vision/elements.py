"""UI 树里的「可点击元素编号」——Set-of-Mark 的文本版。

━━━ 为什么需要它 ━━━

决策 prompt 里的候选列表一直是 `1. 拼多多 [723,284]` 这种带序号的样子，但**序号
从来没被用上**：模型只能回填坐标，或者自己描述一个元素名，而描述只有在恰好是
UI 文本的子串时才匹配得上（`parser._text_score`）。

2026-09-16 / 09-17 / 09-18 三次真机失败都出在这条链上：模型写「拼多多应用图标」，
执行层报「未在 UI 树中找到可点击元素」，而那句错误指向了完全无关的方向。
当时在 prompt 里加的对策是「**不要**自己编描述，直接抄坐标」——那是**用 prompt 补
工具设计的缺陷**，它让模型少了一条能力，而不是让它更准。

序号是**可核验的定位**：编号由我们生成，模型只能引用一个已经存在的编号，编不出
一个不存在的元素；服务端拿编号回查同一棵 UI 树就能拿到 bounds 中心，中间不需要
任何猜测。

━━━ 编号口径只在这里实现一次 ━━━

`vlm`（把列表渲染给模型看）与 `grounding`（按编号回查坐标）**必须用同一张编号表**，
否则模型看到的 7 号和我们理解的 7 号不是同一个元素——那比不给编号更糟，因为错误会
静默发生：点下去有反应，只是点错了地方。

━━━ 排序与截断的道理 ━━━

先滤掉屏幕外的、再按视觉顺序（先 y 后 x）排：

`find_clickable` 返回的是**深度优先树序**，而 launcher 会把别的页面的图标预先布局在
负坐标处——它们同样 `clickable="true"`，但根本不在屏幕上。2026-09-16 那次，真正可见的
「设置」（Dock 栏）在树序里排第 83 位，屏幕外的元素占满了名额，模型压根没看到它。

`max_nodes = 40` 是量出来的：桌面那棵树里可点击 85 个、筛掉屏幕外仍有 40+ 个，
「设置」在视觉序里排第 31 位——名额给 30 正好把它切掉，40 才稳。
"""
from __future__ import annotations

from . import parser

MAX_NODES = 40
"""渲染给模型的最大元素数。同时也是编号的上界——**改它等于换来一套编号**，
所以它只有一个来源，`vlm` 与 `grounding` 都从这里取默认值。"""


def on_screen(node: parser.UiNode) -> bool:
    """节点是否真的在当前屏幕上。

    两类要排除：launcher 预布局在负坐标的离屏图标，以及 bounds 解析失败降级出的
    零矩形（见 `parser._parse_bounds`）。它们都不该占用 prompt 的名额。
    """
    x1, y1, x2, y2 = node.bounds
    if x2 <= 0 or y2 <= 0:
        return False
    return not (x1 == 0 and y1 == 0 and x2 == 0 and y2 == 0)


def numbered_nodes(ui_tree: str | None, max_nodes: int = MAX_NODES) -> list[parser.UiNode]:
    """按编号顺序返回可点击节点（**第 1 个对应编号 1**）。

    解析失败返回空列表而不是抛异常：调用方（渲染）拿到空列表就不放元素列表，
    （回查）拿到空列表就报「没有可用的 UI 树」。让 HTML/XML 的坏数据穿透成异常，
    会把一次「这屏读不出来」变成整个任务的失败。
    """
    if not ui_tree:
        return []
    try:
        root = parser.parse(ui_tree)
        visible = [node for node in parser.find_clickable(root) if on_screen(node)]
    except Exception:  # noqa: BLE001 — 坏树只意味着「这一屏看不见元素」
        return []
    visible.sort(key=lambda node: (node.center[1], node.center[0]))
    return visible[:max_nodes]


def node_label(node: parser.UiNode) -> str:
    """渲染用的短标签。与 `parser.node_label` 的区别：那个用于文本匹配（没有就返回空串），
    这个用于展示（实在什么都没有就退回类名，好让模型至少看到「这里有个控件」）。"""
    return node.text or node.content_desc or node.resource_id or node.class_name


def render_lines(nodes: list[parser.UiNode]) -> str:
    """渲染成 `1. 拼多多 [723,284]` 形式，一行一个。

    行首序号就是 `element_id`；方括号里的坐标是给「模型想给坐标」时抄的兜底。
    两者都给，是因为不同模型偏好不同——但 prompt 会明确要求**优先用序号**：
    坐标依赖视觉估算，序号是精确回查。
    """
    lines = []
    for position, node in enumerate(nodes, 1):
        x, y = node.center
        lines.append(f"{position}. {node_label(node)} [{x},{y}]")
    return "\n".join(lines)


__all__ = ["MAX_NODES", "node_label", "numbered_nodes", "on_screen", "render_lines"]
