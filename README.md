# Shadow — 面向 Android 的任务级 Agent Runtime

一个以**长任务执行可靠性**为核心的 Mobile Agent 框架：动作抽象、多设备调度、
任务状态机、崩溃恢复与执行验证，而不是「LLM → click() → 结束」的一发式脚本。

> **当前版本最准确的定位**（V5 + 端侧独立 MVP）
>
> Shadow 面向的目标是「手机 Agent 能在不打扰用户的前提下可靠完成长任务」，目前提供两种运行形态：
>
> 1. **Android 独立运行模式（推荐，无需电脑 / ADB）**：手机本机运行纯 Kotlin Core（`android/.../core/`：Observe → Think → RiskGate → SafePoint → Act 闭环、UI 树解析与定位、硬红线拦截与危险动作弹窗确认、用户活动自动让位、墙钟超时、内存态截图与 SQLite 历史），直连你配置的 OpenAI 兼容云端 VLM API。
> 2. **PC / 服务端模式（Python 参考实现与多设备基线）**：完整的任务分类与指令注入、多设备调度抢占、Checkpoint 崩溃对账与事件回放（440 个离线单测），可通过 ADB 或局域网设备端点（路线 B）控制真机/模拟器。
>
> **还没有做到的是**：真正独立的 Shadow Display，因此第三方 App 的
> **后台并行执行仍处于架构预留阶段**（不是「已实现」）。现有 Android 权限组合
> （`AccessibilityService` + `MediaProjection`）造不出一块能独立操作的屏幕，
> 详见下文〈执行平面〉一节。

## 架构

### 1. Android 独立 App（Kotlin Core + 云端 VLM）

```
  MainActivity（VLM 配置 / 下发任务 / 危险动作确认面板 / 任务历史）
       │
  StandaloneTaskManager + SqliteTaskStore（单机串行执行 + SQLite 历史）
       │
  StandaloneAgentRuntime ── Observe → Think → RiskGate → SafePoint → Act
       │                                      (DENY/APPROVE) (用户让位/墙钟超时)
       ├── ModelPort  → CloudVlmClient（OpenAI 兼容 HTTPS，支持无图隐私模式）
       ├── UiTreeParser（XML 解析 / 视觉序编号 / 坐标反查）
       └── DevicePort → LocalDevicePort → AndroidBridgeImpl（无障碍 + MediaProjection）
```

### 2. PC / 服务端 Core（Python 参考实现与多设备编排）

```
                 FastAPI ── HTTP 契约（/tasks /executions /devices /events）
                    │
                 TaskManager ── 生命周期 / 指令注入
                    │
              TaskClassifier ── 规则 + 相似度 + LLM 三层关系判定
                    │
                 Scheduler ── 排队 / 优先级 / 抢占 / 恢复（每设备一条 lane）
                    │
                AgentRuntime ── Observe → Think → Act → Verify → Checkpoint
                    │
        ┌───────────┴───────────┐
        ↓                       ↓
  Vision / Grounding       DeviceController（协议）
                                │
                    ┌───────────┴───────────┐
                    ↓                       ↓
              ADB 后端（PC 控制）       Android 后端（手机自控）
```

- **决定上限的不是 VLM，而是 `TaskManager + Scheduler + Checkpoint + Runtime`**：
  VLM 决定「下一步点哪里」，这四件套决定「多件事怎么排队、被打断怎么接着做、崩溃怎么不重蹈覆辙」。
- `DeviceController` 是唯一设备抽象：ADB / Android 两个后端可互换，上层一行不改。
- 关键状态机：执行 `CREATED→RISK_CHECKED→DISPATCHED→RUNNING→终态`，其中
  `UNKNOWN`（进程死在设备调用之后）**禁止自动重试**——杜绝重复扣款/发送。

## 快速开始

```powershell
pip install -r requirements.txt      # 运行依赖（钉死版本）
$env:VLM_BASE_URL="https://api.openai.com/v1"   # OpenAI 兼容接口
$env:VLM_API_KEY="sk-..."
$env:VLM_MODEL="gpt-4o"
python -m api.server                 # 监听 127.0.0.1:8010
```

```bash
# 后台执行 + 轮询
curl -X POST http://127.0.0.1:8010/tasks -H "Content-Type: application/json" -d '{"instruction":"打开设置"}'
curl http://127.0.0.1:8010/tasks/$id
# 一条命令拿最终状态
curl -X POST http://127.0.0.1:8010/tasks -H "Content-Type: application/json" -d '{"instruction":"打开设置","wait":true}'
```

> 首次跑真机：手机开 USB 调试 → `adb devices` 拿 serial → `$env:ADB_SERIAL="R5CTxxxx"`。

## 演示

两个离线脚本，**不需要 adb / 模拟器 / API Key**，clone 下来就能跑（看「看页面 / 问模型 /
判断结果」被换成脚本，只保留调度与运行时这条真实链路）：

```bash
# ① 抢占与恢复：A 跑到一半，B 插入 → A 落 Checkpoint 让出设备 → B 完成 → A 从恢复点继续
python scripts/demo_preemption.py

# ② 回放某个真实任务的事件流（先 --list 看有哪些任务）
python scripts/replay_task.py --list
python scripts/replay_task.py <task_id>
```

演示 ① 输出的关键几行：

```
用户：#1 帮我在淘宝搜索一双黑色运动鞋       → 任务 A 开始执行
  [设备] tap(300,800) ...
用户：#2 先帮我打开微信给张三发"晚上开会"    → 任务 B（HIGH）插入
  请求任务 A 让出设备，等待方 B
  任务 A 已挂起（让出设备），等待恢复
  开始执行任务 B ... 完成
  开始执行任务 A ... 完成                     → 从恢复点继续
```

真正的「危险动作会停住等人确认」这条（发消息/付款是 DANGEROUS），
在 Python 侧由 `tests/test_risk_gate.py`、`tests/test_runtime.py`、`tests/test_api_auth.py` 覆盖，
在 Android 独立侧由 `RiskGateTest` 与 `StandaloneAgentRuntimeTest` 覆盖。

## 部署到手机

### 独立运行模式（推荐，无需电脑 / ADB）

手机本机运行 Kotlin Core（`android/.../core/`：调度、UI 树解析与定位、风险门禁、用户活动让位、SQLite 历史），直连你配置的 OpenAI 兼容云端 VLM 接口：

1. 打 APK：`python android/tools/build_apk.py`（无需 Android Studio/SDK）→
   `android/app/build/outputs/apk/debug/app-debug.apk`，装到手机。
2. 手机：开启「辅助功能服务」与「屏幕捕获」（或勾选「无图隐私模式」仅发 UI 树）→ 填写 VLM Base URL / API Key / 模型名 → 直接输入任务开始执行。
3. 触发高风险动作（付款、发消息、删除等）时界面会弹出确认面板，由用户决定「批准执行」或「拒绝并换策略」；用户输入密码/验证码等硬红线默认直接拦截。

### 可选联调模式（路线 B：PC Core + 手机设备端点）

Core 仍跑在电脑上，手机只装一个「设备端点」APK，两者走局域网 HTTP，**不需要 ADB**：

1. 打 APK：`python android/tools/build_apk.py`（无需 Android Studio/SDK）→
   `android/app/build/outputs/apk/debug/app-debug.apk`，装到手机。
2. 手机：应用里「去开启辅助功能」+「授权屏幕捕获」→「启动设备端点」→ 记下地址与令牌。
3. 电脑：

   ```powershell
   $env:SHADOW_DEVICE_BACKEND="android"
   $env:SHADOW_ANDROID_BRIDGE_URL="http://192.168.1.20:8765"   # 手机页面显示的地址
   $env:SHADOW_ANDROID_BRIDGE_TOKEN="<手机页面显示的令牌>"
   python -m api.server
   ```

   ⚠️ 端点等于「操作这台手机」，只在可信局域网用，令牌别外传、别映射到公网。

> 详见 `android/README.md`（两条路线、权限、排障、无 SDK 编译）。

## 执行平面：不打断用户的 Agent（V5）

V2–V4 解决了「Agent 任务之间的抢占与恢复」，但**没有**解决「Agent 在后台执行、
用户同时正常用手机」。原因是物理的：用户和 Agent 共用同一块屏幕（`Display 0`），
`DeviceSession._owner` 回答的是「哪个 Agent 持有设备」，回答不了
「用户在用设备时 Agent 在哪执行」。

V5 引入了**执行平面**这一层概念：

| 概念 | 回答的问题 |
|---|---|
| `ExecutionMode`（`foreground` / `shadow` / `hybrid`） | 这个任务**声明**跑在哪个平面 |
| `TaskPlane` / `resolve_task_plane()` | 这个任务**实际**跑在哪个平面（含降级与原因） |
| `ExecutionSession` / `ShadowSession` | 这次执行**实际**落在哪块屏幕上 |
| `ShadowActionRouter` | 这一步动作往哪块屏幕发 |
| `UserContext` | 用户此刻在不在用手机 |
| `ExecutionTarget` | 执行到这一步时「该在哪执行」 |

**「声明」与「实际」必须分开**，这是 V5 最要紧的一条。用户提交
`execution_mode=hybrid` 是**声明**；影子平面不可用时它**实际**会落到前台，
于是这个任务就必须和别的任务一样去竞争 `Display 0`。把两者混在一起曾导致
两个任务都以为自己独占屏幕——真机上的表现是两串点击互相打断、且都不报错。
现在全链路只认一个入口 `resolve_task_plane()`：调度器的抢占判定、Runtime 的
用户让位判定、Checkpoint 落盘读的都是它，`task.execution_mode` 只作为输入。

**当前能力（诚实清单）**：第一阶段已落地的是「**用户不被打扰**」——
用户一碰手机，`safe_point()` 就在每个动作前让任务落检查点并暂停（`PAUSED` /
原因 `user`）；用户停手 2 秒且**页面还是那一屏**时自动恢复。这仍然是一种
**协作式让步**，不是真正的并行执行。

真正的影子平面（Agent 跑在独立虚拟显示上）属于第二阶段，当前**明确不实现**：
`MediaProjection` 只能捕获显示、`AccessibilityService` 无法在后台启动独立 App 实例，
所以现有 API 造不出可独立操作的屏幕。`ShadowDisplayManager` 如实返回
`available=false`（fail-closed），`shadow` 任务会被拒绝而不是悄悄退回用户屏幕；
影子动作路由（`shadow_tap` / `shadow_swipe` / …）**一律抛
`ShadowActionUnsupported`，绝不回落**——因为「一次静默回落」意味着用户的屏幕上
被点了一下，且日志里看不出它来自影子任务。

```bash
# 提交一个影子平面任务（当前会被如实拒绝——能力未实现）
curl -X POST localhost:8010/tasks -H 'content-type: application/json' \
  -d '{"instruction":"后台跑个任务","execution_mode":"shadow"}'

# 看一个任务实际跑在哪块屏幕上（含降级原因）
curl localhost:8010/tasks/<id> | python -m json.tool | grep -A3 execution
```

## 隐私：屏幕上发生的事会去哪里

Shadow 每做一个动作都要先看屏幕，所以**每次决策都会把这些内容发给
`VLM_BASE_URL` 指向的服务**（默认 `api.openai.com` 的 `gpt-4o`）：

- **整屏截图**（PNG）——含聊天记录、验证码、银行余额、账号昵称
- **UI 树文本**——控件树里的所有文字。它比图**更容易**被机器读：
  `<node text="验证码 835192"/>` 这种是结构化数据，不需要 OCR

这不是一个可以关掉的开关：模型要判断「点哪个」，就必须知道屏幕上有什么。

三条真正的选择，代价都写清楚：

| 做法 | 数据出机器 | 代价 |
|---|---|---|
| 云端模型（默认） | **会** | 无门槛，但屏幕内容交给了第三方 |
| 指本地模型（Ollama / vLLM） | 不会 | 需要 GPU。CPU 实测 9B 模型约 **50 秒/步**（16 核），不可用 |
| 不用模型，纯 UI 树规则驱动 | 不会 | 步骤要自己写，界面一变就废 |

截图本身按**短期工作副本**对待：
- **Android 独立模式**：截图通过 `ScreenFrame` **全程仅在内存流转、不落盘**；勾选「无图隐私模式」后连 base64 编码都直接跳过，仅发送 UI 树文本。
- **Python 服务端模式**：默认落盘只留 10 分钟（`SHADOW_SHOT_TTL_MINUTES`），无论多旧至少保留最新 6 张（`SHADOW_SHOT_KEEP`），跑完/崩溃留下的会在下次采集时清掉。排障要看久一点就设 `SHADOW_KEEP_SCREENSHOTS=1`，**用完记得关回去**。

⚠️ 目前**没有**「支付/银行界面不截图」的自动保护——那类界面一旦被采集，
内容就已经在请求里了。真要在这些场景用，先切到不出机器的方案。

改造计划与施工顺序见 [`PRIVACY.md`](PRIVACY.md)：含「原稿要求 vs 现状实现」的逐条对照、
这台机器做不到的部分（本地视觉）、以及补上的可用性下限。

## 环境变量

| 变量 | 说明 | 默认 |
|---|---|---|
| `ADB_SERIAL` | 目标设备 serial，逗号分隔多台 | `emulator-5554` |
| `VLM_BASE_URL` / `VLM_API_KEY` / `VLM_MODEL` | VLM 接口（OpenAI 兼容） | OpenAI / 未设 / `gpt-4o` |
| `ARTIFACT_DIR` / `STORAGE_DIR` | 截图 / 持久化目录 | `artifacts/shots` / `artifacts/state` |
| `SHADOW_SHOT_TTL_MINUTES` | 截图保留时长（分钟）；截图是整屏内容，按短周期轮转清理 | `10` |
| `SHADOW_SHOT_KEEP` | 无论多旧都至少保留的截图张数（防时钟跳变删到在用的那张） | `6` |
| `SHADOW_KEEP_SCREENSHOTS` | 置 1 则**完全关闭**截图清理，用于排障 | 未设 |
| `SHADOW_NO_SCREENSHOT_TO_CLOUD` | 置 1 则**任何截图都不许发给模型**（只发 UI 树）。用来量「不看图会损失多少」 | 未设 |
| `SHADOW_DEVICE_BACKEND` | `adb`（默认）或 `android`；写错直接报错 | `adb` |
| `SHADOW_ANDROID_BRIDGE_URL` / `_TOKEN` | 手机设备端点地址与令牌（路线 B） | 未设 |
| `PORT` / `HOST` | API 端口 / 监听地址（非回环未配令牌拒绝启动） | `8010` / `127.0.0.1` |
| `SHADOW_API_TOKEN` | API 访问令牌；不设则关闭鉴权（仅建议本机） | 未设 |
| `GOAL_VERIFY_MODE` | 完成验证严格度：`auto`（按任务画像）/ `off` / `advisory` / `strict` | `auto` |
| `SHADOW_REQUIRE_AUTH` | 置 1 时无令牌也拒绝一切请求 | 未设 |

其余（只读令牌、设备范围、principal 身份、确认库路径、TOCTOU 守卫、宽限窗口等）
见代码内注释；完整清单在 `DEVLOG.md`（不随仓库发布）。

## 技术选型（为什么是这套）

| 选择 | 理由 |
|---|---|
| **FastAPI + uvicorn** | HTTP 契约清晰、原生异步；`wait=true` 走后台执行 + 轮询，不占请求线程 |
| **pydantic v2** | `Task`/`Action`/`Checkpoint` 全是强类型模型，状态迁移有结构保证 |
| **SQLite（WAL + 单库）** | 任务/恢复点/事件/票据/执行记录**同一份 `shadow.db`**，靠事务 + revision CAS 解决跨文件一致性与多进程顺序；单机部署零依赖 |
| **纯 Kotlin（零 androidx / 零第三方库）** | Android 端侧独立 Core 与设备层均只用 `android.*`/`java.*` 标准库，无需 Android Studio 也能 `aapt2+kotlinc+d8` 打出 <1 MB 的可安装 APK，且核心逻辑可直接跑 JVM 单测 |
| **VLM 走 HTTP、可替换** | 只认 OpenAI 兼容接口（`VLM_BASE_URL`），云端 Qwen / 本地 vLLM / Ollama 都只是三个环境变量的事 |
| **无 ADB 依赖的 Android 后端** | `AccessibilityService` + `MediaProjection` 取代 ADB 控制自己，中文输入走 `ACTION_SET_TEXT`，不装 ADB Keyboard |

