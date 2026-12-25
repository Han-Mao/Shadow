package com.bluewhale.shadow.core.ports

import com.bluewhale.shadow.core.model.Decision
import com.bluewhale.shadow.core.model.Observation
import com.bluewhale.shadow.core.model.StepLog
import com.bluewhale.shadow.core.model.TaskRecord
import com.bluewhale.shadow.core.model.UserActivitySnapshot

/**
 * 端侧 Core 的端口抽象（依赖倒置）：
 *   - `DevicePort`：屏蔽 Android Accessibility / MediaProjection，单测可注入假设备；
 *   - `ModelPort`：屏蔽云端 VLM / 未来混合模型，支持按配置切换；
 *   - `TaskStorePort`：屏蔽 SQLite / 内存存储。
 */

interface DevicePort {
    fun screenSize(): Pair<Int, Int>
    fun currentFocus(): Pair<String, String>
    fun dumpUiXml(): String
    fun capturePngBytes(): ByteArray
    fun state(): String
    fun userActivity(): UserActivitySnapshot?

    fun tap(x: Int, y: Int)
    fun longPress(x: Int, y: Int, durationMs: Int = 800)
    fun swipe(x1: Int, y1: Int, x2: Int, y2: Int, durationMs: Int = 300)
    fun setText(value: String)
    fun pressBack()
    fun pressHome()
    fun launchApp(packageName: String, activityName: String? = null)
}

interface ModelPort {
    /** 根据当前屏观察与历史步骤，决定下一步动作。 */
    fun decideNextAction(
        instruction: String,
        observation: Observation,
        numberedElements: String,
        history: List<StepLog>,
        hint: String = "",
    ): Decision

    /** 连通性探活，返回可读状态说明。 */
    fun testConnection(): Pair<Boolean, String>
}

interface TaskStorePort {
    fun save(record: TaskRecord)
    fun get(taskId: String): TaskRecord?
    fun listRecent(limit: Int = 30): List<TaskRecord>
    fun clear()
}
