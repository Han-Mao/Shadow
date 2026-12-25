package com.bluewhale.shadow.core.runtime

import com.bluewhale.shadow.core.model.Action
import com.bluewhale.shadow.core.model.ActionType
import com.bluewhale.shadow.core.model.Decision
import com.bluewhale.shadow.core.model.Observation
import com.bluewhale.shadow.core.model.PendingConfirmation
import com.bluewhale.shadow.core.model.ScreenFrame
import com.bluewhale.shadow.core.model.StepLog
import com.bluewhale.shadow.core.model.TaskBudget
import com.bluewhale.shadow.core.model.TaskRecord
import com.bluewhale.shadow.core.model.TaskStatus
import com.bluewhale.shadow.core.ports.DevicePort
import com.bluewhale.shadow.core.ports.ModelPort
import com.bluewhale.shadow.core.safety.RiskGate
import com.bluewhale.shadow.core.vision.EgressBlockedException
import com.bluewhale.shadow.core.vision.UiElement
import com.bluewhale.shadow.core.vision.UiTreeParser
import com.bluewhale.shadow.core.vision.VlmNetworkException
import com.bluewhale.shadow.core.vision.VlmParseException
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicReference

/**
 * 独立端侧执行引擎（方案一的核心闭环）。
 *
 * Observe → Think → RiskGate → SafePoint(取消/暂停/用户活动让位/墙钟超时) → Act → Verify
 *
 * 设计要点：
 *   - 纯 Kotlin，通过构造器注入 `DevicePort` 与 `ModelPort`，零全局单例；
 *   - 截图默认只在内存流转（`ScreenFrame`），不落盘；
 *   - 支持用户活动自动让位（用户碰手机 → 暂停等待停手 → 自动恢复）；
 *   - 支持硬红线 `DENY` 换策略，以及危险动作 `APPROVE` 挂起等待用户弹窗确认；
 *   - 支持任务级墙钟超时（`TaskBudget.wallClockTimeoutMs`）。
 */

interface RuntimeListener {
    fun onUpdate(record: TaskRecord)
    fun onConfirmationRequired(confirmation: PendingConfirmation)
    fun onConfirmationCleared()
}

class StandaloneAgentRuntime(
    private val device: DevicePort,
    private val model: ModelPort,
    private val clockMs: () -> Long = { System.currentTimeMillis() },
    private val sleepMs: (Long) -> Unit = { Thread.sleep(it) },
    private val userIdleThresholdSec: Double = 2.0,
    private val postActionSettleMs: Long = 600L,
    private val maxUserPauses: Int = 5,
    private val maxConsecutiveDenies: Int = 2,
) {
    private val cancelRequested = AtomicBoolean(false)
    private val pauseRequested = AtomicBoolean(false)
    private val confirmLock = Any()
    private var confirmLatch: CountDownLatch? = null
    private val confirmDecision = AtomicReference<Boolean?>(null)

    fun requestCancel() {
        cancelRequested.set(true)
        synchronized(confirmLock) {
            confirmDecision.set(false)
            confirmLatch?.countDown()
        }
    }

    fun requestPause() {
        pauseRequested.set(true)
    }

    fun requestResume() {
        pauseRequested.set(false)
    }

    fun resolveConfirmation(approved: Boolean) {
        synchronized(confirmLock) {
            confirmDecision.set(approved)
            confirmLatch?.countDown()
        }
    }

    fun run(
        initialRecord: TaskRecord,
        budget: TaskBudget = TaskBudget(),
        listener: RuntimeListener? = null,
    ): TaskRecord {
        cancelRequested.set(false)
        pauseRequested.set(false)

        val startMs = clockMs()
        var record = initialRecord.copy(status = TaskStatus.RUNNING, updatedAtMs = startMs)
        val logs = mutableListOf<StepLog>()
        val deniedFingerprints = mutableSetOf<String>()
        val recentFingerprints = ArrayDeque<String>()

        var actionSteps = 0
        var observations = 0
        var modelCalls = 0
        var userPauseCount = 0
        var consecutiveDenies = 0
        var consecutiveParseErrors = 0
        var nextHint = ""

        fun emit(updated: TaskRecord): TaskRecord {
            record = updated.copy(updatedAtMs = clockMs(), logs = logs.toList(), stepCount = actionSteps)
            listener?.onUpdate(record)
            return record
        }

        emit(record)

        while (true) {
            // 1. 取消 / 超时 / 预算检查
            if (cancelRequested.get()) {
                return emit(record.copy(status = TaskStatus.CANCELLED, summary = "任务已取消"))
            }
            if (clockMs() - startMs >= budget.wallClockTimeoutMs) {
                return emit(
                    record.copy(
                        status = TaskStatus.FAILED,
                        error = "任务超过墙钟时间上限（${budget.wallClockTimeoutMs / 1000} 秒）",
                    )
                )
            }
            if (actionSteps >= budget.maxActionSteps) {
                return emit(
                    record.copy(
                        status = TaskStatus.FAILED,
                        error = "已达到最大动作步数上限（${budget.maxActionSteps} 步）",
                    )
                )
            }
            if (observations >= budget.maxObservations || modelCalls >= budget.maxModelCalls) {
                return emit(
                    record.copy(
                        status = TaskStatus.FAILED,
                        error = "已达到观察或模型调用预算上限（观察 $observations/${budget.maxObservations}，模型 $modelCalls/${budget.maxModelCalls}）",
                    )
                )
            }

            // 2. 手动暂停等待
            while (pauseRequested.get() && !cancelRequested.get()) {
                if (record.status != TaskStatus.PAUSED) {
                    emit(record.copy(status = TaskStatus.PAUSED, summary = "已暂停，等待恢复"))
                }
                if (clockMs() - startMs >= budget.wallClockTimeoutMs) {
                    return emit(record.copy(status = TaskStatus.FAILED, error = "暂停期间超过任务时间上限"))
                }
                sleepMs(200L)
            }
            if (cancelRequested.get()) {
                return emit(record.copy(status = TaskStatus.CANCELLED, summary = "任务已取消"))
            }
            if (record.status == TaskStatus.PAUSED) {
                emit(record.copy(status = TaskStatus.RUNNING, summary = "已恢复执行"))
            }

            // 3. 用户活动让位（用户正在操作手机时绝不抢屏幕）
            val userCheck = handleUserActivity(
                startMs = startMs,
                budget = budget,
                currentPauseCount = userPauseCount,
                onStatus = { status, msg -> emit(record.copy(status = status, summary = msg)) },
            )
            userPauseCount = userCheck.pauseCount
            if (userCheck.abortStatus != null) {
                return emit(
                    record.copy(
                        status = userCheck.abortStatus,
                        error = userCheck.abortError,
                        summary = userCheck.abortSummary,
                    )
                )
            }

            // 4. Observe（内存截图 + UI 树 + 焦点窗口）
            observations += 1
            val obs = try {
                observe(actionSteps + 1)
            } catch (exc: Exception) {
                return emit(record.copy(status = TaskStatus.FAILED, error = "采集屏幕失败：${exc.message}"))
            }

            val allNodes = UiTreeParser.parseAll(obs.uiTreeXml)
            val numbered = UiTreeParser.numberedElements(obs.uiTreeXml, obs.frame.width, obs.frame.height)
            val renderedElements = UiTreeParser.renderNumberedLines(numbered)

            // 5. Think（调用云端 VLM）
            modelCalls += 1
            val decision: Decision = try {
                val d = model.decideNextAction(
                    instruction = record.instruction,
                    observation = obs,
                    numberedElements = renderedElements,
                    history = logs,
                    hint = nextHint,
                )
                nextHint = ""
                consecutiveParseErrors = 0
                d
            } catch (exc: EgressBlockedException) {
                return emit(record.copy(status = TaskStatus.FAILED, error = "隐私策略拦截：${exc.message}"))
            } catch (exc: VlmNetworkException) {
                // 底层网络/鉴权/限流已重试用尽，直接失败不白耗模型预算
                return emit(record.copy(status = TaskStatus.FAILED, error = exc.message ?: "模型请求失败"))
            } catch (exc: VlmParseException) {
                consecutiveParseErrors += 1
                logs += StepLog(actionSteps + 1, "parse_error", "", exc.message ?: "响应无法解析")
                if (consecutiveParseErrors >= 2) {
                    return emit(record.copy(status = TaskStatus.FAILED, error = "模型响应连续无法解析：${exc.message}"))
                }
                nextHint = "上一次返回格式无法解析（${exc.message}），请严格返回单个 JSON 对象。"
                emit(record.copy(summary = "模型响应格式异常，正在重试决策"))
                continue
            } catch (exc: Exception) {
                return emit(record.copy(status = TaskStatus.FAILED, error = "模型决策异常：${exc.message}"))
            }

            val action = decision.action
            if (action.type.isCompletion) {
                logs += StepLog(actionSteps + 1, "done", decision.thought, "任务完成")
                return emit(
                    record.copy(
                        status = TaskStatus.DONE,
                        summary = decision.thought.ifBlank { "已完成" },
                    )
                )
            }

            // 6. 死循环与已否决动作检查
            val fp = action.fingerprint()
            if (fp in deniedFingerprints) {
                nextHint = "动作「${action.shortDescription()}」已被用户拒绝，严禁重复，请换其他方式。"
                logs += StepLog(actionSteps + 1, action.shortDescription(), decision.thought, "跳过已拒绝动作")
                emit(record.copy(summary = "跳过用户已拒绝的动作，重新规划"))
                continue
            }

            // 7. 风险门禁（DENY / APPROVE / ALLOW）
            val targetEl = UiTreeParser.resolveTargetElement(
                action, numbered, allNodes, obs.frame.width, obs.frame.height
            )
            val assessment = RiskGate.assess(
                action = action,
                packageName = obs.packageName,
                activityName = obs.activityName,
                targetElement = targetEl,
            )

            if (assessment.isDenied) {
                consecutiveDenies += 1
                logs += StepLog(actionSteps + 1, action.shortDescription(), decision.thought, "硬红线拒绝：${assessment.summary()}")
                if (consecutiveDenies >= maxConsecutiveDenies) {
                    return emit(
                        record.copy(
                            status = TaskStatus.FAILED,
                            error = "动作连续触发安全硬红线，任务终止：${assessment.summary()}",
                        )
                    )
                }
                nextHint = "上一步动作被安全红线禁止（${assessment.summary()}），请换安全路径。"
                emit(record.copy(summary = "触发安全红线，尝试换路径"))
                continue
            }
            consecutiveDenies = 0

            if (assessment.requiresConfirmation) {
                val approved = waitForUserConfirmation(
                    taskId = record.id,
                    action = action,
                    fingerprint = fp,
                    reason = assessment.summary(),
                    targetLabel = assessment.targetLabel,
                    startMs = startMs,
                    budget = budget,
                    listener = listener,
                    onWaiting = { emit(record.copy(status = TaskStatus.WAITING_CONFIRMATION, summary = "等待确认：${action.shortDescription()}")) },
                )
                if (cancelRequested.get()) {
                    return emit(record.copy(status = TaskStatus.CANCELLED, summary = "任务已取消"))
                }
                if (approved == null) {
                    return emit(record.copy(status = TaskStatus.FAILED, error = "等待危险动作确认超时"))
                }
                if (!approved) {
                    deniedFingerprints += fp
                    logs += StepLog(actionSteps + 1, action.shortDescription(), decision.thought, "用户拒绝执行")
                    nextHint = "用户拒绝了危险动作「${action.shortDescription()}」，请换一种方式或结束任务。"
                    emit(record.copy(status = TaskStatus.RUNNING, summary = "用户已拒绝该动作，正在换策略"))
                    continue
                }
                emit(record.copy(status = TaskStatus.RUNNING, summary = "用户已批准，正在执行"))
            }

            // 8. Act（执行前再检一次取消与用户活动）
            if (cancelRequested.get()) {
                return emit(record.copy(status = TaskStatus.CANCELLED, summary = "任务已取消"))
            }
            actionSteps += 1
            val execOutcome = executeAction(action, numbered, allNodes, obs.frame.width, obs.frame.height)
            logs += StepLog(actionSteps, action.shortDescription(), decision.thought, execOutcome)

            // 记录指纹检测原地打转
            recentFingerprints.addLast(fp)
            if (recentFingerprints.size > 4) recentFingerprints.removeFirst()
            if (recentFingerprints.count { it == fp } >= 3) {
                nextHint = "动作「${action.shortDescription()}」已连续重复多次且无明显进展，请换一种操作方式。"
            }

            emit(record.copy(summary = "第 $actionSteps 步：${action.shortDescription()} -> $execOutcome"))
            if (postActionSettleMs > 0L && action.type != ActionType.WAIT) {
                sleepMs(postActionSettleMs)
            }
        }
    }

    private fun observe(step: Int): Observation {
        val (w, h) = device.screenSize()
        val (pkg, act) = device.currentFocus()
        val xml = device.dumpUiXml()
        val png = runCatching { device.capturePngBytes() }.getOrNull()
        return Observation(
            step = step,
            frame = ScreenFrame(pngBytes = png, width = w, height = h),
            uiTreeXml = xml,
            packageName = pkg,
            activityName = act,
            timestampMs = clockMs(),
        )
    }

    private fun executeAction(
        action: Action,
        numbered: List<UiElement>,
        allNodes: List<UiElement>,
        width: Int,
        height: Int,
    ): String {
        return try {
            when (action.type) {
                ActionType.TAP -> {
                    val pt = UiTreeParser.resolvePoint(action, numbered, allNodes, width, height)
                        ?: return "失败：无法定位点击目标（${action.target ?: action.elementId}）"
                    device.tap(pt.first, pt.second)
                    "已点击 (${pt.first},${pt.second})"
                }
                ActionType.LONG_PRESS -> {
                    val pt = UiTreeParser.resolvePoint(action, numbered, allNodes, width, height)
                        ?: return "失败：无法定位长按目标"
                    device.longPress(pt.first, pt.second, action.durationMs ?: 800)
                    "已长按 (${pt.first},${pt.second})"
                }
                ActionType.SWIPE -> {
                    val pts = UiTreeParser.resolveSwipeEndpoints(action.target, width, height)
                    device.swipe(pts[0], pts[1], pts[2], pts[3], action.durationMs ?: 300)
                    "已滑动 ${action.target ?: "up"}"
                }
                ActionType.TYPE -> {
                    val text = action.value.orEmpty()
                    if (text.isEmpty()) return "失败：输入文本为空"
                    // 若指定了目标输入框，先点一下聚焦
                    val pt = UiTreeParser.resolvePoint(action, numbered, allNodes, width, height)
                    if (pt != null) {
                        device.tap(pt.first, pt.second)
                        if (postActionSettleMs > 0L) sleepMs(200L)
                    }
                    device.setText(text)
                    "已输入文本"
                }
                ActionType.BACK -> {
                    device.pressBack()
                    "已返回"
                }
                ActionType.HOME -> {
                    device.pressHome()
                    "已回桌面"
                }
                ActionType.LAUNCH -> {
                    val pkg = action.target?.trim().orEmpty()
                    if (pkg.isEmpty()) return "失败：未指定应用包名"
                    device.launchApp(pkg)
                    "已启动 $pkg"
                }
                ActionType.WAIT -> {
                    val ms = (action.durationMs ?: 1000).coerceIn(200, 5000).toLong()
                    sleepMs(ms)
                    "等待 ${ms}ms"
                }
                ActionType.DONE, ActionType.DONE_REQUEST -> "已完成"
            }
        } catch (exc: Exception) {
            "执行失败：${exc.message ?: exc.javaClass.simpleName}"
        }
    }

    private data class UserActivityOutcome(
        val pauseCount: Int,
        val abortStatus: TaskStatus? = null,
        val abortError: String = "",
        val abortSummary: String = "",
    )

    private fun handleUserActivity(
        startMs: Long,
        budget: TaskBudget,
        currentPauseCount: Int,
        onStatus: (TaskStatus, String) -> Unit,
    ): UserActivityOutcome {
        val snap = runCatching { device.userActivity() }.getOrNull() ?: return UserActivityOutcome(currentPauseCount)
        if (!snap.confirmed || !snap.active) return UserActivityOutcome(currentPauseCount)

        val nextCount = currentPauseCount + 1
        if (nextCount > maxUserPauses) {
            return UserActivityOutcome(
                pauseCount = nextCount,
                abortStatus = TaskStatus.FAILED,
                abortError = "用户连续操作手机达到让位上限（$maxUserPauses 次），任务已停止，请稍后重试",
            )
        }

        onStatus(TaskStatus.PAUSED_BY_USER, "检测到你在操作手机，已让位等待（第 $nextCount 次）")
        while (!cancelRequested.get()) {
            if (clockMs() - startMs >= budget.wallClockTimeoutMs) {
                return UserActivityOutcome(
                    pauseCount = nextCount,
                    abortStatus = TaskStatus.FAILED,
                    abortError = "等待用户操作完成期间超过任务时间上限",
                )
            }
            sleepMs(400L)
            val latest = runCatching { device.userActivity() }.getOrNull() ?: break
            val idleOk = !latest.active && (latest.idleSeconds == null || latest.idleSeconds >= userIdleThresholdSec)
            if (latest.confirmed && idleOk) {
                onStatus(TaskStatus.RUNNING, "你已停手，继续执行任务")
                return UserActivityOutcome(pauseCount = nextCount)
            }
        }
        return UserActivityOutcome(
            pauseCount = nextCount,
            abortStatus = TaskStatus.CANCELLED,
            abortSummary = "任务已取消",
        )
    }

    private fun waitForUserConfirmation(
        taskId: String,
        action: Action,
        fingerprint: String,
        reason: String,
        targetLabel: String,
        startMs: Long,
        budget: TaskBudget,
        listener: RuntimeListener?,
        onWaiting: () -> Unit,
    ): Boolean? {
        val latch = CountDownLatch(1)
        synchronized(confirmLock) {
            confirmDecision.set(null)
            confirmLatch = latch
        }
        val pending = PendingConfirmation(
            taskId = taskId,
            action = action,
            fingerprint = fingerprint,
            reason = reason,
            targetLabel = targetLabel,
        )
        onWaiting()
        listener?.onConfirmationRequired(pending)
        try {
            val remainingMs = (budget.wallClockTimeoutMs - (clockMs() - startMs)).coerceAtLeast(1_000L)
            val signaled = latch.await(remainingMs, TimeUnit.MILLISECONDS)
            return if (!signaled) null else confirmDecision.get()
        } catch (_: InterruptedException) {
            return false
        } finally {
            synchronized(confirmLock) {
                confirmLatch = null
            }
            listener?.onConfirmationCleared()
        }
    }
}
