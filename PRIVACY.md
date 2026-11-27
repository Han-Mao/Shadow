# Privacy 施工图（针对 Shadow）

**依据：**《Privacy-Aware Agent Runtime 技术架构方案》V1.0（下称「原稿」）
**本文性质：** 施工图。只回答三件事——**原稿哪些已经在代码里了、哪些在这台机器上做不到、先做什么**。
原稿的架构论述（原则、分层图、不变量清单）不再重复，需要时按章节号回去看。

> 一句话结论：原稿方向对，但它是通用架构稿（13 节给 Shadow 的改造方案只有 7 行表格），
> 照着做会重复造轮子、也会撞上「本地视觉不存在」这堵墙。本文把 Phase 1 缩到能落地的范围。

---

## 1. 对照表：原稿要求 vs 现状

| 原稿条目 | Shadow 现状 | 结论 |
|---|---|---|
| 9.1 唯一出口（所有模型调用走 Gateway） | **`vision/vlm.py::_call_vlm` 已经是唯一出口**：4 个入口（`generate_plan` / `replan_action` / `verify_transition` / `classify_relation`）全部经它，最终落到 `_call_once` 里的 `httpx.post` | **改一处就够**，不要新建 Gateway 层 |
| 7.3 优先 Element ID 定位 | `Action.element_id` + `vision/target.py::resolve_target` | 已有 |
| INV-05 / INV-12 旧视觉坐标不能直接执行 | `agent/_execution.py::_toctou_guard` + `state.decision_epoch` | 已有 |
| INV-08 感知权限与操作权限独立 | `ActionRiskGate.assess` 三态（allow/approve/deny）+ `models/policy.py` 硬红线 | 已有，接 Action Scope 时**扩展它**，不要新开一层 |
| 5.2 敏感等级 / 数据分类 | `SENSITIVE_PACKAGE_MARKERS`（App 身份）+ `SENSITIVE_SCREEN_MARKERS`（当前屏文案），均在 `models/action.py` | 已有粗粒度判定，可直接复用为「是否截图」的依据 |
| 11.1 原始截图短生命周期 | `device/screenshot.py::purge_expired`（10 分钟 / 至少留 6 张 / 可关） | 已有 |
| 10 审计底座 | `storage/event_log.py`（按 kind 分流 fail-open/fail-closed）+ `AuditLog` | 已有底座，缺隐私事件类型 |
| 12 条不变量 | 其中 4 条（05/08/12 + 7.3）已在代码里 | 施工时要逐条标注「已满足 / 待补」 |
| **8.2 Action Guard 放进 device/controller** | 不存在；风险判定在 runtime 的 Risk Gate | **不要照做**——两套策略并存必出偏差（见 §5） |
| **6.1-C 本地视觉 / 7.1 Region Selector** | 无 OCR、无本地 VLM 依赖 | **本机不可行**（见 §2） |

---

## 2. 这台机器做不到的部分（先说清，否则白干）

原稿 6.1 设计了三种本地感知来源，本机只能做第一种。

| 原稿能力 | 本机可行性 | 依据 |
|---|---|---|
| A. Accessibility UI Tree | **可行**，已有 `accessibility.dump_ui_tree` + `vision/parser.py` | 现状基础 |
| B. Local OCR | **可行但需新依赖**（PaddleOCR CPU / Tesseract）。`requirements.txt` 里现在一个 OCR 库都没有 | 装进来要加几十 MB，且要下模型文件 |
| C. Local Vision（Canvas 理解、图标识别、页面布局） | **不可行** | 实测 CPU 16 核跑 `qwen3.5:9b` 纯文本 + 419 token 树 = **49.8 秒/步**；视觉模型只会更慢 |

**推论：**
- 7.1 的 `Structured > Crop > Redacted Full` 三档，本机只能可靠实现前两档；
  `Redacted Full`（理解全局布局后脱敏）依赖 C，做不了。
- Phase 3（本地智能感知）整段推迟，等有 GPU 再说。
- **不要**按原稿去建 `privacy/` 下 13 个模块——那套结构假设了本地感知能力，本机一半是空的。

---

## 3. 缩减后的 Phase 1'（可执行）

四项，全部落在现有文件上，不新建分层。

**进度：P0-1 ✅ / P0-4 ✅ / P0-2 ⬜ / P0-3 ⬜**（2026-11-27）

### P0-1 出口拦截骨架

**做什么**：在模型请求出口加一层检查，遍历 `messages` 决定每部分是否放行。

**改哪里**（两层，位置不能随便选）：

```
generate_plan / replan_action / verify_transition / classify_relation
  └─ _call_vlm(messages, schema, max_tokens)          ← ① 在这里做脱敏与拦截
       └─ _call_once(config, messages, schema)        ← 主备各调一次，不在这层做（会重复）
            └─ _post_chat_completions(url, headers, payload)   ← ② 在这里做兜底断言
```

- **① `_call_vlm` 是脱敏点**：它只被调一次、覆盖主备两条路径。放在 `_call_once` 里
  会因为主备切换而重复处理（幂等虽然安全，但审计会记两遍，且白白多做一次）。
- **② `_post_chat_completions` 是兜底点**：它是 `httpx.post` 的唯一入口（第 490 行），
  在这里断言「payload 里不允许存在未标记的 `image_url`」。这一层不是为了脱敏，
  是为了**让绕过无法发生**——将来谁加了新调用点忘了走 `_call_vlm`，会在这里直接失败。

  这就是原稿 INV-02「不依赖业务代码自觉」的落实方式：拦在真正发请求的那一行前面。

**新增文件**：`privacy/egress.py`（**只建这一个**，不建原稿的 13 个）。

**验收**：
1. 构造含银行卡号的 messages → 断言发出前已被替换；
2. **绕过测试**：直接调 `_post_chat_completions` 传一个带 `image_url` 的 payload
   （模拟「有人加了新入口忘走 `_call_vlm`」）→ 断言抛错而不是静默发出。
   第 2 条比第 1 条重要：它守的是「以后不会退回去」。

### P0-2 文本脱敏（正则，不做语义判断）

**做什么**：对 `type == "text"` 的文本执行规则替换。

**规则集（第一阶段只做能确定的）**：

| 目标 | 正则思路 | 替换为 |
|---|---|---|
| 手机号 | `1[3-9]\d{9}` | `[PHONE]` |
| 身份证 | 18 位，末位可 X | `[ID]` |
| 银行卡 | 16–19 位连续数字 | `[CARD]` |
| 验证码 | 上下文含「验证码/校验码」且附近有 4–6 位数字 | `[OTP]` |
| 金额 | `¥\s?[\d,]+(\.\d+)?` / `余额.*?[\d,]+(\.\d+)?` | `[AMOUNT]` |

**关键细节（决定这套东西能不能用）**：

1. **只脱「值」，不脱「控件标签」**。UI 树里 `<node text="发送" clickable="true">` 的文本
   是**操作目标**，被脱掉模型就点不到了。

   规则：`clickable=True` 的节点，其 `text` / `content_desc` **默认不脱敏**
   ——但**例外**是它本身命中上面五条规则（比如按钮文字就叫「13800138000」）。
   这种要脱，因为脱掉之后模型仍能靠 `resource-id` / `bounds` 定位到它，
   而留着不脱则会把这个号码原样发出去。

   依据：`vision/parser.py::UiNode` 已经暴露 `text` / `content_desc` / `resource_id` /
   `clickable` / `enabled` / `bounds`，判定所需字段齐全。

2. **要脱的字段不止 `text`**：`content_desc` 同样是人写的自然语言（图片描述、无障碍标签），
   一样会带手机号和姓名。`resource_id` 和 `bounds` 不脱——它们不含隐私但参与定位。

3. **误伤要能回溯**：每次替换记一条审计（`REDACTION_APPLIED`，只记**类型与位置**，
   绝不记原文——原稿 INV-09 明确要求审计不得保存敏感原文）。

**验收**：合成用例覆盖「该脱的脱掉 / 不该脱的没动」，重点测「按钮文字恰好像手机号」这种冲突。

### P0-3 敏感场景降级

**做什么**：命中敏感场景时，**不发截图**（只发 UI 树文本）。

**用两个已有信号，缺一不可**（都在 `models/action.py`，`risk_gate.py` 只是导入使用）：

| 信号 | 位置 | 抓什么 |
|---|---|---|
| `SENSITIVE_PACKAGE_MARKERS` | `models/action.py:134` | **App 身份**：`pay` / `bank` / `alipay` / `wallet` / `stock` … |
| `SENSITIVE_SCREEN_MARKERS` | `models/action.py:152` | **当前这一屏**：`确认支付` / `转账金额` / `请输入支付密码` / `短信验证码` / `绑定银行卡` … |

**为什么必须两个都用**：包名只回答「这是不是支付类 App」，回答不了「当前这一屏在干什么」——
普通 App 里也能弹起收银台、绑卡页、验证码页；反过来进了支付宝首页（看余额、查账单）
也未必在敏感操作上。只按包名降级会漏掉第一种，只按屏幕会漏掉第二种。

`risk_gate.py` 里 `_screen_sensitivity_hint()` + `_is_sensitive_package()` 已经在做这件事
（当时是为了抬高风险等级），**这里直接复用同一套判定**，不要再写一份——
两份判定只要不一致，就会出现「风险按 A 判、截图按 B 放」的偏差。

**改哪里**：`_call_vlm` 现在拿不到上下文，需要把 `package` 和 `ui_tree` 从调用方传进来
（4 个入口都在 `vlm.py` 内，`observation.package` / `observation.ui_tree` 现成）。

**降级方式**（两档，可配）：
- 默认：**剥离 `image_url`**，只发 UI 树文本 → 支付页里仍能操作，但模型看不到画面
- 严格：整个任务转人工（`SHADOW_STRICT_ON_SENSITIVE_APP=1`）

**验收**：
1. `package="com.eg.android.AlipayGphone"` → 断言 messages 里没有 `image_url`；
2. `package="com.tencent.mm"` 但 UI 树含 `确认支付` → **同样断言没有 `image_url`**
   （这条才是关键：证明判的是屏幕而不是只在看包名）。

### P0-4 硬开关：不给自己留后路

`SHADOW_NO_SCREENSHOT_TO_CLOUD=1` → **任何** `image_url` 都被剥离，不看包名不看任务。

用途：自己用的时候打开，把「能不能发图」这件事变成进程级常量，而不是每处调用点自觉。
这对应原稿 INV-02 的落实方式——**不依赖业务代码自觉**。

---

## 4. 可用性下限（原稿缺的那条，必须补）

原稿 2.1 / 2.5 / 15.4 三条合起来的语义是「不确定就阻断」。这在真实页面里会大面积触发：
微信聊天里哪条消息算隐私？商品列表里哪个价格算敏感？判不出来就阻断，任务就失败。

原稿 15.3 要求统计「隐私过滤导致的任务失败率」，但**没给目标值**。补上：

| 指标 | 目标 | 说明 |
|---|---|---|
| 敏感数据外发次数 | **0** | 硬指标，一条都不许 |
| 原始截图外发次数（P0-4 开启时） | **0** | 硬指标 |
| 任务成功率 | **≥ 改造前基线的 80%** | 软指标，低于此值不合并 |
| 单任务外发字节数 | 下降 ≥ 50% | 用来证明改造有效，而不是只改接口 |

**基线怎么取**：改造前跑 20 个常见任务记录成功率；改造后同集对比。没有这条，Phase 1'
做完也不知道是变好了还是变残了。

---

## 5. 明确不做的（每条都有理由）

| 不做 | 理由 |
|---|---|
| 新建 13 个 privacy 模块 | 单点改造就够（§1 第一行）。分层是按「本地感知能力齐备」设计的，本机不具备 |
| Action Guard 独立层（原稿 8.2 放进 `device/controller.py`） | 会与 `ActionRiskGate` 形成两套策略。Shadow 注释里已警告过这种偏差：「风险按 A 元素判、实际点了 B 元素」。**扩展 Risk Gate，不新开一层** |
| 本地视觉 / Phase 3 | 无 GPU，49.8 秒/步（§2） |
| 9 类页面数据集（原稿 15.1） | 比代码本身贵，且没有真实样本无法验证召回率。先用**手写 10 个 UI 树样本**当回归输入 |
| 哈希链防篡改审计（原稿 10.3） | 第一阶段用现有 `EventLog`（已有 fail-closed）。防篡改等有真实审计需求再说 |
| Perception Intent / Grant（Phase 2） | 当前是单用户单任务场景，没有跨任务授权需求。等出现「多任务并发 + 用户要分别授权」再说 |

---

## 6. 施工顺序与依赖

```
P0-1 出口骨架（无依赖）
   └─ P0-2 文本脱敏（依赖 P0-1 的 hook）
   └─ P0-3 敏感包降级（依赖 P0-1 + 把 package 传进 _call_vlm）
   └─ P0-4 硬开关（依赖 P0-1，最简单，可先做）
基线测量（可与 P0-1 并行，越早越好）
```

P0-4 建议**第一个做**：改动最小（在 P0-1 的 hook 里加一个 if），但立刻把「截图能不能出去」
变成一个可验证的开关——`SHADOW_NO_SCREENSHOT_TO_CLOUD=1` 打开后跑一个任务，
如果任务仍能完成，说明 UI 树够用；如果失败，正好量出「不看图会损失多少」，
这个数字直接决定 P0-2/P0-3 值不值得投入。

---

## 7. 与原稿的差异汇总

| 原稿 | 本文 | 原因 |
|---|---|---|
| 新建 Privacy Gateway 层 | 在 `_call_vlm` 单点加 hook | 出口已经是唯一的，加层是重复 |
| 13 个模块 + 9 个测试文件 | 1 个 `privacy/egress.py` + 4 个测试 | 本地感知能力不全，分层一半空转 |
| Action Guard 进 controller | 扩展 `ActionRiskGate` | 避免两套策略冲突 |
| Phase 1 十项全做 | 四项（P0-1～P0-4） | 其余依赖 OCR/视觉，本机不可行 |
| 无可用性门槛 | 成功率 ≥ 基线 80% | 否则隐私达标但任务全废 |
