package com.bluewhale.shadow.core.runtime

import com.bluewhale.shadow.core.model.PendingConfirmation
import com.bluewhale.shadow.core.model.TaskBudget
import com.bluewhale.shadow.core.model.TaskRecord
import com.bluewhale.shadow.core.model.TaskStatus
import com.bluewhale.shadow.core.ports.DevicePort
import com.bluewhale.shadow.core.ports.ModelPort
import com.bluewhale.shadow.core.ports.TaskStorePort
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.Executors

/**
 * 独立端侧任务管理器：负责在单台手机上串行执行任务、驱动状态回调与历史持久化。
 */
class StandaloneTaskManager(
    private val device: DevicePort,
    private val model: ModelPort,
    private val store: TaskStorePort,
) {
    interface Observer {
        fun onTaskUpdated(record: TaskRecord)
        fun onConfirmationChanged(pending: PendingConfirmation?)
    }

    private val worker = Executors.newSingleThreadExecutor { r ->
        Thread(r, "shadow-standalone-worker").apply { isDaemon = true }
    }
    private val observers = CopyOnWriteArrayList<Observer>()

    @Volatile private var activeRuntime: StandaloneAgentRuntime? = null
    @Volatile private var activeRecord: TaskRecord? = null
    @Volatile private var activeConfirmation: PendingConfirmation? = null

    fun addObserver(observer: Observer) {
        observers += observer
        activeRecord?.let { observer.onTaskUpdated(it) }
        observer.onConfirmationChanged(activeConfirmation)
    }

    fun removeObserver(observer: Observer) {
        observers -= observer
    }

    fun currentTask(): TaskRecord? = activeRecord
    fun pendingConfirmation(): PendingConfirmation? = activeConfirmation
    fun isRunning(): Boolean = activeRecord?.status?.isTerminal == false

    fun submit(instruction: String, budget: TaskBudget = TaskBudget()): TaskRecord? {
        val text = instruction.trim()
        if (text.isEmpty() || isRunning()) return null

        val record = TaskRecord(instruction = text, status = TaskStatus.CREATED)
        activeRecord = record
        store.save(record)
        notifyTask(record)

        val runtime = StandaloneAgentRuntime(device = device, model = model)
        activeRuntime = runtime

        worker.execute {
            val finalRecord = runtime.run(
                initialRecord = record,
                budget = budget,
                listener = object : RuntimeListener {
                    override fun onUpdate(record: TaskRecord) {
                        activeRecord = record
                        runCatching { store.save(record) }
                        notifyTask(record)
                    }

                    override fun onConfirmationRequired(confirmation: PendingConfirmation) {
                        activeConfirmation = confirmation
                        notifyConfirmation(confirmation)
                    }

                    override fun onConfirmationCleared() {
                        activeConfirmation = null
                        notifyConfirmation(null)
                    }
                },
            )
            activeRecord = finalRecord
            activeConfirmation = null
            activeRuntime = null
            runCatching { store.save(finalRecord) }
            notifyConfirmation(null)
            notifyTask(finalRecord)
        }
        return record
    }

    fun pause() {
        activeRuntime?.requestPause()
    }

    fun resume() {
        activeRuntime?.requestResume()
    }

    fun cancel() {
        activeRuntime?.requestCancel()
    }

    fun confirm(approved: Boolean) {
        activeRuntime?.resolveConfirmation(approved)
    }

    fun recentHistory(limit: Int = 20): List<TaskRecord> = store.listRecent(limit)

    fun clearHistory() {
        store.clear()
    }

    private fun notifyTask(record: TaskRecord) {
        observers.forEach { runCatching { it.onTaskUpdated(record) } }
    }

    private fun notifyConfirmation(pending: PendingConfirmation?) {
        observers.forEach { runCatching { it.onConfirmationChanged(pending) } }
    }
}
