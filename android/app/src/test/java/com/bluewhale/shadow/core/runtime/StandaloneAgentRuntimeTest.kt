package com.bluewhale.shadow.core.runtime

import com.bluewhale.shadow.core.model.Action
import com.bluewhale.shadow.core.model.ActionRisk
import com.bluewhale.shadow.core.model.ActionType
import com.bluewhale.shadow.core.model.Decision
import com.bluewhale.shadow.core.model.Observation
import com.bluewhale.shadow.core.model.PendingConfirmation
import com.bluewhale.shadow.core.model.StepLog
import com.bluewhale.shadow.core.model.TaskBudget
import com.bluewhale.shadow.core.model.TaskRecord
import com.bluewhale.shadow.core.model.TaskStatus
import com.bluewhale.shadow.core.model.UserActivitySnapshot
import com.bluewhale.shadow.core.ports.DevicePort
import com.bluewhale.shadow.core.ports.ModelPort
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.concurrent.atomic.AtomicLong

class StandaloneAgentRuntimeTest {

    private class FakeDevice(
        var xml: String = """
            <hierarchy rotation="0">
              <node text="设置" resource-id="id/settings" class="android.widget.Button" package="com.demo" clickable="true" enabled="true" scrollable="false" bounds="[100,100][300,200]" />
              <node text="立即购买" resource-id="id/buy" class="android.widget.Button" package="com.demo" clickable="true" enabled="true" scrollable="false" bounds="[100,300][300,400]" />
            </hierarchy>
        """.trimIndent(),
    ) : DevicePort {
        val actions = mutableListOf<String>()
        var activityQueue = ArrayDeque<UserActivitySnapshot>()

        override fun screenSize() = 1080 to 2400
        override fun currentFocus() = "com.demo" to ".Main"
        override fun dumpUiXml() = xml
        override fun capturePngBytes() = byteArrayOf(0x89.toByte(), 0x50)
        override fun state() = "device"
        override fun userActivity(): UserActivitySnapshot? =
            if (activityQueue.isNotEmpty()) activityQueue.removeFirst() else UserActivitySnapshot(true, false, 10.0)

        override fun tap(x: Int, y: Int) { actions += "tap($x,$y)" }
        override fun longPress(x: Int, y: Int, durationMs: Int) { actions += "long($x,$y)" }
        override fun swipe(x1: Int, y1: Int, x2: Int, y2: Int, durationMs: Int) { actions += "swipe" }
        override fun setText(value: String) { actions += "type($value)" }
        override fun pressBack() { actions += "back" }
        override fun pressHome() { actions += "home" }
        override fun launchApp(packageName: String, activityName: String?) { actions += "launch($packageName)" }
    }

    private class ScriptedModel(vararg decisions: Decision) : ModelPort {
        private val queue = ArrayDeque(decisions.toList())
        val hints = mutableListOf<String>()

        override fun decideNextAction(
            instruction: String,
            observation: Observation,
            numberedElements: String,
            history: List<StepLog>,
            hint: String,
        ): Decision {
            hints += hint
            return if (queue.isNotEmpty()) queue.removeFirst() else Decision(Action(ActionType.DONE), "结束")
        }

        override fun testConnection() = true to "ok"
    }

    @Test
    fun executes_tap_then_completes() {
        val device = FakeDevice()
        val model = ScriptedModel(
            Decision(Action(ActionType.TAP, elementId = 1), "点击设置"),
            Decision(Action(ActionType.DONE), "已进入设置页"),
        )
        val runtime = StandaloneAgentRuntime(device, model, sleepMs = {}, postActionSettleMs = 0L)
        val result = runtime.run(TaskRecord(instruction = "打开设置"))

        assertEquals(TaskStatus.DONE, result.status)
        assertEquals(listOf("tap(200,150)"), device.actions)
        assertEquals(1, result.stepCount)
    }

    @Test
    fun dangerous_action_waits_for_confirmation_and_respects_rejection() {
        val device = FakeDevice()
        val model = ScriptedModel(
            Decision(Action(ActionType.TAP, elementId = 2, riskHint = ActionRisk.SAFE), "点立即购买"),
            Decision(Action(ActionType.DONE), "用户拒绝，结束任务"),
        )
        val runtime = StandaloneAgentRuntime(device, model, sleepMs = {}, postActionSettleMs = 0L)
        var prompted: PendingConfirmation? = null

        val result = runtime.run(
            TaskRecord(instruction = "下单"),
            listener = object : RuntimeListener {
                override fun onUpdate(record: TaskRecord) {}
                override fun onConfirmationRequired(confirmation: PendingConfirmation) {
                    prompted = confirmation
                    // 模拟用户点击「拒绝并换策略」
                    runtime.resolveConfirmation(false)
                }
                override fun onConfirmationCleared() {}
            },
        )

        assertTrue("应触发危险动作确认", prompted != null)
        assertEquals(TaskStatus.DONE, result.status)
        assertTrue("被拒绝的危险动作绝不能执行", device.actions.isEmpty())
        assertTrue("拒绝后应提示模型换策略", model.hints.last().contains("拒绝"))
    }

    @Test
    fun pauses_when_user_is_active_and_resumes_when_idle() {
        val device = FakeDevice().apply {
            activityQueue.addLast(UserActivitySnapshot(confirmed = true, active = true, idleSeconds = 0.2))
            activityQueue.addLast(UserActivitySnapshot(confirmed = true, active = false, idleSeconds = 3.0))
        }
        val model = ScriptedModel(Decision(Action(ActionType.DONE), "完成"))
        val statuses = mutableListOf<TaskStatus>()

        val runtime = StandaloneAgentRuntime(device, model, sleepMs = {}, postActionSettleMs = 0L)
        val result = runtime.run(
            TaskRecord(instruction = "后台执行"),
            listener = object : RuntimeListener {
                override fun onUpdate(record: TaskRecord) { statuses += record.status }
                override fun onConfirmationRequired(confirmation: PendingConfirmation) {}
                override fun onConfirmationCleared() {}
            },
        )

        assertEquals(TaskStatus.DONE, result.status)
        assertTrue("应在用户活动时进入 PAUSED_BY_USER", TaskStatus.PAUSED_BY_USER in statuses)
    }

    @Test
    fun fails_cleanly_when_wall_clock_timeout_exceeded() {
        val clock = AtomicLong(1000L)
        val device = FakeDevice()
        val model = ScriptedModel(
            Decision(Action(ActionType.TAP, elementId = 1), "step1"),
            Decision(Action(ActionType.TAP, elementId = 1), "step2"),
        )
        val runtime = StandaloneAgentRuntime(
            device = device,
            model = model,
            clockMs = { clock.addAndGet(5_000L) },
            sleepMs = {},
            postActionSettleMs = 0L,
        )

        val result = runtime.run(
            TaskRecord(instruction = "超时测试"),
            budget = TaskBudget(wallClockTimeoutMs = 10_000L),
        )

        assertEquals(TaskStatus.FAILED, result.status)
        assertTrue("失败原因应明确说明墙钟超时", result.error.contains("墙钟时间上限"))
    }
}
