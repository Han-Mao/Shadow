package com.bluewhale.shadow

import android.Manifest
import android.app.Activity
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.media.projection.MediaProjectionManager
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.widget.Button
import android.widget.EditText
import android.widget.TextView
import android.widget.Toast
import com.bluewhale.shadow.device.ScreenCapture
import com.bluewhale.shadow.device.ShadowAccessibilityService
import com.bluewhale.shadow.endpoint.BridgeHttpServer
import com.bluewhale.shadow.endpoint.DeviceEndpointService
import com.bluewhale.shadow.remote.CoreClient

/**
 * 设备端点页 + 远程指挥。
 *
 * ## 仍然不是聊天界面
 *
 * 路线 B 下**手机不承担编排**：任务由 Shadow Core 负责（Scheduler / Runtime /
 * 风险门禁都在 Core 侧，见 `android/README.md` 的「路线选择」）。这一页没有对话历史、
 * 不做多轮上下文，也从不自己执行动作。
 *
 * ## 但能下命令了
 *
 * 「远程指挥」这一节把指令发给 Core（`POST /tasks`），再轮询 `/tasks/{id}` 显示状态。
 * 补的是原来的一个死胡同：Core 明明跑在旁边的 PC 上，人站在手机前面却必须去动电脑。
 *
 * **两套地址/令牌不要混**（混了的表现是「地址填对了但一直 401」）：
 *   - 「给 Shadow Core 的连接信息」= **Core → 手机**（端点地址 + 端点令牌）
 *   - 「远程指挥」                = **手机 → Core**（Core 地址 + SHADOW_API_TOKEN）
 *
 * 其余部分仍是一张仪表盘，回答三个问题：
 *
 *   1. 权限齐了吗？（辅助功能、屏幕捕获）
 *   2. 端点在跑吗？地址是什么？
 *   3. Core 那边该填哪三行环境变量？
 *
 * 「权限」这块用**跳系统设置 + 回来时自动刷新**，不做状态缓存：
 * 用户可能在设置里开了又关，缓存出来的「已开启」会让他去 Core 那边排查一个
 * 根本不存在的问题。
 */
class MainActivity : Activity() {

    companion object {
        private const val REQUEST_PROJECTION = 1001
        private const val REQUEST_NOTIFICATIONS = 1002
        private const val PREFS = "shadow_endpoint"
        private const val KEY_TOKEN = "token"
        // 「手机 → Core」的配置，与上面「Core → 手机」的 token 是两回事：
        // 上面那串是**端点**的令牌（Core 连进来要用），这里是 **Core** 的令牌
        // （手机下命令要用）。混了的表现是「地址填对了但一直 401」。
        private const val KEY_CORE_URL = "core_url"
        private const val KEY_CORE_TOKEN = "core_token"
        private const val POLL_INTERVAL_MS = 1500L
    }

    private lateinit var accessibilityState: TextView
    private lateinit var projectionState: TextView
    private lateinit var readinessState: TextView
    private lateinit var endpointState: TextView
    private lateinit var endpointAddress: TextView
    private lateinit var endpointUsage: TextView
    private lateinit var toggleButton: Button

    // ---- 远程指挥（手机 → Core）----
    private lateinit var coreUrlInput: EditText
    private lateinit var coreTokenInput: EditText
    private lateinit var commandInput: EditText
    private lateinit var commandState: TextView
    private lateinit var sendButton: Button

    /** 轮询只在主线程调度；`pollToken` 用来**作废上一轮**（连发两条指令时别互相打架）。 */
    private val pollHandler = Handler(Looper.getMainLooper())
    private var pollToken = 0

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)

        accessibilityState = findViewById(R.id.accessibility_state)
        projectionState = findViewById(R.id.projection_state)
        readinessState = findViewById(R.id.readiness_state)
        endpointState = findViewById(R.id.endpoint_state)
        endpointAddress = findViewById(R.id.endpoint_address)
        endpointUsage = findViewById(R.id.endpoint_usage)
        toggleButton = findViewById(R.id.btn_toggle_endpoint)

        coreUrlInput = findViewById(R.id.core_url)
        coreTokenInput = findViewById(R.id.core_token)
        commandInput = findViewById(R.id.command_input)
        commandState = findViewById(R.id.command_state)
        sendButton = findViewById(R.id.btn_send_command)
        loadRemoteConfig()

        findViewById<Button>(R.id.btn_accessibility).setOnClickListener {
            startActivity(Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS))
        }
        findViewById<Button>(R.id.btn_projection).setOnClickListener { requestProjection() }
        toggleButton.setOnClickListener { toggleEndpoint() }
        findViewById<Button>(R.id.btn_copy_usage).setOnClickListener { copyUsage() }
        findViewById<Button>(R.id.btn_test_core).setOnClickListener { testCore() }
        sendButton.setOnClickListener { sendCommand() }

        requestNotificationPermissionIfNeeded()
        refresh()
    }

    override fun onResume() {
        super.onResume()
        // 从系统设置回来时状态会变（用户刚开了辅助功能），每次都重读。
        refresh()
    }

    override fun onPause() {
        super.onPause()
        // 填完地址就直接切走也是常态，别让用户白填。
        saveRemoteConfig()
    }

    override fun onDestroy() {
        // 作废在飞的回调 + 清掉排队的轮询：Activity 都销毁了还往它上面写 TextView
        // 会崩在 `lateinit` 或已经 detach 的 view 上。
        pollToken += 1
        pollHandler.removeCallbacksAndMessages(null)
        super.onDestroy()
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
            toast("没有授权屏幕捕获——没有它 Shadow 看不到屏幕，只能执行动作")
            return
        }
        // 交给服务去建立：Android 14+ 要求 `getMediaProjection()` 之前已经有
        // `mediaProjection` 类型的前台服务在运行，而「进入前台」这件事只有服务
        // 自己能做到（见 `DeviceEndpointService.handleProjection`）。
        // 在这里直接调 `ScreenCapture.start()` 会抛 SecurityException ——
        // 现象就是应用回一句「建立屏幕捕获失败」，而链路上没人说得出原因。
        DeviceEndpointService.startProjection(this, resultCode, data)
        // 服务是「先 startForeground 再建立投屏」，比同步调用慢一步，所以延后刷新。
        toggleButton.postDelayed({ refresh() }, 800)
    }

    private fun requestNotificationPermissionIfNeeded() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) return
        if (checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED) return
        requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), REQUEST_NOTIFICATIONS)
    }

    // ---- 远程指挥（手机 → Core）----

    /**
     * 保存 Core 地址与令牌。
     *
     * 存 SharedPreferences 而不是只放内存：这两个值是「填一次、长期复用」，
     * 每次打开 App 都重填，这个遥控器就等于不能用了。
     */
    private fun saveRemoteConfig() {
        getSharedPreferences(PREFS, MODE_PRIVATE).edit()
            .putString(KEY_CORE_URL, coreUrlInput.text.toString().trim())
            .putString(KEY_CORE_TOKEN, coreTokenInput.text.toString().trim())
            .apply()
    }

    private fun loadRemoteConfig() {
        val prefs = getSharedPreferences(PREFS, MODE_PRIVATE)
        coreUrlInput.setText(prefs.getString(KEY_CORE_URL, "") ?: "")
        coreTokenInput.setText(prefs.getString(KEY_CORE_TOKEN, "") ?: "")
    }

    /**
     * 探活：`/health` 不需要令牌，所以能把「地址通不通」与「令牌对不对」分开验证。
     *
     * 这个按钮的价值就在这一层区分：没有它，第一次失败的 401 会被当成「网不通」，
     * 然后去查 Wi-Fi 和路由器——查半天发现是令牌填错。
     */
    private fun testCore() {
        saveRemoteConfig()
        // View 只能在主线程读，先把值取出来再进后台线程。
        val url = coreUrlInput.text.toString()
        commandState.text = getString(R.string.state_testing_core)
        Thread {
            val result = CoreClient.health(url)
            runOnUiThread { commandState.text = result.message }
        }.start()
    }

    private fun sendCommand() {
        saveRemoteConfig()
        val instruction = commandInput.text.toString().trim()
        if (instruction.isEmpty()) {
            toast(getString(R.string.warn_command_empty))
            return
        }
        val url = coreUrlInput.text.toString()
        val token = coreTokenInput.text.toString()

        sendButton.isEnabled = false
        commandState.text = getString(R.string.state_sending)
        // 网络必须在后台线程：主线程发请求会直接 NetworkOnMainThreadException。
        Thread {
            val result = CoreClient.createTask(url, token, instruction)
            runOnUiThread {
                sendButton.isEnabled = true
                if (result.ok && result.taskId != null) {
                    commandInput.setText("") // 成功才清空；失败留着方便改
                    commandState.text = getString(R.string.state_task_submitted, result.taskId)
                    startPolling(result.taskId)
                } else {
                    commandState.text = result.message
                }
            }
        }.start()
    }

    /**
     * 轮询任务状态。
     *
     * 为什么是轮询而不是长连接：Core 的 `/tasks/{id}` 就是 REST，加推送是另一件事
     * （手机侧还要维护长连接与重连）。1.5 秒一次、到终态即停，对「看着它跑完」
     * 这个场景够用。
     *
     * `pollToken` 用来**作废上一轮**：连发两条指令时，旧的那条不该再把界面
     * 改回它自己的状态。
     */
    private fun startPolling(taskId: String) {
        pollToken += 1
        val mine = pollToken
        pollHandler.postDelayed({ pollOnce(taskId, mine) }, POLL_INTERVAL_MS)
    }

    private fun pollOnce(taskId: String, mine: Int) {
        if (mine != pollToken) return
        val url = coreUrlInput.text.toString()
        val token = coreTokenInput.text.toString()
        Thread {
            val result = CoreClient.status(url, token, taskId)
            runOnUiThread {
                if (mine == pollToken) {
                    val status = result.status
                    commandState.text = getString(
                        R.string.state_task_line,
                        taskId,
                        result.message,
                        status ?: "-"
                    )
                    if (result.ok && status != null && !CoreClient.isTerminal(status)) {
                        pollHandler.postDelayed({ pollOnce(taskId, mine) }, POLL_INTERVAL_MS)
                    }
                }
            }
        }.start()
    }

    // ---- 端点 ----

    private fun toggleEndpoint() {
        if (DeviceEndpointService.isRunning) {
            DeviceEndpointService.stop(this)
            refresh()
            return
        }
        if (!ShadowAccessibilityService.isConnected() && !ScreenCapture.isReady()) {
            // 仍然允许启动（用户可以先把端点起起来、再逐步给权限），但要说清楚。
            toast("还没开辅助功能与屏幕捕获——端点能连上，但任何动作都会失败")
        }
        DeviceEndpointService.start(this, BuildConfig.DEFAULT_ENDPOINT_PORT, token())
        // 前台服务是异步起来的，稍等一下再刷新界面（refresh 会读服务里的真实状态）。
        toggleButton.postDelayed({ refresh() }, 300)
    }

    /** 令牌只在本机生成一次；Core 那边必须填同一串。 */
    private fun token(): String {
        val prefs = getSharedPreferences(PREFS, MODE_PRIVATE)
        prefs.getString(KEY_TOKEN, null)?.let { return it }
        val generated = buildString {
            val alphabet = "abcdefghijkmnpqrstuvwxyz23456789"
            repeat(24) { append(alphabet.random()) }
        }
        prefs.edit().putString(KEY_TOKEN, generated).apply()
        return generated
    }

    private fun copyUsage() {
        val text = usageText()
        val clipboard = getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
        clipboard.setPrimaryClip(ClipData.newPlainText("shadow endpoint", text))
        toast("已复制到剪贴板")
    }

    private fun usageText(): String {
        val address = endpointUrl()
        return "SHADOW_DEVICE_BACKEND=android\n" +
            "SHADOW_ANDROID_BRIDGE_URL=$address\n" +
            "SHADOW_ANDROID_BRIDGE_TOKEN=${token()}"
    }

    private fun endpointUrl(): String = "http://${BridgeHttpServer.lanAddress()}:${BuildConfig.DEFAULT_ENDPOINT_PORT}"

    // ---- 界面刷新 ----

    /**
     * 一站式结论（v4.2 §三 P1 的 SetupWizard）。
     *
     * 逐项状态是给排查用的，这一行是给「能不能开始用」用的——两者都要有：
     * 演示时最怕的是对着两行「未开启 / 已就绪」自己判断，还判断错。
     *
     * 查**三项**，刻意**不查悬浮窗**（审核的建议里列了 Overlay）：
     * 这个应用从不申请 `SYSTEM_ALERT_WINDOW`——设备层只走 AccessibilityService 与
     * MediaProjection（见 `AndroidManifest.xml` 顶部那段「刻意不申请的权限」）。
     * 列一项自己根本不需要的权限，只会让用户去开一个对本应用毫无作用的东西。
     *
     * 「Core 连得上吗」在这里**无法自检**：连接是 Core 主动发起的（手机只是监听）。
     * 能自检的是「端点有没有在监听」——端口被占等原因由
     * `DeviceEndpointService.server?.lastError` 带出来（见 `refresh` 末尾）。
     */
    private fun readinessText(): String {
        val missing = buildList {
            if (!ShadowAccessibilityService.isConnected()) add(getString(R.string.label_accessibility_state))
            if (!ScreenCapture.isReady()) add(getString(R.string.label_projection_state))
        }
        return when {
            missing.isNotEmpty() -> getString(R.string.state_missing_permissions, missing.joinToString("、"))
            !DeviceEndpointService.isRunning -> getString(R.string.state_ready_endpoint_stopped)
            else -> getString(R.string.state_all_ready)
        }
    }

    private fun refresh() {
        readinessState.text = readinessText()
        accessibilityState.text = getString(R.string.label_accessibility_state) + "：" +
            if (ShadowAccessibilityService.isConnected()) getString(R.string.state_ready) else getString(R.string.state_missing)
        projectionState.text = getString(R.string.label_projection_state) + "：" +
            if (ScreenCapture.isReady()) getString(R.string.state_ready) else getString(R.string.state_missing)

        val running = DeviceEndpointService.isRunning
        endpointState.text = getString(R.string.label_endpoint_state) + "：" +
            if (running) getString(R.string.state_running) else getString(R.string.state_stopped)
        endpointAddress.text = getString(R.string.label_endpoint_address) + "：" + endpointUrl() +
            "\n" + getString(R.string.label_endpoint_token) + "：" + token()
        toggleButton.text = getString(
            if (running) R.string.action_stop_endpoint else R.string.action_start_endpoint
        )

        val usage = getString(R.string.hint_endpoint_usage, endpointUrl(), token())
        endpointUsage.text = usage

        // 端点启动失败（端口被占等）时把原因带出来——否则用户只看到「已停止」。
        DeviceEndpointService.server?.lastError?.let { endpointState.append("\n最近一次错误：$it") }
    }

    private fun toast(message: String) {
        Toast.makeText(this, message, Toast.LENGTH_LONG).show()
    }
}
