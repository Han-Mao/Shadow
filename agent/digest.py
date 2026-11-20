"""上下文压缩：把「这一趟已经走过什么」压成有界的一小段（借鉴 AgentScope 2.0 的 auto compaction）。

━━━ 要解决的问题 ━━━

决策 prompt 原本只带「最近 5 步」的记录。第 6 步之后模型就忘了自己干过什么，
而更糟的是：`state.failed_strategies`（**已经失败过的做法**）从来没有进过决策
prompt，只在 Re-plan 时出现。于是常规决策会一次次重试同一条走不通的路，
直到撞上死循环检测才被迫换策略——那已经是白白浪费三次动作之后了。

━━━ 为什么是「有界摘要」而不是「累积会话」 ━━━

真正的会话（append-only messages + prefix cache）能省 token，但它引入三件麻烦事：
会话状态要随 Checkpoint 落盘、崩溃恢复要重建它、多设备多线程要隔离它。
而它最值钱的那一项收益（prefix cache）在 Shadow 里**现在拿不到**：
每一步的观察都不同，prompt 每步都在重渲染，本来就没有稳定前缀可缓存。

所以这里选「每步重新生成一份有界摘要」：纯函数、无状态、不用改 Checkpoint，
崩溃恢复路径完全不受影响。代价是放弃 prefix cache——等真的把
「system + 任务 + 计划」固定成一段稳定前缀、且能有真实 API 环境量出命中率时，
再谈那一层。在那之前先拿确定性的收益：**长任务不丢上下文 + 失败做法不再重蹈**。

━━━ 为什么不用模型做摘要 ━━━

用 LLM 压缩会多一次调用、多一个失败模式（摘要调用挂了任务怎么办），
而我们的「历史」本来就是结构化的（步骤状态、页面、失败策略），
确定性渲染就能把它压实。**能算出来的东西不要问模型。**
"""
from __future__ import annotations

MAX_PAGES = 8
"""最多列出几个走过的页面。再多也只是噪声——真正有用的是「我来过哪几个 App/页面」。"""

MAX_FAILED = 5
"""最多列出几条失败过的做法。取最近几条：早期的失败要么已绕开，要么已被计划吸收。"""

_PAGE_SEPARATOR = " → "


def _pages_from(observations) -> list[str]:
    """从轨迹里抽出「走过的页面」序列（去重、保序，同一页连续出现只留一次）。"""
    pages: list[str] = []
    for observation in observations or ():
        package = getattr(observation, "package", "") or ""
        activity = getattr(observation, "activity", "") or ""
        if not package and not activity:
            continue
        # 用 `包名/Activity` 而不是只留包名：一个 App 里「商品详情」和「购物车」
        # 是两个完全不同的位置，混成一个包名就丢掉了「我走到哪了」这层信息。
        page = f"{package}/{activity}".strip("/")
        if not pages or pages[-1] != page:
            pages.append(page)
    return pages


def _dedupe(items: list[str], limit: int) -> list[str]:
    """去重保序并截断到最近 `limit` 条。"""
    seen: set[str] = set()
    unique: list[str] = []
    for item in items:
        text = (item or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        unique.append(text)
    return unique[-limit:]


def build_digest(task, state, *, observations=None) -> str:
    """生成「进度摘要」的一段文字。空内容返回空串（调用方据此不占篇幅）。

    刻意**只读结构化事实**，不调模型、不碰设备——它要在每一次决策前被调用，
    必须便宜且可预测。
    """
    lines: list[str] = []

    # ---- 进度：模型最需要知道「离完成还有多远」----
    progress = ""
    try:
        progress = task.plan_progress()
    except Exception:  # noqa: BLE001 — 摘要永远不该成为故障源
        progress = ""
    steps_done = getattr(state, "execution_step", 0)
    head = f"已执行 {steps_done} 个动作"
    if progress:
        head += f"，计划进度 {progress}"
    active = ""
    try:
        active = task.active_step_id or ""
    except Exception:  # noqa: BLE001
        active = ""
    if active:
        head += f"，当前步骤 {active}"
    lines.append(head)

    # ---- 预算：让模型知道自己还有多少余地，别把动作浪费在试探上 ----
    try:
        budget = task.budget
        lines.append(
            f"预算已用：观察 {getattr(state, 'observation_count', 0)}/{budget.max_observations}"
            f"，模型调用 {getattr(state, 'model_call_count', 0)}/{budget.max_model_calls}"
            f"，动作 {steps_done}/{budget.max_action_steps}"
        )
    except Exception:  # noqa: BLE001 — 老任务对象可能没有 budget
        pass

    # ---- 走过的页面 ----
    pages = _pages_from(observations)
    if pages:
        shown = pages[-MAX_PAGES:]
        prefix = "…" if len(pages) > MAX_PAGES else ""
        lines.append(f"走过的页面：{prefix}{_PAGE_SEPARATOR.join(shown)}")

    # ---- 失败过的做法（这一节以前只出现在 Re-plan 里，是本次改造的主要收益）----
    failed = _dedupe(list(getattr(state, "failed_strategies", []) or []), MAX_FAILED)
    if failed:
        lines.append("已经失败过的做法（**不要重复**）：\n" + "\n".join(f"- {item}" for item in failed))

    return "\n".join(lines)


__all__ = ["MAX_FAILED", "MAX_PAGES", "build_digest"]
