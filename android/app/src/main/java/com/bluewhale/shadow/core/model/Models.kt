package com.bluewhale.shadow.core.model

import java.util.UUID

/**
 * 独立端侧 Core 的领域模型（纯 Kotlin，零 Android Framework 依赖，可直接在 JVM 跑单测）。
 *
 * 与 Python 参考实现保持一致的核心概念（Action / Risk / Observation / Budget / TaskStatus），
 * 同时补齐 V2 审计中指出的两处基础缺口：
 *   1. `ScreenFrame` 默认只在内存持有 PNG 字节（`MEMORY_ONLY`），不再把「文件路径」写死进领域契约；
 *   2. `TaskBudget` 增加 `wallClockTimeoutMs`（墙钟超时），避免慢步骤无限拖挂。
 */

enum class ActionType(val wireName: String) {
    TAP("tap"),
    LONG_PRESS("long_press"),
    SWIPE("swipe"),
    TYPE("type"),
    BACK("back"),
    HOME("home"),
    LAUNCH("launch"),
    WAIT("wait"),
    DONE("done"),
    DONE_REQUEST("done_request");

    val isCompletion: Boolean
        get() = this == DONE || this == DONE_REQUEST

    val isReadOnlyOrPassive: Boolean
        get() = this == WAIT || isCompletion

    companion object {
        fun fromWire(raw: String): ActionType? {
            val normalized = raw.trim().lowercase()
            return entries.firstOrNull { it.wireName == normalized }
        }
    }
}

enum class ActionRisk(val rank: Int, val wireName: String) {
    SAFE(0, "safe"),
    CAUTION(1, "caution"),
    DANGEROUS(2, "dangerous");

    companion object {
        fun strictest(vararg risks: ActionRisk): ActionRisk =
            risks.maxByOrNull { it.rank } ?: SAFE

        fun fromWire(raw: String?): ActionRisk? {
            if (raw.isNullOrBlank()) return null
            val normalized = raw.trim().lowercase()
            return entries.firstOrNull { it.wireName == normalized }
        }
    }
}

data class Point(val x: Double, val y: Double)

data class Action(
    val type: ActionType,
    val target: String? = null,
    val point: Point? = null,
    val elementId: Int? = null,
    val value: String? = null,
    val durationMs: Int? = null,
    val reason: String = "",
    val riskHint: ActionRisk? = null,
) {
    /** 稳定指纹：用于死循环检测与「用户已拒绝的动作不再重复执行」。 */
    fun fingerprint(): String {
        val loc = when {
            elementId != null -> "el#$elementId"
            point != null -> "pt(${point.x.toInt()},${point.y.toInt()})"
            !target.isNullOrBlank() -> "tgt:${target.trim()}"
            else -> ""
        }
        val v = value?.trim().orEmpty()
        return "${type.wireName}|$loc|$v"
    }

    fun shortDescription(): String {
        val parts = mutableListOf(type.wireName)
        when {
            elementId != null -> parts += "#$elementId"
            point != null -> parts += "(${point.x.toInt()},${point.y.toInt()})"
            !target.isNullOrBlank() -> parts += "\"$target\""
        }
        if (!value.isNullOrBlank()) {
            val preview = if (value.length > 24) value.take(24) + "…" else value
            parts += "val=\"$preview\""
        }
        return parts.joinToString(" ")
    }
}

data class Decision(
    val action: Action,
    val thought: String = "",
    val stepDone: Boolean = false,
)

/** 内存态屏幕帧（默认不落盘，避免整屏隐私截图滞留存储）。 */
data class ScreenFrame(
    val pngBytes: ByteArray?,
    val width: Int,
    val height: Int,
) {
    override fun equals(other: Any?): Boolean {
        if (this === other) return true
        if (other !is ScreenFrame) return false
        return width == other.width && height == other.height && pngBytes.contentEquals(other.pngBytes)
    }

    override fun hashCode(): Int {
        var result = pngBytes?.contentHashCode() ?: 0
        result = 31 * result + width
        result = 31 * result + height
        return result
    }
}

data class Observation(
    val step: Int,
    val frame: ScreenFrame,
    val uiTreeXml: String,
    val packageName: String,
    val activityName: String,
    val timestampMs: Long = System.currentTimeMillis(),
)

data class UserActivitySnapshot(
    val confirmed: Boolean,
    val active: Boolean,
    val idleSeconds: Double? = null,
    val foregroundPackage: String? = null,
    val screenLocked: Boolean? = null,
    val reason: String = "",
)

data class TaskBudget(
    val maxActionSteps: Int = 20,
    val maxObservations: Int = 50,
    val maxModelCalls: Int = 30,
    /** 任务总墙钟超时（默认 5 分钟），防止慢步骤或等待无限拖挂。 */
    val wallClockTimeoutMs: Long = 300_000L,
)

enum class TaskStatus(val wireName: String, val label: String, val isTerminal: Boolean) {
    CREATED("created", "已创建", false),
    RUNNING("running", "正在执行", false),
    PAUSED("paused", "已暂停", false),
    PAUSED_BY_USER("paused_by_user", "等你操作完再继续", false),
    WAITING_CONFIRMATION("waiting", "等你确认危险动作", false),
    DONE("done", "已完成", true),
    FAILED("failed", "失败", true),
    CANCELLED("cancelled", "已取消", true);

    companion object {
        fun fromWire(raw: String): TaskStatus =
            entries.firstOrNull { it.wireName == raw } ?: FAILED
    }
}

data class StepLog(
    val step: Int,
    val action: String,
    val thought: String,
    val outcome: String,
    val timestampMs: Long = System.currentTimeMillis(),
)

data class PendingConfirmation(
    val taskId: String,
    val action: Action,
    val fingerprint: String,
    val reason: String,
    val targetLabel: String,
)

data class TaskRecord(
    val id: String = "t_${UUID.randomUUID().toString().replace("-", "").take(10)}",
    val instruction: String,
    val status: TaskStatus = TaskStatus.CREATED,
    val summary: String = "",
    val error: String = "",
    val stepCount: Int = 0,
    val createdAtMs: Long = System.currentTimeMillis(),
    val updatedAtMs: Long = System.currentTimeMillis(),
    val logs: List<StepLog> = emptyList(),
)
