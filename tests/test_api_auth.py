"""API 访问控制、设备级权限、人工确认令牌与请求审计（V2.2 §九）。

审核的判断：

> API 提供的东西非常敏感（`/actions`、`/tasks`、`confirm`、`inject` 都能直接
> 影响真实手机）。现在虽然监听 localhost，但只要改成 0.0.0.0 / Docker /
> 反向代理，它就会立即变成高风险入口。尤其是 `/confirm`：
> 不能仅靠知道 task_id 就确认危险动作。

设计上刻意保住「本地开发零配置」：没配令牌 = 不鉴权（其余 300 多个用例照常跑）；
一旦配了令牌，则鉴权、只读、设备范围、确认令牌四层同时生效。
"""
from __future__ import annotations

import pytest

from api import auth

TOKEN = "s3cret-operator-token"
READONLY = "view-only-token"


# ---------------------------------------------------------------- 纯函数部分


def test_loopback_is_recognized():
    for host in ("127.0.0.1", "localhost", "::1"):
        assert auth.loopback_only(host)
    assert not auth.loopback_only("0.0.0.0")


def test_bare_bind_is_refused_without_token(monkeypatch):
    """非回环绑定 + 没有令牌 → 拒绝启动。这是防「图省事改个 HOST 就裸奔上线」的兜底。"""
    monkeypatch.delenv("SHADOW_API_TOKEN", raising=False)
    monkeypatch.delenv("SHADOW_API_READONLY_TOKEN", raising=False)

    refusal = auth.bare_bind_refused("0.0.0.0")

    assert refusal is not None
    assert "SHADOW_API_TOKEN" in refusal
    assert auth.bare_bind_refused("127.0.0.1") is None, "本机使用不该被拦"


def test_bare_bind_allowed_when_token_configured(monkeypatch):
    monkeypatch.setenv("SHADOW_API_TOKEN", TOKEN)

    assert auth.bare_bind_refused("0.0.0.0") is None


def test_token_extraction_accepts_both_forms():
    assert auth.extract_token("Bearer abc", None) == "abc"
    assert auth.extract_token("bearer abc", None) == "abc"
    assert auth.extract_token(None, "abc") == "abc"
    assert auth.extract_token("abc", None) == "abc"
    assert auth.extract_token(None, None) == ""


def test_authentication(monkeypatch):
    monkeypatch.setenv("SHADOW_API_TOKEN", TOKEN)
    monkeypatch.setenv("SHADOW_API_READONLY_TOKEN", READONLY)

    operator = auth.authenticate(f"Bearer {TOKEN}", None)
    viewer = auth.authenticate(None, READONLY)

    assert operator is not None and not operator.read_only
    assert viewer is not None and viewer.read_only
    assert auth.authenticate("Bearer wrong", None) is None
    assert auth.authenticate(None, None) is None


def test_device_scope(monkeypatch):
    monkeypatch.setenv("SHADOW_API_DEVICE_ALLOW", "emu-1,emu-2")
    principal = auth.Principal(name="op", devices=frozenset({"emu-1", "emu-2"}))

    assert principal.may_use_device("emu-1")
    assert not principal.may_use_device("emu-9")
    # V2.2 §二：None 不等于「哪台都行」，而是「还不知道会是哪台」——
    # 受限令牌下必须为 False，否则「不指定设备」就是绕过设备限制的后门
    assert not principal.may_use_device(None)
    # 真正的「哪台都行」只能由调度器在授权范围内挑
    assert principal.allowed_serials() == frozenset({"emu-1", "emu-2"})
    assert auth.Principal(name="local").allowed_serials() is None, "不限设备时交给调度器"


def test_confirmation_token_is_bound_to_action_principal_and_expiry():
    """令牌绑定「调用方身份 + 任务 + 具体动作 + 任务版本 + 有效期」（V2.2 §五）。"""
    token = auth.issue_confirmation_token("operator-A", "t1", "fp-aaa", 1)

    ok, _ = auth.verify_confirmation_token(token, "operator-A", "t1", "fp-aaa", 1)
    assert ok

    # 换个人来提交：不通过。不绑人的话，令牌就是「谁拿到谁能用」
    assert not auth.verify_confirmation_token(token, "operator-B", "t1", "fp-aaa", 1)[0]
    # 换动作 / 换任务 / 任务被改写：都不通过
    assert not auth.verify_confirmation_token(token, "operator-A", "t1", "fp-bbb", 1)[0]
    assert not auth.verify_confirmation_token(token, "operator-A", "t2", "fp-aaa", 1)[0]
    assert not auth.verify_confirmation_token(token, "operator-A", "t1", "fp-aaa", 2)[0]
    assert not auth.verify_confirmation_token(None, "operator-A", "t1", "fp-aaa", 1)[0]
    assert not auth.verify_confirmation_token("garbage", "operator-A", "t1", "fp-aaa", 1)[0]


def test_confirmation_token_expires():
    """短时效：过期的令牌不再是「长期有效的能力票据」。"""
    issued_at = 1_000_000.0
    token = auth.issue_confirmation_token(
        "operator-A", "t1", "fp-aaa", 1, ttl=60, now=issued_at
    )

    assert auth.verify_confirmation_token(
        token, "operator-A", "t1", "fp-aaa", 1, now=issued_at + 30
    )[0]
    ok, reason = auth.verify_confirmation_token(
        token, "operator-A", "t1", "fp-aaa", 1, now=issued_at + 61
    )
    assert not ok
    assert "过期" in reason


def test_read_permission_denies_other_device_tasks():
    """对象级读权限：受限令牌读不到别人设备上的任务（V2.2 §四）。

    读到 `/tasks/{id}` 就等于拿到了待确认动作的**放行令牌**，所以读取侧
    也必须过设备检查，不能只查「谁能发起操作」。
    """
    principal = auth.Principal(name="op", devices=frozenset({"emu-1"}))

    class _Task:
        def __init__(self, serial):
            self.device_serial = serial

    assert principal.may_access_task(_Task("emu-1"))
    assert not principal.may_access_task(_Task("emu-2"))
    assert not principal.may_access_task(_Task(None)), "未绑定设备的任务在受限令牌下一律拒绝"
    assert auth.Principal(name="local").may_access_task(_Task("emu-9")), "不限设备的令牌看得到全部"


# ---------------------------------------------------------------- 端到端部分


@pytest.fixture
def secured_api(tmp_path, monkeypatch):
    """带令牌的 API 环境（依赖装配与 test_api 一致，只是多了鉴权配置）。"""
    from fastapi.testclient import TestClient

    import agent.runtime as runtime_mod
    from agent.classifier import TaskClassifier
    from agent.execution import ExecutionService
    from agent.runtime import AgentRuntime
    from agent.scheduler import TaskScheduler
    from agent.task_manager import TaskManager
    from api import server
    from device.pool import DevicePool
    from device.session import DeviceSession
    from fakes import FakeDevice
    from models.action import Action, ActionType, Decision
    from models.state import Observation
    from storage import (
        CheckpointStore,
        Database,
        EventLog,
        ExecutionStore,
        TaskStore,
        TrajectoryStore,
    )
    from storage.audit_log import AuditLog

    monkeypatch.setenv("SHADOW_API_TOKEN", TOKEN)
    monkeypatch.setenv("SHADOW_API_READONLY_TOKEN", READONLY)
    monkeypatch.setenv("SHADOW_API_DEVICE_ALLOW", "emu-1")

    session = DeviceSession(FakeDevice(), serial="emu-1")
    pool = DevicePool([session])
    task_store = TaskStore(tmp_path / "tasks")
    checkpoint_store = CheckpointStore(tmp_path / "checkpoints")
    trajectory = TrajectoryStore(root=tmp_path / "trajectories")
    event_log = EventLog(tmp_path / "events")
    audit = AuditLog(tmp_path / "audit")

    # 执行记录必须也指向临时目录（与 test_api / test_api_authz 的夹具保持一致）：
    # `/actions`、`/tap` 走的是**模块级** `execution_service`，漏绑就会把替身设备的
    # 执行记录写进真实的 `artifacts/state/shadow.db`。
    exec_db = Database(tmp_path / "shadow.db")
    execution_store = ExecutionStore(exec_db)
    execution_service = ExecutionService(execution_store, event_log=event_log)

    runtime = AgentRuntime(
        session,
        artifact_dir=tmp_path,
        trajectory=trajectory,
        checkpoints=checkpoint_store,
        task_store=task_store,
        event_log=event_log,
    )
    scheduler = TaskScheduler(
        runtime, session, task_store=task_store, idle_poll_seconds=0.01, event_log=event_log
    )
    manager = TaskManager(
        store=task_store, scheduler=scheduler, classifier=TaskClassifier(), runtime=runtime
    )

    for name, value in (
        ("session", session),
        ("device_pool", pool),
        ("task_store", task_store),
        ("checkpoint_store", checkpoint_store),
        ("trajectory", trajectory),
        ("event_log", event_log),
        ("audit_log", audit),
        ("runtime", runtime),
        ("scheduler", scheduler),
        ("manager", manager),
        ("db", exec_db),
        ("execution_store", execution_store),
        ("execution_service", execution_service),
    ):
        monkeypatch.setattr(server, name, value)

    # 不碰设备：观察与决策都用替身
    monkeypatch.setattr(
        runtime_mod.observer,
        "observe",
        lambda adb, artifact_dir, step, suffix="": Observation(
            step=step,
            screenshot_path=str(tmp_path / f"s{step}.png"),
            package="com.android.settings",
            activity=".Main",
        ),
    )
    monkeypatch.setattr(runtime_mod.planner, "generate_plan", lambda *a, **k: ["一步到位"])
    monkeypatch.setattr(
        runtime_mod.planner,
        "plan_next_action",
        lambda *a, **k: Decision(action=Action(type=ActionType.DONE, reason="完成")),
    )

    client = TestClient(server.app, raise_server_exceptions=False)
    scheduler.start()
    try:
        yield client, server, session, scheduler, manager, runtime, audit, runtime_mod
    finally:
        scheduler.stop()


def _headers(token: str = TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_request_without_token_is_rejected(secured_api):
    client, *_ = secured_api

    resp = client.get("/tasks")

    assert resp.status_code == 401
    assert "未授权" in resp.json()["error"]


def test_request_with_wrong_token_is_rejected(secured_api):
    client, *_ = secured_api

    resp = client.get("/tasks", headers=_headers("not-the-token"))

    assert resp.status_code == 401


def test_valid_token_is_accepted(secured_api):
    client, *_ = secured_api

    resp = client.get("/tasks", headers=_headers())

    assert resp.status_code == 200


def test_readonly_token_cannot_touch_the_device(secured_api):
    """只读令牌能看，不能点——否则「只读」两个字毫无意义。"""
    client, *_ = secured_api

    assert client.get("/tasks", headers=_headers(READONLY)).status_code == 200
    resp = client.post("/tap", json={"x": 1, "y": 2}, headers=_headers(READONLY))

    assert resp.status_code == 403
    assert "只读" in resp.json()["error"]


def test_health_is_public(secured_api):
    """/health 不需要鉴权，但它**只回 `{"ok": true}`**（V3.3 §九）。

    改造前它顺带回 `auth: "token"`，那等于告诉匿名者「这个实例开没开鉴权」，
    也就告诉他值不值得试。现在诊断信息全部搬到 `/health/detail`（需鉴权）——
    探活的是机器，诊断的是运维本人，两者的读者不同。
    """
    client, *_ = secured_api

    resp = client.get("/health")

    assert resp.status_code == 200, "探活不该要求密钥（容器探针/LB 只该问「活着吗」）"
    assert resp.json() == {"ok": True}, "匿名入口不能泄漏部署形态"
    assert "auth" not in resp.json()

    # 诊断信息仍在，只是挪到需要鉴权的地方
    detail = client.get("/health/detail", headers=_headers())
    assert detail.status_code == 200
    assert detail.json()["auth"] == "token"


def test_device_scope_is_enforced(secured_api):
    """令牌只能操作被授权的设备。"""
    client, *_ = secured_api

    ok = client.post("/tasks", json={"instruction": "x", "device_serial": "emu-1"}, headers=_headers())
    denied = client.post("/tasks", json={"instruction": "x", "device_serial": "emu-9"}, headers=_headers())

    assert ok.status_code == 200
    assert denied.status_code == 403
    assert "emu-9" in denied.json()["detail"]


def test_confirm_needs_a_confirmation_token(secured_api, monkeypatch):
    """知道 task_id 不等于有权放行危险动作（审核原话）。"""
    import time

    from models.action import Action, ActionType, Decision

    client, server, session, scheduler, manager, runtime, audit, runtime_mod = secured_api
    monkeypatch.setattr(
        runtime_mod.planner,
        "plan_next_action",
        lambda *a, **k: Decision(
            action=Action(type=ActionType.TAP, value="确认付款", target="确认付款")
        ),
    )

    created = client.post("/tasks", json={"instruction": "付款"}, headers=_headers()).json()
    task_id = created["id"]

    for _ in range(300):
        detail = client.get(f"/tasks/{task_id}", headers=_headers()).json()
        if detail["status"] == "waiting":
            break
        time.sleep(0.02)
    assert detail["status"] == "waiting"
    # V2.7 P1-8：令牌**不随 GET 下发**。GET 响应会进日志、前端状态、代理缓存和
    # 浏览器调试工具，而这是一张「能放行真实危险动作」的凭据。所以 GET 只给元数据
    # 与申请入口，令牌要 POST 显式申请（申请动作本身会进审计）。
    pending = detail["pending_confirmation"]
    assert "token" not in pending, "GET 响应里绝不能出现可直接放行的凭据"
    assert pending["token_endpoint"] == f"/tasks/{task_id}/confirmation-token"

    issued = client.post(pending["token_endpoint"], headers=_headers())
    assert issued.status_code == 200
    token = issued.json()["token"]
    assert token

    no_token = client.post(f"/tasks/{task_id}/confirm", json={"approved": True}, headers=_headers())
    wrong = client.post(
        f"/tasks/{task_id}/confirm", json={"approved": True, "token": "x" * 32}, headers=_headers()
    )
    ok = client.post(
        f"/tasks/{task_id}/confirm", json={"approved": True, "token": token}, headers=_headers()
    )

    assert no_token.status_code == 403
    assert wrong.status_code == 403
    assert ok.status_code == 200


def test_requests_are_audited(secured_api):
    client, server, *_rest = secured_api
    audit = _rest[-2]

    client.get("/tasks", headers=_headers())
    client.get("/tasks")

    records = audit.read()
    assert any(r["path"] == "/tasks" and r["status"] == 200 for r in records)
    assert any(r["path"] == "/tasks" and r["status"] == 401 for r in records), "被拒绝的请求同样要留痕"


# ---------------------------------------------------------------- V2.4 §九：一次性确认令牌


def test_confirmation_token_is_single_use():
    """V2.4 §九：确认令牌是一次性审批，同一张票据不能消费两次。

    旧实现是纯签名令牌（能力票据）：连续 GET 会拿到多张有效票据，任意一张在
    TTL 内都能用。现在令牌带 jti，`/confirm` 走消费式校验，第二次提交被明确拒绝。
    """
    auth.clear_consumed_confirmations()
    token = auth.issue_confirmation_token("operator-A", "t1", "fp-aaa", 1)

    ok, reason = auth.consume_confirmation_token(token, "operator-A", "t1", "fp-aaa", 1)
    assert ok, reason

    again, reason_again = auth.consume_confirmation_token(token, "operator-A", "t1", "fp-aaa", 1)
    assert not again
    assert "已被使用" in reason_again, "重复提交必须明确说明票据已被消费"


def test_confirmation_token_carries_jti_and_precheck_is_idempotent():
    """令牌格式为 `<expires>.<jti>.<sig>`；未消费前预检（verify）是幂等的。"""
    auth.clear_consumed_confirmations()
    token = auth.issue_confirmation_token("operator-A", "t1", "fp-aaa", 1)

    assert len(token.split(".")) == 3, "三段式：过期时间 + jti + 签名"

    assert auth.verify_confirmation_token(token, "operator-A", "t1", "fp-aaa", 1)[0]
    assert auth.verify_confirmation_token(token, "operator-A", "t1", "fp-aaa", 1)[0], (
        "预检不该消费令牌"
    )


def test_principals_rejects_blank_device_entry(monkeypatch):
    """devices 配成 [""] 不能静默退化成「不限设备」（fail-open），必须判定为配置错误。"""
    monkeypatch.setenv(
        "SHADOW_API_PRINCIPALS",
        '{"alice": {"token": "t-alice", "devices": [""]}}',
    )
    table = auth.configured_tokens()
    assert table == {}
    assert auth.config_error() is not None
    assert "空字符串" in auth.config_error()
