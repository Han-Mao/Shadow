"""截图保留策略：过期截图要被清掉，正在用的那张绝不能被清掉。

这一组守的是**隐私**而不是功能：截图是整屏内容（聊天、验证码、余额），原来永不删除，
备份/借机/拷 artifacts 都会带出去。清理写错的两种代价不对称——

  · 删多了 → `verifier` / VLM 拿到不存在的文件，任务当场失败（看得见）
  · 删少了 → 悄悄留在盘上，没人发现（看不见）

所以两条约束都要钉：**过期要删**，且**最新几张必须留着**。
"""
from __future__ import annotations

import os
import time

from device import screenshot
from fakes import FakeDevice


def _make_shot(directory, name: str, age_seconds: float):
    path = directory / name
    path.write_bytes(b"PNG")
    stamp = time.time() - age_seconds
    os.utime(path, (stamp, stamp))
    return path


def test_expired_shots_are_removed(tmp_path):
    """超过 TTL 的截图要被删掉——这是「不留存」的核心。"""
    old = _make_shot(tmp_path, "step_001.png", age_seconds=3600)
    fresh = _make_shot(tmp_path, "step_002.png", age_seconds=5)

    removed = screenshot.purge_expired(
        tmp_path, ttl_minutes=10, keep_newest=0, keep=False
    )

    assert removed == 1
    assert not old.exists(), "一小时前的截图必须被清掉"
    assert fresh.exists(), "刚写的截图必须留着"


def test_newest_shots_survive_even_when_all_are_expired(tmp_path):
    """全部过期时，最新 N 张仍要保留。

    这是双保险：如果只按时间判断，系统时钟跳变（或 TTL 被配成极小值）就会把
    `verifier` 正要用的那一张删掉，而现场报的是 `FileNotFoundError`——
    离「截图太多」这个真实原因隔了十万八千里。
    """
    for i in range(8):
        _make_shot(tmp_path, f"step_{i:03d}.png", age_seconds=7200 + i)

    removed = screenshot.purge_expired(
        tmp_path, ttl_minutes=10, keep_newest=3, keep=False
    )

    remaining = sorted(p.name for p in tmp_path.glob("*.png"))
    assert removed == 5
    assert len(remaining) == 3, f"应保留最新 3 张，实际 {remaining}"
    # 年龄越大 mtime 越早，所以「最新」是 age 最小的那几个
    assert remaining == ["step_000.png", "step_001.png", "step_002.png"]


def test_keep_switch_disables_purge_entirely(tmp_path, monkeypatch):
    """排障时 `SHADOW_KEEP_SCREENSHOTS=1` 要能整体关掉清理。"""
    monkeypatch.setenv("SHADOW_KEEP_SCREENSHOTS", "1")
    old = _make_shot(tmp_path, "step_001.png", age_seconds=86400)

    removed = screenshot.purge_expired(tmp_path, ttl_minutes=10, keep_newest=0)

    assert removed == 0
    assert old.exists()
    assert screenshot.keep_screenshots() is True


def test_missing_directory_is_not_an_error(tmp_path):
    """目录不存在（还没采过图）不能抛异常——清理是旁路。"""
    assert screenshot.purge_expired(tmp_path / "nope", keep_newest=0, keep=False) == 0


def test_zero_ttl_means_disabled(tmp_path):
    """TTL=0 视为关闭，而不是「删光」——配错时的安全侧。"""
    old = _make_shot(tmp_path, "step_001.png", age_seconds=3600)
    assert screenshot.purge_expired(tmp_path, ttl_minutes=0, keep=False) == 0
    assert old.exists()


def test_capture_triggers_purge(tmp_path, monkeypatch):
    """采集是必经之路：一次 capture 就该把旧图带走。

    把清理挂在 `capture` 里（而不是任务终态）是因为终态出口有四个
    （`_finish` / `_fail` / `_degrade` / 取消暂停），漏一个就漏一批；
    而崩溃残留没有终态，挂在采集上才能兜住。

    这里把 `SHOT_KEEP_NEWEST` 调成 1：默认值是 6，而本用例目录里只有两张图，
    6 张的保护会让「一张都不删」——那样测的就不是清理逻辑了。
    """
    monkeypatch.setattr(screenshot, "SHOT_KEEP_NEWEST", 1)
    stale = _make_shot(tmp_path, "step_000.png", age_seconds=3600)

    screenshot.capture(FakeDevice(), tmp_path, name="step_001.png")

    assert not stale.exists(), "capture 之后旧图应当已被清掉"
    assert (tmp_path / "step_001.png").exists(), "本次采集的图当然要在"
