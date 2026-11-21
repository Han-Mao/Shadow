"""TaskStore：损坏任务的隔离、记账与留痕（V2.4 §十）。

审核的原话是「不能让『数据损坏』表现成『不存在』」——这两种故障的处置完全不同，
所以在存储层就把它们分开：坏记录移出在用集合、原始内容留成证据文件、id 记进
`corrupt_ids`、事件流里留一条 `TASK_CORRUPTED`。

━━━ V4 §二 之后的形态变化 ━━━

改造前任务存成 `<存储目录>/tasks/<id>.json`，所以「造损坏」就是往那个目录写一个坏
JSON 文件。V4 §二 把权威存储换成 SQLite 之后，那个目录只在**构造 TaskStore 时**被
当作遗留数据一次性导入——「先建 store 再写 json 文件」的老写法什么都测不到，
于是这组用例整体失绿。

**要测的契约一个字都没变**，变的只是「坏数据出现在哪」：现在它是一条 payload 列
不合法的行。所以注入方式改成直接写表——这也正是这个场景要模拟的东西
（进程崩溃 / 老版本升级留下的坏行），绕过正常写入路径是**刻意**的。
"""
from __future__ import annotations

from models.task import Task
from storage import EventLog, TaskStore
from storage.event_log import TASK_CORRUPTED

BROKEN_JSON = '{ "instruction": 这不是合法 json'


def _inject_corrupt(store: TaskStore, task_id: str, payload: str = BROKEN_JSON) -> None:
    """直接往 `tasks` 表塞一条坏 payload（绕过 `save()`）。

    为什么必须绕：`save()` 只写得出合法 payload，而这组用例要验证的正是
    「读到**不合法**的 payload 时会不会静默当成不存在」。造不出坏数据就测不了。
    """
    store._db.execute(
        "INSERT INTO tasks (task_id, revision, status, created_at, payload) "
        "VALUES (?, ?, ?, ?, ?)",
        (task_id, 1, "pending", "2026-01-01T00:00:00", payload),
    )


def test_corrupt_task_is_quarantined_and_recorded(tmp_path):
    """坏记录要被隔离成证据文件，而且这条 id 必须仍然「看得见」。"""
    root = tmp_path / "tasks"
    store = TaskStore(root)
    _inject_corrupt(store, "t-corrupt")

    assert store.load("t-corrupt") is None
    assert store.is_corrupt("t-corrupt")
    assert "t-corrupt" in store.corrupt_ids()
    assert (root / "quarantine" / "t-corrupt.corrupt.json").exists(), "损坏内容要留在隔离区"
    # 原断言是「原文件必须被移走，否则下次 list_all 还会把它当正常条目读一遍」。
    # SQLite 之后的等价断言是「坏行已从在用集合删掉」——语义相同：
    # 它不会再被当成一个正常任务读出来。
    assert "t-corrupt" not in store.keys(), "坏行必须被删除，否则每次都会撞同一个坏数据"


def test_corrupt_task_emits_event(tmp_path):
    """隔离的同时要在事件流留一条可追溯的事实。

    否则「这条任务去哪了」没人答得上——隔离本身只是把数据挪走，不是解释。
    """
    root = tmp_path / "tasks"
    events = EventLog(tmp_path / "events")
    store = TaskStore(root, event_log=events)
    _inject_corrupt(store, "t-corrupt")

    store.load("t-corrupt")

    assert TASK_CORRUPTED in events.kinds("t-corrupt")
    record = next(e for e in events.read("t-corrupt") if e.kind == TASK_CORRUPTED)
    assert record.data["moved"] is True
    assert "quarantine" in record.data["quarantined_to"]
    assert record.data["reason"], "原因必须落进事件里，否则事后只能重新猜"


def test_corrupt_task_disappears_from_list_all_but_stays_traceable(tmp_path):
    """list_all 里看不到它（反序列化不出来），但 corrupt_ids 必须留着它。"""
    root = tmp_path / "tasks"
    store = TaskStore(root)
    good = Task(instruction="正常的任务")
    store.save(good)
    _inject_corrupt(store, "t-corrupt")

    listed = store.list_all()

    assert [t.id for t in listed] == [good.id]
    assert store.corrupt_ids() == {"t-corrupt"}


def test_quarantine_works_without_event_log(tmp_path):
    """没接事件日志时也要照常隔离——留痕是增益，不是隔离的前提。"""
    root = tmp_path / "tasks"
    store = TaskStore(root)
    _inject_corrupt(store, "t-corrupt")

    assert store.load("t-corrupt") is None
    assert store.is_corrupt("t-corrupt")
    assert (root / "quarantine" / "t-corrupt.corrupt.json").exists()


def test_schema_drift_is_treated_as_corruption(tmp_path):
    """JSON 合法但结构对不上（老版本写下的字段）同样算损坏，不能悄悄消失。"""
    root = tmp_path / "tasks"
    store = TaskStore(root)
    # 合法 JSON，但缺 instruction 等必填字段 → pydantic 校验失败
    _inject_corrupt(store, "t-drift", payload='{"id": "t-drift", "unknown_field": 1}')

    assert store.load("t-drift") is None
    assert store.is_corrupt("t-drift")
