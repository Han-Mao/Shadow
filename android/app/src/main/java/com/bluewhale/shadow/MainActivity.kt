package com.bluewhale.shadow

import android.Manifest
import android.app.Activity
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.graphics.drawable.GradientDrawable
import android.media.projection.MediaProjectionManager
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.view.View
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import com.bluewhale.shadow.core.StandaloneContainer
import com.bluewhale.shadow.core.model.PendingConfirmation
import com.bluewhale.shadow.core.model.TaskRecord
import com.bluewhale.shadow.core.model.TaskStatus
import com.bluewhale.shadow.core.runtime.StandaloneTaskManager
import com.bluewhale.shadow.core.vision.VlmConfig
import com.bluewhale.shadow.device.ScreenCapture
import com.bluewhale.shadow.device.ShadowAccessibilityService
import com.bluewhale.shadow.endpoint.BridgeHttpServer
import com.bluewhale.shadow.endpoint.DeviceEndpointService
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * Shadow 主界面（方案一：独立端侧 Core + 直连云端 VLM）。
 *
 * - 主模式：无需 PC / ADB，在手机本机运行 `StandaloneTaskManager`（调度、风险门禁、
 *   用户活动让位、SQLite 历史），直接调用用户配置的 OpenAI 兼容云端 VLM 接口；
 * - 危险动作：触发 `RiskGate` APPROVE 档时展示确认面板，等待用户批准或拒绝换策略；
 * - 兼容模式：底部保留可折叠的「PC 联调设备端点（路线 B）」，方便联调与对比。
 */
class MainActivity : Activity(), StandaloneTaskManager.Observer {

    companion object {
        private const val REQUEST_PROJECTION = 1001
        private const val REQUEST_NOTIFICATIONS = 1002
        private const val PREFS_ENDPOINT = "shadow_endpoint"
        private const val KEY_TOKEN = "token"
    }

    private lateinit var taskManager: StandaloneTaskManager

    // ---- 独立模式 UI ----
    private lateinit var readinessState: TextView
    private lateinit var confirmationPanel: LinearLayout
    private lateinit var confirmationDetail: TextView
    private lateinit var commandInput: EditText
    private lateinit var runTaskButton: Button
    private lateinit var pauseResumeButton: Button
    private lateinit var cancelTaskButton: Button
    private lateinit var taskState: TextView
    private lateinit var taskLogs: TextView

    private lateinit var vlmBaseUrlInput: EditText
    private lateinit var vlmApiKeyInput: EditText
    private lateinit var vlmModelInput: EditText
    private lateinit var noScreenshotCheck: CheckBox
    private lateinit var vlmTestState: TextView

    private lateinit var accessibilityState: TextView
    private lateinit var projectionState: TextView
    private lateinit var historyList: TextView

    // ---- 可选调试：局域网设备端点（路线 B）----
    private lateinit var legacyEndpointPanel: LinearLayout
    private lateinit var endpointState: TextView
    private lateinit var endpointAddress: TextView
    private lateinit var endpointUsage: TextView
    private lateinit var toggleEndpointButton: Button

    private val timeFormat = SimpleDateFormat("MM-dd HH:mm:ss", Locale.getDefault())

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)

        taskManager = StandaloneContainer.taskManager(this)

        readinessState = findViewById(R.id.readiness_state)
        confirmationPanel = findViewById(R.id.confirmation_panel)
        confirmationDetail = findViewById(R.id.confirmation_detail)
        commandInput = findViewById(R.id.command_input)
        runTaskButton = findViewById(R.id.btn_run_task)
        pauseResumeButton = findViewById(R.id.btn_pause_resume)
        cancelTaskButton = findViewById(R.id.btn_cancel_task)
        taskState = findViewById(R.id.task_state)
        taskLogs = findViewById(R.id.task_logs)

        vlmBaseUrlInput = findViewById(R.id.vlm_base_url)
        vlmApiKeyInput = findViewById(R.id.vlm_api_key)
        vlmModelInput = findViewById(R.id.vlm_model)
        noScreenshotCheck = findViewById(R.id.chk_no_screenshot)
        vlmTestState = findViewById(R.id.vlm_test_state)

        accessibilityState = findViewById(R.id.accessibility_state)
        projectionState = findViewById(R.id.projection_state)
        historyList = findViewById(R.id.history_list)

        legacyEndpointPanel = findViewById(R.id.legacy_endpoint_panel)
        endpointState = findViewById(R.id.endpoint_state)
        endpointAddress = findViewById(R.id.endpoint_address)
        endpointUsage = findViewById(R.id.endpoint_usage)
        toggleEndpointButton = findViewById(R.id.btn_toggle_endpoint)

        loadVlmInputs()

        runTaskButton.setOnClickListener { startStandaloneTask() }
        pauseResumeButton.setOnClickListener { togglePauseResume() }
        cancelTaskButton.setOnClickListener { taskManager.cancel() }
        findViewById<Button>(R.id.btn_approve_action).setOnClickListener { taskManager.confirm(true) }
        findViewById<Button>(R.id.btn_reject_action).setOnClickListener { taskManager.confirm(false) }
        findViewById<Button>(R.id.btn_test_vlm).setOnClickListener { testVlmConnection() }
        findViewById<Button>(R.id.btn_accessibility).setOnClickListener {
            startActivity(Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS))
        }
        findViewById<Button>(R.id.btn_projection).setOnClickListener { requestProjection() }
        findViewById<Button>(R.id.btn_clear_history).setOnClickListener {
            taskManager.clearHistory()
            refreshHistory()
        }
        findViewById<Button>(R.id.btn_toggle_legacy).setOnClickListener {
            legacyEndpointPanel.visibility =
                if (legacyEndpointPanel.visibility == View.VISIBLE) View.GONE else View.VISIBLE
        }
        toggleEndpointButton.setOnClickListener { toggleEndpoint() }
        findViewById<Button>(R.id.btn_copy_usage).setOnClickListener { copyUsage() }

        requestNotificationPermissionIfNeeded()
        taskManager.addObserver(this)
        refresh()
    }

    override fun onResume() {
        super.onResume()
        refresh()
    }

    override fun onPause() {
        super.onPause()
        saveVlmInputs()
    }

    override fun onDestroy() {
        taskManager.removeObserver(this)
        super.onDestroy()
    }

    // ---- StandaloneTaskManager.Observer ----

    override fun onTaskUpdated(record: TaskRecord) {
        runOnUiThread {
            renderTask(record)
            if (record.status.isTerminal) {
                refreshHistory()
            }
        }
    }

    override fun onConfirmationChanged(pending: PendingConfirmation?) {
        runOnUiThread {
            if (pending == null) {
                confirmationPanel.visibility = View.GONE
            } else {
                confirmationPanel.visibility = View.VISIBLE
                val targetInfo = pending.targetLabel.takeIf { it.isNotBlank() }?.let { "\n目标控件：$it" }.orEmpty()
                confirmationDetail.text =
                    "待执行动作：${pending.action.shortDescription()}$targetInfo\n风险原因：${pending.reason}"
            }
        }
    }

    // ---- 独立模式操作 ----

    private fun loadVlmInputs() {
        val cfg = StandaloneContainer.loadVlmConfig(this)
        vlmBaseUrlInput.setText(cfg.baseUrl)
        vlmApiKeyInput.setText(cfg.apiKey)
        vlmModelInput.setText(cfg.model)
        noScreenshotCheck.isChecked = cfg.noScreenshot
    }

    private fun saveVlmInputs(): VlmConfig {
        val cfg = VlmConfig(
            baseUrl = vlmBaseUrlInput.text.toString().trim().ifEmpty { VlmConfig.DEFAULT_BASE_URL },
            apiKey = vlmApiKeyInput.text.toString().trim(),
            model = vlmModelInput.text.toString().trim().ifEmpty { VlmConfig.DEFAULT_MODEL },
            noScreenshot = noScreenshotCheck.isChecked,
        )
        StandaloneContainer.saveVlmConfig(this, cfg)
        return cfg
    }

    private fun testVlmConnection() {
        val cfg = saveVlmInputs()
        vlmTestState.visibility = View.VISIBLE
        if (cfg.apiKey.isBlank()) {
            vlmTestState.setTextColor(Color.parseColor("#F5B74F"))
            vlmTestState.text = getString(R.string.warn_vlm_key_empty)
            return
        }
        vlmTestState.setTextColor(Color.parseColor("#94A6B2"))
        vlmTestState.text = getString(R.string.state_testing_vlm)
        Thread {
            val (ok, msg) = StandaloneContainer.vlmClient(this).testConnection()
            runOnUiThread {
                vlmTestState.setTextColor(Color.parseColor(if (ok) "#3AD1A7" else "#FF7A85"))
                vlmTestState.text = (if (ok) "● " else "● ") + msg
                refreshReadiness()
            }
        }.start()
    }

    private fun startStandaloneTask() {
        val cfg = saveVlmInputs()
        val instruction = commandInput.text.toString().trim()
        if (instruction.isEmpty()) {
            toast(getString(R.string.warn_command_empty))
            return
        }
        if (cfg.apiKey.isBlank()) {
            toast(getString(R.string.warn_vlm_key_empty))
            return
        }
        if (!ShadowAccessibilityService.isConnected()) {
            toast("请先开启辅助功能服务，否则 Shadow 无法读取界面与执行点击")
            return
        }
        if (!cfg.noScreenshot && !ScreenCapture.isReady()) {
            toast("尚未授权屏幕捕获（可先授权投屏，或勾选「无图隐私模式」仅用 UI 树运行）")
            return
        }
        if (taskManager.isRunning()) {
            toast(getString(R.string.warn_task_already_running))
            return
        }

        val created = taskManager.submit(instruction)
        if (created != null) {
            commandInput.setText("")
            renderTask(created)
        }
    }

    private fun togglePauseResume() {
        val current = taskManager.currentTask() ?: return
        if (current.status == TaskStatus.PAUSED) {
            taskManager.resume()
        } else if (!current.status.isTerminal) {
            taskManager.pause()
        }
    }

    private fun renderTask(record: TaskRecord?) {
        if (record == null) {
            taskState.text = getString(R.string.state_idle)
            taskLogs.text = ""
            taskLogs.visibility = View.GONE
            runTaskButton.isEnabled = true
            pauseResumeButton.isEnabled = false
            cancelTaskButton.isEnabled = false
            return
        }
        val active = !record.status.isTerminal
        runTaskButton.isEnabled = !active
        pauseResumeButton.isEnabled = active
        pauseResumeButton.text = getString(
            if (record.status == TaskStatus.PAUSED) R.string.action_resume_task else R.string.action_pause_task
        )
        cancelTaskButton.isEnabled = active

        val detail = buildString {
            append("任务 ").append(record.id).append(" · ").append(record.instruction)
            append("\n状态：").append(record.status.label).append("（已执行 ").append(record.stepCount).append(" 步）")
            if (record.summary.isNotBlank()) append("\n进展：").append(record.summary)
            if (record.error.isNotBlank()) append("\n错误：").append(record.error)
        }
        taskState.text = detail

        if (record.logs.isEmpty()) {
            taskLogs.visibility = View.GONE
        } else {
            taskLogs.visibility = View.VISIBLE
            taskLogs.text = record.logs.takeLast(8).joinToString("\n") { log ->
                "#${log.step}  ${log.action}  →  ${log.outcome}"
            }
        }
    }

    private fun refreshHistory() {
        val records = runCatching { taskManager.recentHistory(10) }.getOrDefault(emptyList())
        if (records.isEmpty()) {
            historyList.text = getString(R.string.state_history_empty)
            return
        }
        historyList.text = records.joinToString("\n\n") { rec ->
            val ts = timeFormat.format(Date(rec.updatedAtMs))
            val tail = rec.error.ifBlank { rec.summary }
            "[$ts] [${rec.status.label}] ${rec.instruction}" +
                if (tail.isNotBlank()) "\n  $tail" else ""
        }
    }

    // ---- 权限 ----

    private fun requestProjection() {
        val manager = getSystemService(Context.MEDIA_PROJECTION_SERVICE) as MediaProjectionManager
        @Suppress("DEPRECATION")
        startActivityForResult(manager.createScreenCaptureIntent(), REQUEST_PROJECTION)
    }

    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        if (requestCode != REQUEST_PROJECTION) return
        if (resultCode != RESULT_OK || data == null) {
            toast("没有授权屏幕捕获——未开启无图模式时 Shadow 看不到屏幕画面")
            return
        }
        DeviceEndpointService.startProjection(this, resultCode, data)
        runTaskButton.postDelayed({ refresh() }, 800)
    }

    private fun requestNotificationPermissionIfNeeded() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) return
        if (checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED) return
        requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), REQUEST_NOTIFICATIONS)
    }

    // ---- 可选调试：局域网设备端点（路线 B）----

    private fun toggleEndpoint() {
        if (DeviceEndpointService.isRunning) {
            DeviceEndpointService.stop(this)
            refresh()
            return
        }
        DeviceEndpointService.start(this, BuildConfig.DEFAULT_ENDPOINT_PORT, endpointToken())
        toggleEndpointButton.postDelayed({ refresh() }, 300)
    }

    private fun endpointToken(): String {
        val prefs = getSharedPreferences(PREFS_ENDPOINT, MODE_PRIVATE)
        prefs.getString(KEY_TOKEN, null)?.let { return it }
        val generated = buildString {
            val alphabet = "abcdefghijkmnpqrstuvwxyz23456789"
            repeat(24) { append(alphabet.random()) }
        }
        prefs.edit().putString(KEY_TOKEN, generated).apply()
        return generated
    }

    private fun copyUsage() {
        val address = endpointUrl()
        val text = "SHADOW_DEVICE_BACKEND=android\n" +
            "SHADOW_ANDROID_BRIDGE_URL=$address\n" +
            "SHADOW_ANDROID_BRIDGE_TOKEN=${endpointToken()}"
        val clipboard = getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
        clipboard.setPrimaryClip(ClipData.newPlainText("shadow endpoint", text))
        toast("已复制到剪贴板")
    }

    private fun endpointUrl(): String =
        "http://${BridgeHttpServer.lanAddress()}:${BuildConfig.DEFAULT_ENDPOINT_PORT}"

    // ---- 界面刷新 ----

    private fun applyBadgeStyle(view: TextView, ready: Boolean) {
        val density = resources.displayMetrics.density
        val bg = GradientDrawable().apply {
            shape = GradientDrawable.RECTANGLE
            cornerRadius = 12f * density
            setColor(Color.parseColor(if (ready) "#1D10A37F" else "#292011"))
            setStroke((1f * density).toInt().coerceAtLeast(1), Color.parseColor(if (ready) "#4D10A37F" else "#55F5B74F"))
        }
        view.background = bg
        view.setTextColor(Color.parseColor(if (ready) "#3AD1A7" else "#F5B74F"))
    }

    private fun refreshReadiness() {
        val cfg = StandaloneContainer.loadVlmConfig(this)
        val missing = buildList {
            if (!ShadowAccessibilityService.isConnected()) add(getString(R.string.label_accessibility_state))
            if (!cfg.noScreenshot && !ScreenCapture.isReady()) add(getString(R.string.label_projection_state))
        }
        val ready = missing.isEmpty() && cfg.apiKey.isNotBlank()
        applyBadgeStyle(readinessState, ready)
        readinessState.text = when {
            missing.isNotEmpty() -> "●  " + getString(R.string.state_missing_permissions, missing.joinToString("、"))
            cfg.apiKey.isBlank() -> "●  " + getString(R.string.state_missing_vlm_key)
            else -> "●  " + getString(R.string.state_standalone_ready)
        }
    }

    private fun refresh() {
        refreshReadiness()
        val accOk = ShadowAccessibilityService.isConnected()
        accessibilityState.text = getString(R.string.label_accessibility_state) + "\n" +
            (if (accOk) "● 已就绪" else "○ 未开启")
        accessibilityState.setTextColor(Color.parseColor(if (accOk) "#3AD1A7" else "#F1F5F8"))

        val projOk = ScreenCapture.isReady()
        projectionState.text = getString(R.string.label_projection_state) + "\n" +
            (if (projOk) "● 已就绪" else "○ 未开启")
        projectionState.setTextColor(Color.parseColor(if (projOk) "#3AD1A7" else "#F1F5F8"))

        val running = DeviceEndpointService.isRunning
        endpointState.text = getString(R.string.label_endpoint_state) + "：" +
            if (running) getString(R.string.state_running) else getString(R.string.state_stopped)
        endpointAddress.text = getString(R.string.label_endpoint_address) + "：" + endpointUrl() +
            "\n" + getString(R.string.label_endpoint_token) + "：" + endpointToken()
        toggleEndpointButton.text = getString(
            if (running) R.string.action_stop_endpoint else R.string.action_start_endpoint
        )
        endpointUsage.text = getString(R.string.hint_endpoint_usage, endpointUrl(), endpointToken())
        DeviceEndpointService.server?.lastError?.let { endpointState.append("\n最近一次错误：$it") }

        renderTask(taskManager.currentTask())
        onConfirmationChanged(taskManager.pendingConfirmation())
        refreshHistory()
    }

    private fun toast(message: String) {
        Toast.makeText(this, message, Toast.LENGTH_LONG).show()
    }
}
