"""TaskScheduler：排队、优先级、暂停/取消、抢占与恢复。"""
from __future__ import annotations

import threading
import time

import pytest

from agent.runtime import AgentRuntime, RunOutcome
from agent.scheduler import TaskScheduler
from device.pool import DevicePool
from device.session import DeviceSession
from fakes import FakeDevice
from models.exceptions import (
    ConcurrentModificationError,
    DeviceUnavailableError,
    PersistenceError,
)
from models.task import PAUSED_BY_PREEMPTION, PAUSED_BY_USER, Task, TaskPriority, TaskStatus
from storage import EventLog, TaskStore


class DoneRuntime:
    """立刻完成任务，并记录执行顺序。"""

    def __init__(self, expected: int = 1) -> None:
        self.order: list[str] = []
        self.done_event = threading.Event()
        self._expected = expected
        self._lock = threading.Lock()

    def run(self, task: Task) -> RunOutcome:
        with self._lock:
            self.order.append(task.id)
            if self._expected > 0 and len(self.order) >= self._expected:
                self.done_event.set()
        return RunOutcome.DONE


class ControlledRuntime:
    """A 会挂在安全点上直到被请求让出；B 立刻完成；A 恢复后立刻完成。

    用来验证 V2 最核心的那条路径：A 被抢占 → B 执行 → A 恢复。
    """

    def __init__(self, session: DeviceSession) -> None:
        self._session = session
        self.order: list[str] = []
        self.a_started = threading.Event()
        self.finished = threading.Event()
        self._a_runs = 0
        self._lock = threading.Lock()

    def run(self, task: Task) -> RunOutcome:
        with self._lock:
            self.order.append(task.id)
            is_b = "B" in task.instruction
            if is_b:
                return RunOutcome.DONE
            self._a_runs += 1
            run_index = self._a_runs

        if run_index == 1:
            self.a_started.set()
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                if self._session.should_yield(task.id):
                    return RunOutcome.SUSPENDED
                time.sleep(0.01)
            return RunOutcome.DONE

        # A 恢复后的第二次执行
        self.finished.set()
        return RunOutcome.DONE


class CancelAwareRuntime:
    def __init__(self) -> None:
        self.started = threading.Event()
        self.exited = threading.Event()

    def run(self, task: Task) -> RunOutcome:
        self.started.set()
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            # 真实 runtime 的安全点看的是 **CANCEL_REQUESTED** 而不是 CANCELLED
            # （`AgentRuntime.safe_point` 第一/第二条：终态 → 取消请求）。
            # V2.5 §七 之后 `scheduler.cancel()` 对运行中的任务只落 CANCEL_REQUESTED，
            # 「已停下」由 runtime 退出后经 `_handle_outcome` 落定——这个假实现必须
            # 跟着这个契约走，否则它永远等不到 CANCELLED，测试就卡在 4 秒超时上。
            if task.status in (TaskStatus.CANCEL_REQUESTED, TaskStatus.CANCELLED):
                self.exited.set()
                return RunOutcome.CANCELLED
            time.sleep(0.01)
        return RunOutcome.FAILED


class ConfirmationRuntime:
    def __init__(self) -> None:
        self.runs = 0
        self.first_run = threading.Event()
        self._lock = threading.Lock()

    def run(self, task: Task) -> RunOutcome:
        with self._lock:
            self.runs += 1
            self.first_run.set()
        return RunOutcome.AWAITING_CONFIRMATION


class PreemptionRuntime:
    """可脚本化的抢占场景 runtime。

    A 第一次运行会挂在安全点上，直到被请求让出设备；
    B 的行为由 `b_outcome` 决定——给出结果就直接返回，给 `None` 则挂着等被取消。
    """

    def __init__(self, session: DeviceSession, *, b_outcome: RunOutcome | None = RunOutcome.DONE) -> None:
        self._session = session
        self._b_outcome = b_outcome
        self.order: list[str] = []
        self.a_started = threading.Event()
        self.a_resumed = threading.Event()
        self.b_started = threading.Event()
        self._a_runs = 0
        self._lock = threading.Lock()

    def run(self, task: Task) -> RunOutcome:
        with self._lock:
            self.order.append(task.id)
            is_a = task.instruction.startswith("A")
            if is_a:
                self._a_runs += 1
                a_run = self._a_runs
            else:
                self.b_started.set()

        if not is_a:
            if self._b_outcome is not None:
                return self._b_outcome
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                # 同上：取消请求先落 CANCEL_REQUESTED，由 runtime 在安全点退成 CANCELLED
                if task.status in (TaskStatus.CANCEL_REQUESTED, TaskStatus.CANCELLED):
                    return RunOutcome.CANCELLED
                time.sleep(0.01)
            return RunOutcome.DONE

        if a_run == 1:
            self.a_started.set()
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                if self._session.should_yield(task.id):
                    return RunOutcome.SUSPENDED
                time.sleep(0.01)
            return RunOutcome.DONE

        self.a_resumed.set()
        return RunOutcome.DONE


def make_scheduler(runtime, session: DeviceSession, *, event_log=None) -> TaskScheduler:
    return TaskScheduler(runtime, session, idle_poll_seconds=0.01, event_log=event_log)


# ---------------------------------------------------------------- 基本调度


def test_submit_executes_task():
    session = DeviceSession(FakeDevice())
    runtime = DoneRuntime(expected=1)
    scheduler = make_scheduler(runtime, session)
    task = Task(instruction="打开设置")

    scheduler.submit(task)
    scheduler.start()
    try:
        assert runtime.done_event.wait(2.0)
    finally:
        scheduler.stop()

    assert runtime.order == [task.id]
    assert task.status is TaskStatus.DONE
    assert session.owner is None


def test_priority_decides_who_runs_first():
    session = DeviceSession(FakeDevice())
    runtime = DoneRuntime(expected=2)
    scheduler = make_scheduler(runtime, session)

    low = Task(instruction="低优先级", priority=TaskPriority.LOW)
    high = Task(instruction="高优先级", priority=TaskPriority.HIGH)
    scheduler.submit(low)
    scheduler.submit(high)

    scheduler.start()
    try:
        assert runtime.done_event.wait(2.0)
    finally:
        scheduler.stop()

    assert runtime.order == [high.id, low.id]


def test_scheduler_snapshot_shape():
    session = DeviceSession(FakeDevice())
    scheduler = make_scheduler(DoneRuntime(), session)
    task = Task(instruction="x")
    scheduler.submit(task, allow_preempt=False)

    snap = scheduler.snapshot()
    assert task.id in snap["ready"]
    assert snap["running"] is None
    assert "device" in snap and snap["device"]["busy"] is False


# ---------------------------------------------------------------- 暂停 / 恢复 / 取消


def test_pause_and_resume_queued_task():
    session = DeviceSession(FakeDevice())
    scheduler = make_scheduler(DoneRuntime(), session)
    task = Task(instruction="x")
    scheduler.submit(task, allow_preempt=False)

    assert scheduler.pause(task.id)
    assert task.status is TaskStatus.PAUSED
    assert scheduler.snapshot()["paused"] == [task.id]

    assert scheduler.resume(task.id)
    assert task.status is TaskStatus.QUEUED
    assert task.id in scheduler.snapshot()["ready"]


def test_cannot_resume_task_that_disallows_it():
    session = DeviceSession(FakeDevice())
    scheduler = make_scheduler(DoneRuntime(), session)
    task = Task(instruction="x", resumable=False)
    scheduler.submit(task, allow_preempt=False)
    scheduler.pause(task.id)

    assert not scheduler.resume(task.id)
    assert task.status is TaskStatus.PAUSED


def test_cancel_queued_task_removes_it():
    session = DeviceSession(FakeDevice())
    scheduler = make_scheduler(DoneRuntime(), session)
    task = Task(instruction="x")
    scheduler.submit(task, allow_preempt=False)

    assert scheduler.cancel(task.id)
    assert task.status is TaskStatus.CANCELLED
    assert task.id not in scheduler.snapshot()["ready"]


def test_cancel_running_task_lets_runtime_exit_cleanly():
    """强杀线程不可能在「动作执行到一半」安全停下，只能打标记让 runtime 自己退。"""
    session = DeviceSession(FakeDevice())
    runtime = CancelAwareRuntime()
    scheduler = make_scheduler(runtime, session)
    task = Task(instruction="x")

    scheduler.submit(task)
    scheduler.start()
    try:
        assert runtime.started.wait(2.0)
        assert scheduler.cancel(task.id)
        assert runtime.exited.wait(2.0)
    finally:
        scheduler.stop()

    assert task.status is TaskStatus.CANCELLED


def test_cancel_finished_task_is_rejected():
    session = DeviceSession(FakeDevice())
    scheduler = make_scheduler(DoneRuntime(), session)
    task = Task(instruction="x", status=TaskStatus.DONE)
    assert not scheduler.cancel(task.id)


# ---------------------------------------------------------------- 抢占与恢复


def test_preemption_then_resume():
    """V2 的核心路径：A 跑到一半被 B 抢占，B 完成后 A 自动恢复。"""
    session = DeviceSession(FakeDevice())
    runtime = ControlledRuntime(session)
    scheduler = make_scheduler(runtime, session)

    task_a = Task(instruction="A 逛淘宝", priority=TaskPriority.NORMAL)
    scheduler.submit(task_a, allow_preempt=False)
    scheduler.start()

    try:
        assert runtime.a_started.wait(2.0), "A 应该先跑起来"

        task_b = Task(instruction="B 发微信", priority=TaskPriority.HIGH)
        scheduler.submit(task_b)

        # B 是 HIGH，A 是 NORMAL → A 让出设备，B 执行，然后 A 恢复
        assert runtime.finished.wait(4.0), "A 应该在 B 完成后被恢复"
    finally:
        scheduler.stop()

    assert runtime.order == [task_a.id, task_b.id, task_a.id]
    assert task_a.status is TaskStatus.DONE
    assert task_b.status is TaskStatus.DONE


def test_preemption_latency_is_measured_and_exposed(tmp_path):
    """抢占延迟可观测（V2.1 §十四）。

    刻意**不是**硬性上限：单条 ADB 命令在飞行中无法安全掐断，
    强行杀掉 adb 子进程会留下半截设备状态，比多等一会儿更糟。
    所以这里做的是「度量 + 超阈值告警」——让「高优任务被长命令堵住」能被看见，
    而不是假装它不存在。真正的有界延迟要靠命令级超时。
    """
    session = DeviceSession(FakeDevice())
    runtime = ControlledRuntime(session)
    event_log = EventLog(tmp_path / "events")
    scheduler = make_scheduler(runtime, session, event_log=event_log)

    task_a = Task(instruction="A 逛淘宝", priority=TaskPriority.NORMAL)
    scheduler.submit(task_a, allow_preempt=False)
    scheduler.start()
    try:
        assert runtime.a_started.wait(2.0), "A 应该先跑起来"
        scheduler.submit(Task(instruction="B 发微信", priority=TaskPriority.HIGH))
        assert runtime.finished.wait(4.0), "A 应该在 B 完成后被恢复"
    finally:
        scheduler.stop()

    assert "preempt_requested" in event_log.kinds(task_a.id), "抢占请求必须留痕"
    latency = scheduler.snapshot()["last_preemption_latency_seconds"]
    assert latency is not None, "真正挂起后必须结算出延迟"
    assert latency >= 0


def test_user_pause_is_not_counted_as_preemption_latency(tmp_path):
    """用户暂停也会让任务挂起，但它不是抢占，不该污染抢占延迟指标。"""
    scheduler = TaskScheduler(
        DoneRuntime(), DeviceSession(FakeDevice()), event_log=EventLog(tmp_path / "events")
    )
    assert scheduler.snapshot()["last_preemption_latency_seconds"] is None

    scheduler._preempt_request_at["t"] = time.monotonic() - 0.5
    scheduler._record_preemption_latency("t")
    measured = scheduler.snapshot()["last_preemption_latency_seconds"]
    assert measured is not None and measured >= 0.4

    # 另一个任务没记录过「请求让出」时刻 → 这次挂起不是抢占引起的，不应覆盖指标
    scheduler._record_preemption_latency("another-task")
    assert scheduler.snapshot()["last_preemption_latency_seconds"] == measured


def test_high_priority_does_not_preempt_uninterruptible_task():
    session = DeviceSession(FakeDevice())
    runtime = ControlledRuntime(session)
    scheduler = make_scheduler(runtime, session)

    task_a = Task(instruction="A 逛淘宝", priority=TaskPriority.LOW, interruptible=False)
    scheduler.submit(task_a, allow_preempt=False)

    task_b = Task(instruction="B 发微信", priority=TaskPriority.CRITICAL)
    scheduler.submit(task_b)

    # A 正在跑之前 B 就提交了，此时没有 running，抢占不触发；但要确认提交没坏
    assert task_b.status is TaskStatus.QUEUED
    assert task_a.status is TaskStatus.QUEUED


def test_lower_priority_task_does_not_preempt():
    session = DeviceSession(FakeDevice())
    scheduler = make_scheduler(DoneRuntime(), session)
    running = Task(instruction="A", priority=TaskPriority.HIGH, status=TaskStatus.RUNNING)
    scheduler._running = running  # noqa: SLF001 - 直接摆好场景，避免线程时序不确定

    newcomer = Task(instruction="B", priority=TaskPriority.LOW)
    scheduler.submit(newcomer)

    assert not session.should_yield(running.id)


def test_preempt_returns_false_without_running_task():
    session = DeviceSession(FakeDevice())
    scheduler = make_scheduler(DoneRuntime(), session)
    assert not scheduler.preempt("nobody")


# ---------------------------------------------------------------- 等待人工确认


def test_awaiting_confirmation_task_is_not_requeued():
    """等确认的任务若被重新入队，worker 会立刻取出重跑，再次撞上同一个危险动作 → 死循环。"""
    session = DeviceSession(FakeDevice())
    runtime = ConfirmationRuntime()
    scheduler = make_scheduler(runtime, session)
    task = Task(instruction="点发送")

    scheduler.submit(task)
    scheduler.start()
    try:
        assert runtime.first_run.wait(2.0)
        time.sleep(0.3)  # 给 worker 充分机会去犯「重跑」这个错
    finally:
        scheduler.stop()

    assert runtime.runs == 1
    assert task.status is TaskStatus.WAITING
    snap = scheduler.snapshot()
    assert task.id not in snap["ready"]
    assert task.id not in snap["suspended"]
    assert task.id not in snap["completed"]


# ---------------------------------------------------------------- 设备占用


def test_task_waits_until_device_is_free():
    session = DeviceSession(FakeDevice())
    runtime = DoneRuntime(expected=1)
    scheduler = make_scheduler(runtime, session)

    # 模拟单步调试端点临时占用设备
    session.acquire("__manual__")

    task = Task(instruction="x")
    scheduler.submit(task)
    scheduler.start()
    try:
        time.sleep(0.2)
        assert runtime.order == [], "设备被占用时不该执行"

        session.release("__manual__")
        assert runtime.done_event.wait(2.0)
    finally:
        scheduler.stop()

    assert runtime.order == [task.id]


def test_worker_survives_runtime_crash():
    """单个任务把 runtime 搞崩，不能连带把 worker 线程一起带走。"""

    class ExplodingRuntime:
        def __init__(self) -> None:
            self.calls = 0

        def run(self, task: Task) -> RunOutcome:
            self.calls += 1
            if "会炸" in task.instruction:
                raise RuntimeError("runtime 炸了")
            return RunOutcome.DONE

    session = DeviceSession(FakeDevice())
    runtime = ExplodingRuntime()
    scheduler = make_scheduler(runtime, session)

    first = Task(instruction="会炸")
    second = Task(instruction="不该受影响")
    scheduler.submit(first)
    scheduler.start()
    try:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and first.status is not TaskStatus.FAILED:
            time.sleep(0.02)
        assert first.status is TaskStatus.FAILED

        scheduler.submit(second)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and second.status is not TaskStatus.DONE:
            time.sleep(0.02)
        assert second.status is TaskStatus.DONE, "worker 必须还活着"
    finally:
        scheduler.stop()


# ---------------------------------------------------------------- 组合式中断场景


def test_a_resumes_after_b_fails():
    """A → B 失败 → A：B 挂掉不能把被抢占的 A 一起带走。"""
    session = DeviceSession(FakeDevice())
    runtime = PreemptionRuntime(session, b_outcome=RunOutcome.FAILED)
    scheduler = make_scheduler(runtime, session)

    task_a = Task(instruction="A 逛淘宝", priority=TaskPriority.NORMAL)
    scheduler.submit(task_a, allow_preempt=False)
    scheduler.start()
    try:
        assert runtime.a_started.wait(2.0), "A 应该先跑起来"

        task_b = Task(instruction="B 发微信", priority=TaskPriority.HIGH)
        scheduler.submit(task_b)

        assert runtime.a_resumed.wait(4.0), "B 失败后 A 必须被恢复"
    finally:
        scheduler.stop()

    assert runtime.order == [task_a.id, task_b.id, task_a.id]
    assert task_b.status is TaskStatus.FAILED
    assert task_a.status is TaskStatus.DONE


def test_a_resumes_after_b_cancelled():
    """A → B 被取消 → A：取消抢占者之后，被抢占的任务不能跟着一起卡住。"""
    session = DeviceSession(FakeDevice())
    runtime = PreemptionRuntime(session, b_outcome=None)  # B 挂着，等被取消
    scheduler = make_scheduler(runtime, session)

    task_a = Task(instruction="A 逛淘宝", priority=TaskPriority.NORMAL)
    scheduler.submit(task_a, allow_preempt=False)
    scheduler.start()
    try:
        assert runtime.a_started.wait(2.0)

        task_b = Task(instruction="B 发微信", priority=TaskPriority.HIGH)
        scheduler.submit(task_b)
        assert runtime.b_started.wait(2.0), "B 应该抢占成功并开始执行"

        assert scheduler.cancel(task_b.id)
        assert runtime.a_resumed.wait(4.0), "B 被取消后 A 必须被恢复"
    finally:
        scheduler.stop()

    assert task_b.status is TaskStatus.CANCELLED
    assert task_a.status is TaskStatus.DONE


# ---------------------------------------------------------------- 启动恢复（服务重启）


def make_persistent(tmp_path, runtime, *, session=None) -> TaskScheduler:
    return TaskScheduler(
        runtime,
        session or DeviceSession(FakeDevice()),
        task_store=TaskStore(tmp_path / "tasks"),
        idle_poll_seconds=0.01,
    )


def test_recover_requeues_queued_task(tmp_path):
    """服务重启后，磁盘上排队的任务必须被重新投递，否则永远没人执行。"""
    store = TaskStore(tmp_path / "tasks")
    first = TaskScheduler(DoneRuntime(), DeviceSession(FakeDevice()), task_store=store)

    task = Task(instruction="重启前提交的任务")
    first.submit(task, allow_preempt=False)  # 只入队，不给它跑的机会
    first.stop()

    runtime = DoneRuntime(expected=1)
    second = TaskScheduler(
        runtime, DeviceSession(FakeDevice()), task_store=store, idle_poll_seconds=0.01
    )
    restored = second.recover()
    assert restored["queued"] == 1

    second.start()
    try:
        assert runtime.done_event.wait(2.0)
    finally:
        second.stop()

    assert runtime.order == [task.id]


def test_recover_requeues_task_that_was_running(tmp_path):
    """进程被杀时正在执行的任务：重启后要接着跑，而不是永久停在 running。"""
    store = TaskStore(tmp_path / "tasks")
    task = Task(instruction="跑到一半被杀")
    task.mark(TaskStatus.RUNNING)
    store.save(task)

    runtime = DoneRuntime(expected=1)
    scheduler = TaskScheduler(
        runtime, DeviceSession(FakeDevice()), task_store=store, idle_poll_seconds=0.01
    )
    assert scheduler.recover()["queued"] == 1

    scheduler.start()
    try:
        assert runtime.done_event.wait(2.0)
    finally:
        scheduler.stop()

    assert runtime.order == [task.id]
    assert store.load(task.id).status is TaskStatus.DONE


def test_recover_keeps_user_paused_task_paused(tmp_path):
    """用户显式暂停的任务，重启后不该被擅自恢复。"""
    store = TaskStore(tmp_path / "tasks")
    first = TaskScheduler(DoneRuntime(), DeviceSession(FakeDevice()), task_store=store)

    task = Task(instruction="用户暂停的任务")
    first.submit(task, allow_preempt=False)
    assert first.pause(task.id)
    first.stop()

    scheduler = TaskScheduler(DoneRuntime(), DeviceSession(FakeDevice()), task_store=store)
    restored = scheduler.recover()

    # `cancelled` 是 V2.5 §七 新增的恢复归类：重启前收到的取消请求要在恢复时
    # 直接落定，不能回到队列。断言整个 dict 是为了「多出一个归类」也能被看见，
    # 所以这里补上它、而不是把断言放宽成子集。
    assert restored == {
        "queued": 0,
        "resuming": 0,
        "paused": 1,
        "device_unavailable": 0,
        "cancelled": 0,
    }
    assert scheduler.snapshot()["paused"] == [task.id]


def test_recover_resumes_preempted_task(tmp_path):
    """被抢占挂起只是「临时让位」，重启后必须自动回到执行队列。"""
    store = TaskStore(tmp_path / "tasks")
    task = Task(instruction="被抢占的任务")
    task.mark(TaskStatus.PAUSED, paused_reason=PAUSED_BY_PREEMPTION)
    store.save(task)

    runtime = DoneRuntime(expected=1)
    scheduler = TaskScheduler(
        runtime, DeviceSession(FakeDevice()), task_store=store, idle_poll_seconds=0.01
    )
    assert scheduler.recover()["resuming"] == 1

    scheduler.start()
    try:
        assert runtime.done_event.wait(2.0)
    finally:
        scheduler.stop()

    assert runtime.order == [task.id]


def test_recover_is_idempotent(tmp_path):
    """start() 内部会调 recover()，重复调用不能把同一个任务投递两次。"""
    store = TaskStore(tmp_path / "tasks")
    task = Task(instruction="任务")
    task.mark(TaskStatus.QUEUED)
    store.save(task)

    scheduler = TaskScheduler(DoneRuntime(), DeviceSession(FakeDevice()), task_store=store)
    assert scheduler.recover()["queued"] == 1
    assert scheduler.recover()["queued"] == 0
    assert len(scheduler.snapshot()["ready"]) == 1


def test_recover_ignores_finished_tasks(tmp_path):
    store = TaskStore(tmp_path / "tasks")
    for status in (TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.CANCELLED):
        task = Task(instruction=f"已结束-{status.value}", status=status)
        store.save(task)

    scheduler = TaskScheduler(DoneRuntime(), DeviceSession(FakeDevice()), task_store=store)
    assert scheduler.recover() == {
        "queued": 0,
        "resuming": 0,
        "paused": 0,
        "device_unavailable": 0,
        "cancelled": 0,
    }
    assert scheduler.snapshot()["ready"] == []


def test_recover_without_store_is_noop():
    """没接持久化层时（单机脚本、部分测试）recover 应当安全返回。"""
    scheduler = TaskScheduler(DoneRuntime(), DeviceSession(FakeDevice()))
    assert scheduler.recover() == {}
    assert scheduler.snapshot()["ready"] == []


def test_restart_after_preemption_end_to_end(tmp_path):
    """A → B → 重启 → A：被抢占挂起后进程退出，重启要把 A 拉回来跑完。"""
    store = TaskStore(tmp_path / "tasks")

    # 磁盘上留下的状态 = 「A 被 B 抢占挂起的那一刻进程被杀」
    task_a = Task(instruction="A 逛淘宝")
    task_a.set_plan(["打开淘宝", "搜索运动鞋"])
    task_a.mark(TaskStatus.PAUSED, paused_reason=PAUSED_BY_PREEMPTION)
    store.save(task_a)

    runtime = DoneRuntime(expected=1)
    scheduler = TaskScheduler(
        runtime, DeviceSession(FakeDevice()), task_store=store, idle_poll_seconds=0.01
    )
    restored = scheduler.recover()
    scheduler.start()
    try:
        assert runtime.done_event.wait(3.0), "重启后 A 必须被拉回执行"
    finally:
        scheduler.stop()

    assert restored["resuming"] == 1
    assert runtime.order == [task_a.id]
    assert store.load(task_a.id).status is TaskStatus.DONE


def test_pause_reason_is_recorded_and_cleared(tmp_path):
    """paused_reason 决定重启后的去留，必须如实记录、切走时清空。"""
    session = DeviceSession(FakeDevice())
    scheduler = make_scheduler(DoneRuntime(), session)
    task = Task(instruction="x")
    scheduler.submit(task, allow_preempt=False)

    assert task.paused_reason is None
    scheduler.pause(task.id)
    assert task.paused_reason == PAUSED_BY_USER

    scheduler.resume(task.id)
    assert task.paused_reason is None
    assert task.status is TaskStatus.QUEUED


def test_recover_requeues_waiting_task_and_drops_approval(tmp_path):
    """Scenario 11：在等人工确认时重启 → 任务重新入队，但**不保留**那次审批。

    沿用旧审批等于替用户做决定：那次确认只在当时的页面上下文里成立，
    重启后页面可能早就变了，必须重新确认一次，比沿用旧结论安全。
    """
    store = TaskStore(tmp_path / "tasks")
    task = Task(instruction="去付款")
    task.mark(TaskStatus.WAITING)
    store.save(task)

    scheduler = TaskScheduler(DoneRuntime(), DeviceSession(FakeDevice()), task_store=store)
    assert scheduler.recover()["queued"] == 1, "等待确认的任务必须重新入队，不能卡在 WAITING 没人管"

    reloaded = store.load(task.id)
    assert reloaded.status is TaskStatus.QUEUED

    # 审批只活在内存里（RuntimeState 不落盘）：
    # 新建一个 runtime 等价于进程重启，此时不该还认得旧的确认
    fresh = AgentRuntime(DeviceSession(FakeDevice()), artifact_dir=tmp_path)
    assert fresh.pending_confirmation(task.id) is None
    assert fresh.confirm(task.id, approved=True) is False, "重启后不该还认旧审批"


# ---------------------------------------------------------------- 多设备（§十三）


class ConcurrencyProbe:
    """记录「同时有几个任务在跑」，用来证明多设备是真的并行而不是轮流跑。"""

    def __init__(self, expected: int = 2, hold: float = 0.1) -> None:
        self.peak = 0
        self.order: list[str] = []
        self.overlap = threading.Event()
        self._active = 0
        self._expected = expected
        self._hold = hold
        self._lock = threading.Lock()

    def run(self, task: Task) -> RunOutcome:
        with self._lock:
            self._active += 1
            self.peak = max(self.peak, self._active)
            self.order.append(task.id)
            if self._active >= self._expected:
                self.overlap.set()
        # 故意占住一会儿：只有另一条车道的 worker 真在并发执行，peak 才会到 2
        time.sleep(self._hold)
        with self._lock:
            self._active -= 1
        return RunOutcome.DONE


def two_devices() -> DevicePool:
    return DevicePool(
        [DeviceSession(FakeDevice(), serial="emu-1"), DeviceSession(FakeDevice(), serial="emu-2")]
    )


def test_two_devices_run_different_tasks_in_parallel():
    """两台设备各跑一个任务，**同时**在跑——这是多设备唯一真正的价值。"""
    pool = two_devices()
    runtime = ConcurrencyProbe(expected=2)
    scheduler = TaskScheduler(runtime, pool, idle_poll_seconds=0.01)

    task_a = Task(instruction="A", device_serial="emu-1")
    task_b = Task(instruction="B", device_serial="emu-2")
    scheduler.submit(task_a, allow_preempt=False)
    scheduler.submit(task_b, allow_preempt=False)
    scheduler.start()
    try:
        assert runtime.overlap.wait(3.0), "两个任务应该同时在跑"
    finally:
        scheduler.stop()

    assert runtime.peak == 2, f"峰值并发应为 2，实际 {runtime.peak}（说明没并行）"
    assert task_a.status is TaskStatus.DONE
    assert task_b.status is TaskStatus.DONE
    assert scheduler.lanes() == ["emu-1", "emu-2"]


def test_unbound_task_gets_bound_to_a_device():
    """未绑定设备的任务由调度器派发，并在派发时就**固定**下来。

    绑定必须发生在入队时而不是执行时——否则任务可能今天在这台、明天在那台跑，
    页面上下文完全对不上。
    """
    scheduler = TaskScheduler(DoneRuntime(), two_devices(), idle_poll_seconds=0.01)
    task = Task(instruction="随便跑")

    assert task.device_serial is None
    scheduler.submit(task, allow_preempt=False)

    assert task.device_serial in {"emu-1", "emu-2"}
    assert task.id in scheduler.snapshot()["devices"][task.device_serial]["ready"]


def test_unbound_tasks_are_spread_across_devices():
    """一批未绑定任务不该全挤在同一台设备上排队。"""
    scheduler = TaskScheduler(DoneRuntime(), two_devices(), idle_poll_seconds=0.01)
    tasks = [Task(instruction=f"任务 {i}") for i in range(4)]
    for task in tasks:
        scheduler.submit(task, allow_preempt=False)

    used = {task.device_serial for task in tasks}
    assert used == {"emu-1", "emu-2"}, "两台设备都要被用上"


def test_task_bound_to_one_device_does_not_leak_to_another():
    scheduler = TaskScheduler(DoneRuntime(), two_devices(), idle_poll_seconds=0.01)
    task = Task(instruction="只在 emu-2 上跑", device_serial="emu-2")
    scheduler.submit(task, allow_preempt=False)

    devices = scheduler.snapshot()["devices"]
    assert task.id in devices["emu-2"]["ready"]
    assert task.id not in devices["emu-1"]["ready"]


def test_task_bound_to_a_missing_device_waits_for_it_on_recover(tmp_path):
    """V2.3：绑定的设备不在池里时不再静默改派，而是进入 device_unavailable 等待原设备。"""
    store = TaskStore(tmp_path / "tasks")
    task = Task(instruction="原本绑在 emu-9", device_serial="emu-9")
    task.mark(TaskStatus.QUEUED)
    store.save(task)

    scheduler = TaskScheduler(DoneRuntime(), two_devices(), task_store=store)
    restored = scheduler.recover()
    assert restored["queued"] == 0
    assert restored["device_unavailable"] == 1

    reloaded = store.load(task.id)
    assert reloaded.status is TaskStatus.DEVICE_UNAVAILABLE
    assert reloaded.device_serial == "emu-9"
    assert task.id in scheduler.snapshot()["device_unavailable"]


def test_snapshot_exposes_per_device_state():
    scheduler = TaskScheduler(DoneRuntime(), two_devices(), idle_poll_seconds=0.01)
    task = Task(instruction="A", device_serial="emu-1")
    scheduler.submit(task, allow_preempt=False)

    snap = scheduler.snapshot()

    assert set(snap["devices"]) == {"emu-1", "emu-2"}
    assert snap["devices"]["emu-1"]["serial"] == "emu-1"
    # 兼容字段：单设备时平铺，多设备时给第一台
    assert snap["device"]["serial"] == "emu-1"


def test_pause_and_cancel_work_on_multi_device_lanes():
    """暂停/取消要能在正确的那条车道上生效，不能只动第一台。"""
    scheduler = TaskScheduler(DoneRuntime(), two_devices(), idle_poll_seconds=0.01)
    task = Task(instruction="B", device_serial="emu-2")
    scheduler.submit(task, allow_preempt=False)

    assert scheduler.pause(task.id) is True
    assert task.status is TaskStatus.PAUSED
    assert task.id not in scheduler.snapshot()["devices"]["emu-2"]["ready"]

    assert scheduler.resume(task.id) is True
    assert task.id in scheduler.snapshot()["devices"]["emu-2"]["ready"]

    assert scheduler.cancel(task.id) is True
    assert task.status is TaskStatus.CANCELLED
    assert task.id not in scheduler.snapshot()["devices"]["emu-2"]["ready"]


def test_preemption_is_confined_to_the_task_own_device():
    """抢占只影响该任务所在设备的运行任务，不能把别的设备的任务也打断。"""
    pool = two_devices()
    scheduler = TaskScheduler(DoneRuntime(), pool, idle_poll_seconds=0.01)

    # 摆好场景：两台设备各有一个低优先级任务在跑
    on_one = Task(instruction="低优", priority=TaskPriority.LOW, status=TaskStatus.RUNNING)
    on_two = Task(instruction="低优", priority=TaskPriority.LOW, status=TaskStatus.RUNNING)
    pool.require("emu-1").acquire(on_one.id)
    pool.require("emu-2").acquire(on_two.id)
    with scheduler._cond:  # noqa: SLF001 - 直接摆好场景，避免线程时序不确定
        scheduler._lanes["emu-1"].running = on_one
        scheduler._lanes["emu-2"].running = on_two

    newcomer = Task(instruction="高优", priority=TaskPriority.HIGH, device_serial="emu-1")
    scheduler.submit(newcomer)

    assert pool.require("emu-1").should_yield(on_one.id), "emu-1 上的低优任务应让出"
    assert not pool.require("emu-2").should_yield(on_two.id), "emu-2 不该被牵连"


def test_pool_must_not_be_empty():
    """一台设备都没有时应当直接报错，而不是让任务静默地永远拿不到设备。"""
    with pytest.raises(ValueError, match="设备"):
        TaskScheduler(DoneRuntime(), DevicePool())


# ---------------------------------------------------------------- V2.3 故障注入


class BrokenTaskStore:
    """关键持久化失败替身：save 永远抛 IOError。"""

    def __init__(self, wrapped: TaskStore) -> None:
        self._wrapped = wrapped

    def save(self, task: Task, *, expected_revision: int | None = None) -> None:
        # 如实模拟真实签名（V2.4 起 TaskStore.save 多了 CAS 参数）：
        # 替身偷懒不收 keyword 的话，主代码一加参数就会 TypeError
        raise IOError("磁盘已满")

    def load(self, task_id: str) -> Task | None:
        return self._wrapped.load(task_id)

    def list_all(self) -> list[Task]:
        return self._wrapped.list_all()

    def list_active(self) -> list[Task]:
        return self._wrapped.list_active()

    def delete(self, task_id: str) -> None:
        self._wrapped.delete(task_id)


def test_persistence_failure_during_submit_degrades_task(tmp_path):
    """V2.3：submit 时关键持久化失败，任务必须被降级而不是继续产生副作用。"""
    real_store = TaskStore(tmp_path / "tasks")
    broken_store = BrokenTaskStore(real_store)
    scheduler = TaskScheduler(DoneRuntime(), DeviceSession(FakeDevice()), task_store=broken_store)
    task = Task(instruction="会持久化失败")

    scheduler.submit(task, allow_preempt=False)

    assert task.status is TaskStatus.DEGRADED
    assert task.id not in scheduler.snapshot()["ready"]
    assert task.id in scheduler.snapshot()["completed"]


def test_persistence_failure_during_cancel_degrades_task(tmp_path):
    """V2.3：cancel 时持久化失败也要降级，避免状态不一致。"""
    real_store = TaskStore(tmp_path / "tasks")
    broken_store = BrokenTaskStore(real_store)
    scheduler = TaskScheduler(DoneRuntime(), DeviceSession(FakeDevice()), task_store=broken_store)
    task = Task(instruction="x")
    scheduler.submit(task, allow_preempt=False)

    # 现在把 store 换成坏的
    scheduler._task_store = broken_store  # noqa: SLF001
    assert scheduler.cancel(task.id) is False
    assert task.status is TaskStatus.DEGRADED


def test_device_unavailable_on_submit(tmp_path):
    """V2.3：提交时就绑定到不在池中的设备，任务进入 device_unavailable。"""
    scheduler = TaskScheduler(DoneRuntime(), DeviceSession(FakeDevice()), task_store=TaskStore(tmp_path / "tasks"))
    task = Task(instruction="设备不在池里", device_serial="missing-device")

    scheduler.submit(task, allow_preempt=False)

    assert task.status is TaskStatus.DEVICE_UNAVAILABLE
    assert task.device_serial == "missing-device"
    assert task.id in scheduler.snapshot()["device_unavailable"]


# ---------------------------------------------------------------- V2.4 并发与失败语义


class ExplodingRuntime:
    """按需抛指定异常，用来验证 worker 兜底的分流（V2.4 §七）。"""

    def __init__(self, exc: Exception) -> None:
        self._exc = exc
        self.called = threading.Event()

    def run(self, task: Task) -> RunOutcome:
        self.called.set()
        raise self._exc


def _wait_for_status(task: Task, status: TaskStatus, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if task.status is status:
            return True
        time.sleep(0.01)
    return task.status is status


def test_task_store_rejects_stale_revision(tmp_path):
    """V2.4 §二：带期望 revision 的写入遇到并发写入必须失败，而不是覆盖。

    这是「已 DONE 的任务被 inject 改写」的根因防护：Runtime 落盘之后，
    TaskManager 手里那份就已经过期了，它的改写必须被拒。
    """
    store = TaskStore(tmp_path / "tasks")
    task = Task(instruction="原始目标")
    store.save(task)  # revision 0 -> 1
    stale = store.load(task.id)
    assert stale is not None

    # 模拟 Runtime 的并发写入：任务刚被执行完
    live = store.load(task.id)
    assert live is not None
    live.mark(TaskStatus.DONE, source="runtime")
    store.save(live)  # revision 1 -> 2

    with pytest.raises(ConcurrentModificationError):
        store.save(stale, expected_revision=stale.revision)

    reloaded = store.load(task.id)
    assert reloaded is not None
    assert reloaded.status is TaskStatus.DONE, "过期写入不能覆盖磁盘上的终态"
    assert reloaded.instruction == "原始目标", "过期写入也不能改写目标"


def test_revision_advances_on_every_save(tmp_path):
    """revision 是「写入序号」，每次落盘都要前进——否则 CAS 永远比不出新旧。"""
    store = TaskStore(tmp_path / "tasks")
    task = Task(instruction="x")
    store.save(task)
    first = store.load(task.id).revision
    store.save(task)
    second = store.load(task.id).revision

    assert second == first + 1


def test_worker_maps_persistence_error_to_degraded(tmp_path):
    """V2.4 §七：worker 兜底不能把持久化失败压成 FAILED。

    旧实现是 `except Exception: mark(FAILED)`——于是「状态落不了盘」与
    「任务做不下去」被合成一个状态。但前者本该停在 DEGRADED：继续跑的话，
    崩溃恢复后会带着过期状态重复产生副作用。
    """
    store = TaskStore(tmp_path / "tasks")
    runtime = ExplodingRuntime(PersistenceError("x", "磁盘已满"))
    session = DeviceSession(FakeDevice())
    scheduler = TaskScheduler(runtime, session, task_store=store, idle_poll_seconds=0.01)
    task = Task(instruction="持久化会炸")
    scheduler.submit(task, allow_preempt=False)

    scheduler.start()
    try:
        assert runtime.called.wait(2.0)
        assert _wait_for_status(task, TaskStatus.DEGRADED)
    finally:
        scheduler.stop()

    assert task.status is TaskStatus.DEGRADED


def test_worker_maps_device_unavailable_to_waiting(tmp_path):
    """V2.4 §七：设备掉线也不是「任务失败」——原设备回来它要能接着做。"""
    store = TaskStore(tmp_path / "tasks")
    runtime = ExplodingRuntime(DeviceUnavailableError("x", "emu-9"))
    session = DeviceSession(FakeDevice())
    scheduler = TaskScheduler(runtime, session, task_store=store, idle_poll_seconds=0.01)
    task = Task(instruction="设备半路掉线")
    scheduler.submit(task, allow_preempt=False)

    scheduler.start()
    try:
        assert runtime.called.wait(2.0)
        assert _wait_for_status(task, TaskStatus.DEVICE_UNAVAILABLE)
    finally:
        scheduler.stop()

    assert task.status is TaskStatus.DEVICE_UNAVAILABLE
    assert task.id in scheduler.snapshot()["device_unavailable"]
