"""截图采集：落盘到 artifacts 目录并返回路径。

走端口 `screenshot(path)`（与 `screenshot_bytes()` 同一来源）：
ADB 后端是 `exec-out screencap`，Android 后端是 MediaProjection。

## 截图的生命周期（隐私）

这里的 PNG 是**整屏截图**——里面有聊天记录、验证码、银行余额、账号昵称。
原来它们落在 `artifacts/shots/` 里**永不删除**：跑得越久堆得越多，而备份上云、
借手机给别人、拷贝 artifacts 排障，都会把它们一起带出去。这类泄露不出现在日志里，
也不会有任何告警，只有「事后想起来」时才可怕。

所以截图是**短期工作副本**，不是资产：

- 每采集一次顺手清一次过期文件（`purge_expired`），默认只留 10 分钟内的；
- 无论多旧，**至少保留最新 6 张**（双保险：时间判断错了也不至于删掉正在用的）；
- `SHADOW_KEEP_SCREENSHOTS=1` 可整体关掉清理（排障时用，用完记得关回去）。

清理放在采集这一层、而不是挂在任务终态上，是因为终态出口有四个
（`_finish` / `_fail` / `_degrade` / 取消暂停），漏一个就漏一批；而采集是必经之路，
崩溃残留在下次采集时也会被清掉。

`GET /tasks/{id}/shots/{n}` 对「文件已删除」本来就返回 404（见 `api/server.py`），
所以这里不必让调用方感知——图被清掉是**正常状态**，不是错误。
"""
from __future__ import annotations

import logging
import os
import time
from datetime import datetime
from pathlib import Path

from .controller import DeviceController

logger = logging.getLogger(__name__)

# 保留多久（分钟）。默认 10 分钟：远大于单步耗时（秒级），所以正在跑的任务
# 需要的图一定还在；而跑完/崩溃留下的图自然过期。
SHOT_TTL_MINUTES = float(os.getenv("SHADOW_SHOT_TTL_MINUTES", "10"))
# 无论多旧都至少留这么多张——防止时钟跳变或 TTL 配得过小把在用的图删掉。
SHOT_KEEP_NEWEST = int(os.getenv("SHADOW_SHOT_KEEP", "6"))


def _truthy(raw: str | None) -> bool:
    return (raw or "").strip().lower() not in ("", "0", "false", "no", "off")


def keep_screenshots() -> bool:
    """是否关闭清理（排障用）。每次现读环境变量，方便同进程内临时打开。"""
    return _truthy(os.getenv("SHADOW_KEEP_SCREENSHOTS"))


def capture(
    controller: DeviceController, artifact_dir: str | Path, name: str | None = None
) -> Path:
    artifact_dir = Path(artifact_dir)
    artifact_dir.mkdir(parents=True, exist_ok=True)
    filename = name or f"shot_{datetime.now():%Y%m%d_%H%M%S_%f}.png"
    path = controller.screenshot(artifact_dir / filename)
    # 采集完顺手清理：这里是必经之路，比挂在四个终态出口上更不容易漏。
    purge_expired(artifact_dir)
    return path


def purge_expired(
    artifact_dir: str | Path,
    *,
    ttl_minutes: float | None = None,
    keep_newest: int | None = None,
    keep: bool | None = None,
    now: float | None = None,
) -> int:
    """删掉过期的截图，返回删除数量。**永不抛异常**——清理失败不能影响采集。

    两个条件必须同时满足才删：超过 TTL，**且**不是最新的 `keep_newest` 张。
    只用时间判断的话，一旦系统时钟跳变（或用户把 TTL 配成 0）就可能删掉
    `verifier` 正要用的那一张，而那种失败的现场是 `FileNotFoundError`，
    离「截图太多」这个真实原因隔了十万八千里。
    """
    if keep is None:
        keep = keep_screenshots()
    if keep:
        return 0

    ttl = SHOT_TTL_MINUTES if ttl_minutes is None else ttl_minutes
    newest = SHOT_KEEP_NEWEST if keep_newest is None else keep_newest
    if ttl <= 0:
        return 0

    directory = Path(artifact_dir)
    if not directory.is_dir():
        return 0

    try:
        candidates = sorted(
            (p for p in directory.glob("*.png") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError as exc:  # 目录被删/权限变了：当作没有可清理的东西
        logger.debug("扫描截图目录失败（%s）：%s", directory, exc)
        return 0

    cutoff = (now if now is not None else time.time()) - ttl * 60
    removed = 0
    for path in candidates[max(newest, 0):]:
        try:
            if path.stat().st_mtime >= cutoff:
                continue
            path.unlink()
            removed += 1
        except OSError as exc:  # 单张删不掉不影响其它，最坏是多留一会儿
            logger.debug("删除过期截图失败（%s）：%s", path, exc)
    if removed:
        logger.info("已清理 %d 张过期截图（目录 %s）", removed, directory)
    return removed
