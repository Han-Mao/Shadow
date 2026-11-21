"""`storage.database`：事务收尾的两条硬约束。

这两条都不是「代码写得难看」，而是**只在故障时才暴露**的坑——正常路径永远不会
经过它们，所以只能靠构造失败来测。
"""
from __future__ import annotations

import sqlite3

import pytest

from storage.database import Database


class _FlakyConnection:
    """包一层，按需让 COMMIT / ROLLBACK 失败。"""

    def __init__(self, inner: sqlite3.Connection) -> None:
        self._inner = inner
        self.fail_commit = False
        self.fail_rollback = False

    def execute(self, sql, *args, **kwargs):
        tag = sql.strip().upper() if isinstance(sql, str) else ""
        if self.fail_commit and tag.startswith("COMMIT"):
            raise RuntimeError("COMMIT 失败（模拟磁盘满 / BUSY 超时）")
        if self.fail_rollback and tag.startswith("ROLLBACK"):
            raise RuntimeError("ROLLBACK 也失败（连接已不可用）")
        return self._inner.execute(sql, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _db_with_flaky_conn(tmp_path) -> tuple[Database, sqlite3.Connection, _FlakyConnection]:
    db = Database(tmp_path / "shadow.db")
    real = db.conn
    flaky = _FlakyConnection(real)
    db.conn = flaky  # type: ignore[assignment]
    db.execute("CREATE TABLE t (a INTEGER)")
    return db, real, flaky


def test_commit_failure_rolls_back_so_the_connection_survives(tmp_path):
    """COMMIT 失败后必须回滚，否则**这个连接之后再也开不了事务**。

    不处理的后果比「这次写失败」严重得多：SQLite 的 COMMIT 失败不会替你回滚，
    事务仍然开着；而 `_depth` 已经是 0，对象看起来一切正常。于是下一次
    `BEGIN IMMEDIATE` 直接抛 `cannot start a transaction within a transaction`，
    从此这个进程里的**所有**任务写入、事件、检查点全部失败，直到重启。
    报错信息里完全看不出根因是「之前有一次 COMMIT 失败」。

    能触发 COMMIT 失败的现实条件：磁盘满、`busy_timeout` 到点、WAL checkpoint 失败。
    """
    db, real, flaky = _db_with_flaky_conn(tmp_path)

    flaky.fail_commit = True
    with pytest.raises(RuntimeError, match="COMMIT 失败"):
        with db.transaction() as tx:
            tx.execute("INSERT INTO t VALUES (1)")

    assert real.in_transaction is False, "COMMIT 失败后必须回滚，不能把事务留在打开状态"
    assert db._depth == 0

    # 连接仍然可用：再开事务不报嵌套错误，而且之前那次写入确实没有留下。
    flaky.fail_commit = False
    with db.transaction() as tx:
        tx.execute("INSERT INTO t VALUES (2)")

    rows = [r["a"] for r in db.query("SELECT a FROM t ORDER BY a")]
    assert rows == [2], "失败那次事务的写入必须被丢弃，成功那次必须落下"


def test_rollback_failure_does_not_mask_the_original_exception(tmp_path):
    """回滚本身失败时，暴露出去的必须是**原始**异常。

    旧写法在 except 里直接 `conn.execute("ROLLBACK")`：回滚再失败，抛出去的就变成
    `cannot rollback - no transaction is active` 之类的次生异常，真正的根因（约束冲突、
    磁盘满…）被替换掉。排查时看到的永远是错的那个——比多一层包装更糟，因为它指错方向。
    """
    db, _real, flaky = _db_with_flaky_conn(tmp_path)

    flaky.fail_rollback = True
    with pytest.raises(ValueError, match="业务代码炸了"):
        with db.transaction() as tx:
            tx.execute("INSERT INTO t VALUES (1)")
            raise ValueError("业务代码炸了")

    # 回滚失败不该让 _depth 卡在中间
    assert db._depth == 0
