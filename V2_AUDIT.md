# Shadow V2 · Phase 1 源码审计

**依据：**《Shadow V2 产品需求与技术目标》V1.0（下称「V2 文档」）
**范围：** 全部 Python 87 文件 / 24,301 行 + Kotlin 主代码 16 文件 / 3,104 行
**基线：** Python 435 个测试全过；Kotlin 41 class / 31 JVM 单测通过

> 对应 V2 文档 §10 Phase 1 的六项交付：源码清单（附录）、模块职责（§1）、真实依赖（§2）、
> 功能实现状态（§3）、测试覆盖（§4）、保留/重构/重写建议（§5）。

---

## 0. 先决问题：V2 的 Core 用什么语言、跑在哪

V2 §2.1 要求「不依赖电脑，手机独立运行」。**当前 Core 是 Python，而 Python Core 打进 APK 的
路线（Chaquopy）已被查证卡死**：`models/` 全是 pydantic 2.x 的 `BaseModel`，而
`pydantic-core` 是 Rust 扩展、Chaquopy 没有 Android 轮子（证据：`android/README.md`
「路线 A 的硬依赖」+ 两个上游 issue）。

| 方案 | 满足 V2 §2.1 | 代价 |
|---|---|---|
| **A. Kotlin 重写 Core** | ✅ 真正的独立 App | 最大：agent 8,760 + models 3,560 + storage 2,693 + vision 1,878 ≈ 1.7 万行参考实现要重写；但 **435 个测试是现成的行为基线** |
| **B. Python Core 进 APK** | ⚠ 先解决 pydantic-core | 至少要把 `models/` 从 pydantic 迁到 dataclass + 确认 uvloop 等 extras 可用 |
| **C. Termux 跑 Python** | ✗ 不算「独立的 Android 应用」 | 要用户装 Termux，保活差 |
| **D. 维持现状（PC 跑 Core）** | ✗ 就是现在 | — |

**不先定这条，后面的工作都是空的。**

---

## 1. 模块职责与 V2 层对应

| V2 §7 层 | 对应现有代码 | 规模 | 判定 |
|---|---|---|---|
| **Domain Layer** (§7.1) | `models/` — Task/Step/Plan/Action/Checking/预算/状态机/重试/语义/策略 | 18 文件 3,560 行 | ✅ 基本齐；**2 处越层**（见 §2） |
| **Application Layer** (§7.2) | `agent/runtime.py` + 6 个 mixin（`_execution` 1397 / `_goal` 181 / `_reconcile` 139 / `_recovery` 114 / `_confirm` 145 / `_runtime_types` 315）、`agent/scheduler.py` 1205、`agent/task_manager.py` 596、`agent/classifier.py` 380、`agent/execution/`（service 396 / recovery 144 / state 129） | 27 文件 8,760 行 | ✅ 核心资产 |
| **Agent Layer** (§7.3) | `agent/planner.py` 138、`observer.py` 59、`executor.py` 197、`verifier.py` 352、`evidence.py` 243、`goal_*` ×3、`reconciliation.py` 203、`digest.py` 121 | — | ✅ 除 **Memory 无**（现只有 digest 短期摘要 + trajectory） |
| **Ports / Contracts** (§7.4) | DevicePort=`device/controller.py` 438；StoragePort≈`storage/*`；UserActivityPort=`device/user_activity.py`；TaskRepository=`storage/task_store.py` | — | ⚠ **缺 ModelPort、VisionPort** |
| **Infrastructure** (§7.5) | SQLite=`storage/*`；ADB=`device/adb.py` 517；Android Bridge=`device/remote.py` + Kotlin `BridgeHttpServer`；HTTP/云模型=`vision/vlm.py` 1037 | — | ✅ 除 **LiteRT-LM / llama.cpp 无** |
| **Android Platform** (§7.6) | `ShadowAccessibilityService`、`ScreenCapture`（含 ImageReader）、`ShadowDisplayManager`、`UserActivityMonitor`、`DeviceEndpointService` | Kotlin 3,104 行 | ⚠ 有 Accessibility/MediaProjection/ImageReader；**缺 `DeviceCapabilityDetector`、`BackgroundExecutionManager` 等价物**（`DeviceEndpointService` 是前台服务） |
| **Android UI** (§7.7) | `MainActivity` 一页：权限开关 + 端点信息 + 远程指挥 | — | ❌ **缺 Chat / Tasks / History / Models / Settings** |

---

## 2. 真实依赖关系（不是文档写的，是 AST 统计的）

```
agent   → models 65 · device 12 · vision 12 · storage 9
api     → agent 8 · models 7 · device 5 · storage 3 · vision 1
storage → models 8
vision  → models 6 · device 1 · privacy 1
device  → models 2
scripts → agent 7 · models 4 · storage 2 · device 1
models  → vision 2      ← ⚠ 越层
```

**三处需要切断的依赖**（V2 §7.1 要求 Domain 不依赖别的层）：

| 位置 | 导入了什么 | 问题 |
|---|---|---|
| `models/checkpoint.py:13` | `from vision.fingerprint import ui_fingerprint` | 领域模型反向依赖感知层 |
| `models/verification.py:24` | `from vision.target import TargetState` | 同上 |
| `vision/grounding.py:10` | `from device.controller import DeviceController` | 仅类型注解，应进 `TYPE_CHECKING` |

修法：`ui_fingerprint`、`TargetState` 的定义搬到 `models/`（它们本来是纯函数/枚举），
让 `vision` 反过来依赖 `models`——当前方向是反的。

**另一处整体性过宽**：`api → agent/device/models/storage/vision` 五个层全直接调
（`server.py` 1,818 行 33 个路由，一个文件里）。V2 的 §7.4 Ports 层应该挡在中间。

---

## 3. 功能实现状态表（对 V2 §3–§6 逐条）

| V2 条目 | 现状 | 判定 |
|---|---|---|
| **§3.1 Agent 对话首页**（自然语言 + 多轮 + 任务管理 + 状态 + 确认） | Android 有「远程指挥」输入一条指令发 Core；**无多轮对话**，无任务列表页，无模型/设置页 | ❌ 大部分未做 |
| **§3.2 任务执行页面**（目标/进度/步骤/成败/暂停/继续/终止/失败原因/确认） | 后端 API 全有：`/tasks/{id}`、`pause`、`resume`、`cancel`、`confirm`、`/history`；**Android 无页面** | ⚠ 后端有，前端无 |
| **§3.3 任务历史**（查看结果/时间/事件/错误/中断恢复/删除） | `/tasks/{id}/history`、`/events`、`/replay`、`/checkpoint`、`EventLog` 全有；**无 Android 页面**；「删除历史」未见 | ⚠ 同上 |
| **§3.4 模型管理**（本地/云端/多配置/加载卸载/能力检测/资源占用/切换/混合） | **完全没有** | ❌ |
| **§3.5 设备与权限管理**（无障碍/投屏/后台/电池优化/能力检测/状态/引导） | Kotlin 有辅助功能 + 投屏授权 + 就绪结论；**无电池优化提示、无设备能力检测** | ⚠ 部分 |
| **§4.1 标准执行循环** Observe→Think→Act→Verify→Checkpoint | `agent/_execution.py` 完整实现，含安全点/TOCTOU | ✅ |
| **§4.2 任务管理**（创建/排队/优先级/状态机/暂停恢复/取消/**超时**/失败/多任务/记录） | 除**任务超时**外全有；`TaskBudget` 只有三个计数上限（动作 20 / 观察 60 / 模型调用 40），**没有墙钟超时** | ⚠ 缺超时 |
| **§4.3 中断与恢复** | Checkpoint + 对账 + TOCTOU + 「不盲目重做」+ 恢复不自动延续授权——**这是最强的一块** | ✅ |
| **§4.4 用户活动感知** | 内核有 `UserContext(active, confirmed)` + `UnsupportedUserActivityError`；V2 要的四态是 enum（ACTIVE/IDLE/UNKNOWN/UNSUPPORTED），现值是 `bool+bool`，语义能映射但形态不同 | ⚠ 形态不符 |
| **§4.5 操作安全** | `ActionRiskGate` 三态（allow/approve/deny）+ 硬红线 + HITL 确认 + 风险事件留痕 | ✅ |
| **§5.1 截图默认内存处理** | Android `ScreenCapture` 用 `ByteArrayOutputStream`（**在内存**）✅；Python 侧 `observer.observe` 每步 `screenshot.capture` **落盘** `artifacts/shots/step_XXX.png`（10 分钟 TTL 轮转）。**未做 MEMORY_ONLY 通路** | ⚠ 两端不一致 |
| **§5.2 截图保存策略三档**（MEMORY_ONLY / PRIVATE_DEBUG / USER_EXPORT） | 现状只有「落盘 + 过期清理」一档 | ❌ |
| **§5.3 图像处理优化**（按需/复用/缩放/避免重复编解码/缓存上限） | 每步无条件截一张**原图 PNG**，每次模型调用重新 `base64` 一次（`vlm._encode_image` 读文件） | ❌ 未做 |
| **§5.4 隐私保护** | 有 `PRIVACY.md`、`privacy/egress.py`（出口拦截）、`SHADOW_NO_SCREENSHOT_TO_CLOUD`（默认**关**）；**P0-2 脱敏、P0-3 敏感场景降级未做** | ⚠ 部分 |
| **§6.1 统一 ModelPort**（Local/Remote/HybridModelBackend） | **无**。`vision/vlm.py` 直接 `httpx.post` + 三个环境变量 | ❌ 最关键的缺口 |
| **§6.2 模型运行框架**（LiteRT-LM / llama.cpp / OpenAI 兼容） | 只有 OpenAI 兼容 HTTP | ❌ |
| **§6.3 自动硬件检测**（Android 版本/CPU/内存/GPU/NPU/兼容性） | 无 | ❌ |
| **§6.4 跨手机通用性** | `DeviceController` 协议 + ADB/Android 两实现，有基础；无品牌适配测试 | ⚠ 一半 |

---

## 4. 测试覆盖现状

- **Python：435 个测试**（23 个文件），全离线（FakeDevice + 打桩 VLM），全绿。
- **Kotlin：** 41 个 class 编译通过 + 31 个 JVM 单测（`verify_kotlin_compile.py`）。
- **没覆盖的：** 真机从未跑过完整任务；Android UI 无测试；ModelPort/本地模型不存在故无测；
  截图 `MEMORY_ONLY` 不存在故无测。

---

## 5. 保留 / 调整 / 重写 / 尚未实现（V2 §8 的五分类）

### 直接保留（V2 最有价值的资产）
- `agent/`：`runtime.py`、6 个 mixin、`scheduler.py`、`task_manager.py`、`classifier.py`、
  `verifier.py`、`evidence.py`、`goal_*`、`reconciliation.py`、`planner.py`、`observer.py`、`executor.py`
- `models/`：全部（状态机 `invariants.py`、`task.py`、`action.py`、`checkpoint.py`、`execution.py`、`policy.py`…）
- `agent/risk_gate.py` + `models/policy.py`（三态门禁 + 硬红线）
- `device/controller.py`、`device/session.py`、`device/adb.py`、`device/android.py`、`device/remote.py`、`device/user_activity.py`
- `storage/*`（SQLite + CAS + EventLog fail-closed + 各 store）
- `vision/parser.py`、`elements.py`、`grounding.py`、`target.py`、`fingerprint.py`

### 需要调整（改职责/依赖）
1. `models/checkpoint.py`、`models/verification.py` → 去掉对 `vision` 的反向依赖（§2）
2. `vision/grounding.py` → `device.controller` 仅类型用，迁 `TYPE_CHECKING`
3. `api/server.py`（1,818 行 33 路由）→ 按资源拆，抽到 Ports 之外
4. `agent/` 23 个文件平铺 → 按 V2 §7.2/§7.3 分子包（runtime / scheduling / planning / verification / safety）
5. `vision/` 混了「UI 树解析」与「模型调用」→ 拆 `ui/` 与 `model/`
6. `models/policy.py` 是策略引擎（有 `load_rules` / `check` 逻辑）而非纯模型——V2 §7.1 的
   Domain 里也有 Policy，保留但注意别继续长成执行逻辑

### 需要重写或新建（V2 §7 有、§3–§6 要、现在没有）
- **`ModelPort`**（§6.1）：`LocalModelBackend` / `RemoteModelBackend` / `HybridModelBackend`
- **`VisionPort`**（§7.4）
- **`Memory`**（§7.3）
- **任务墙钟超时**（§4.2）
- **Android UI 五页**（§3.1–§3.5：Chat / Tasks / History / Models / Settings）
- **截图 MEMORY_ONLY 通路**（§5.1–§5.3）：`Observation.screenshot_path` 现被 checkpoint /
  `/shots` 端点 / verifier 跨模块引用，改成内存要一起改
- **硬件能力检测**（§6.3）
- **本地推理接入**（§6.2：LiteRT-LM / llama.cpp）

---

## 6. V2 文档本身要修的三个地方

1. **§7.5 把 `ADB` 列进了 Infrastructure。** 手机独立运行时**没有 ADB**（需要 PC 宿主 +
   调试授权）。仓库自己的 `device/android.py` 顶部就写了这个结论。ADB 只能属于「电脑端可选」。
2. **全文没写 V2 的 Core 用什么语言。** §8 说「Python 与 Kotlin 不要求代码完全相同，但应共享
   一致的核心概念/数据结构/通信契约」——暗示两套并存。建议明确：V2 Core = Kotlin，
   Python 留作参考实现 / 测试基线（即 §0 的方案 A）。
3. **§6.2 的本地模型没有规格上限。** 「简单任务优先本地模型」不能默认手机能跑视觉模型：
   实测 PC 16 核 CPU 跑 9B 文本模型 49.8 秒/步，手机只会更慢。
   可落地的是：**0.5–3B 文本模型做意图分类/路由/文本生成**，视觉仍走云端（hybrid）。

---

## 附录：源码文件清单（按行数）

```
agent/   8,760 · 27 文件
  _execution 1397 · scheduler 1205 · runtime 709 · task_manager 596 · replay 520 · risk_gate 484
  classifier 380 · verifier 352 · _runtime_types 315 · goal_verifier 295 · evidence 243
  reconciliation 203 · executor 197 · _goal 181 · goal_policy 167 · _confirm 145 · _reconcile 139
  planner 138 · digest 121 · goal_oracle 116 · _recovery 114 · observer 59 · __init__ 1
  execution/ 683（service 396 · recovery 144 · state 129 · __init__ 14）

api/     2,447 · 3 文件
  server 1818 · auth 628 · __init__ 1

device/  3,926 · 13 文件
  session 833 · android 825 · adb 517 · controller 438 · remote 336 · user_activity 257
  factory 181 · input 178 · pool 131 · screenshot 117 · emulator 64 · __init__ 33 · accessibility 16

models/  3,560 · 18 文件
  task 490 · action 477 · semantic 308 · execution 273 · policy 265 · execution_mode 262
  checkpoint 241 · retry 226 · task_step 215 · exceptions 144 · state 137 · invariants 116
  task_plan 115 · verification 105 · task_relation 81 · step_attempt 77 · budget 27 · __init__ 1

storage/ 2,693 · 12 文件
  execution_store 462 · confirmation_store 334 · event_log 318 · task_store 261 · checkpoint_store 241
  database 215 · lease_store 196 · trajectory_store 189 · event_store 183 · audit_log 65 · __init__ 34
  migrations/__init__ 195

vision/  1,878 · 7 文件
  vlm 1037 · target 268 · grounding 237 · parser 179 · elements 94 · fingerprint 62 · __init__ 1

privacy/ 143 · 2 文件 （egress 112 · __init__ 31）
scripts/ 894 · 5 文件 （vlm_selftest 259 · phone_demo_preflight 250 · demo_preemption 190 · start_demo_core 115 · replay_task 80）

android/ Kotlin 3,104 行 · 16 文件（+3 JVM 测试）
  BridgeHttpServer 19k · ShadowAccessibilityService 19k · ScreenCapture 11k · ShadowDisplayManager 11k
  DeviceEndpointService 11k · UserActivityMonitor 10k · MainActivity 10k · AndroidBridgeImpl 8k · 其余 8 个
```
