package com.bluewhale.shadow.remote

import org.json.JSONObject
import java.net.ConnectException
import java.net.HttpURLConnection
import java.net.SocketTimeoutException
import java.net.URL

/**
 * 给 Shadow Core 下指令的最小 HTTP 客户端（路线 B 的「遥控器」）。
 *
 * ## 为什么手机端要能发请求
 *
 * 路线 B 下手机只是**设备端点**，任务由 Core 编排——这是对的（Core 要跑 Scheduler /
 * Runtime / 风险门禁，这些搬不到手机上来，见 `android/README.md`）。但「只能在 PC 上
 * 开浏览器下命令」把使用场景限制死了：人站在手机前面，却要去动电脑。
 *
 * 这个类补的正是那一段：**手机当遥控器**，指令仍然进 Core、仍由 Core 执行，
 * 手机不承担任何编排逻辑。所以它不改变路线 B 的任何前提。
 *
 * ## 为什么手写 HttpURLConnection
 *
 * 本工程**运行时零第三方依赖**是刻意的（见 `app/build.gradle.kts`）：设备端点用
 * `ServerSocket`、JSON 用 `org.json`、权限跳转用平台 Intent。为三个请求引入一个网络库，
 * 会让「能不能在旧机器上构建」多一个变量——收益不匹配。
 *
 * ## 线程
 *
 * 这里**不碰线程也不碰界面**：所有方法都是阻塞的，调用方必须放到后台线程，
 * 否则 Android 会抛 `NetworkOnMainThreadException`。请求结果统一翻译成中文原因，
 * 「连不上」和「令牌不对」在界面上必须能分开——否则用户只会看到「失败了」。
 */
object CoreClient {

    /** 一次请求的结果。`taskId` / `status` 只在查任务时才有意义。 */
    data class Response(
        val ok: Boolean,
        val message: String,
        val taskId: String? = null,
        val status: String? = null,
    )

    private class Raw(val code: Int, val body: String)

    private const val DEFAULT_PORT = 8010

    /**
     * 把用户随手填的地址补成可用的 base url。
     *
     * 允许三种写法：`192.168.1.10`、`192.168.1.10:8010`、`http://192.168.1.10:8010/`。
     * 不补全的话最常见的一次失败是「忘写 http://」，而 `URL()` 抛出的
     * `MalformedURLException: no protocol` 对普通用户等于没说。
     */
    fun normalize(baseUrl: String): String {
        var text = baseUrl.trim()
        if (text.isEmpty()) return ""
        if (!text.startsWith("http://") && !text.startsWith("https://")) {
            text = "http://$text"
        }
        // 只填了 IP 没填端口时补默认端口（Core 默认监听 8010，见 api/server.py）
        val afterScheme = text.substringAfter("://")
        if (!afterScheme.contains(':') && !afterScheme.contains('/')) {
            text = "$text:$DEFAULT_PORT"
        }
        return text.trimEnd('/')
    }

    /** 探活。`/health` 不需要令牌，所以「地址通不通」可以单独验证。 */
    fun health(baseUrl: String): Response {
        val base = normalize(baseUrl)
        if (base.isEmpty()) return Response(false, "先填 Core 地址，例如 192.168.1.10:8010")
        return guard {
            val raw = send(base, "/health", "GET", null, null, 4000)
            if (raw.code in 200..299) {
                Response(true, "Core 在线")
            } else {
                Response(false, "地址通了，但返回 HTTP ${raw.code}——端口可能填到了别的服务")
            }
        }
    }

    /**
     * 提交一个任务。返回的 `taskId` 用来轮询状态。
     *
     * 令牌**可以留空**：Core 没配 `SHADOW_API_TOKEN` 时鉴权是关闭的（局域网试跑常见），
     * 这时强制要求填令牌等于把唯一能用的路径堵死。留空就不发 `Authorization` 头，
     * 由 Core 决定要不要拒——真开了鉴权会回 401，那时再提示填。
     */
    fun createTask(
        baseUrl: String,
        token: String,
        instruction: String,
        deviceSerial: String? = null,
    ): Response {
        val base = normalize(baseUrl)
        if (base.isEmpty()) return Response(false, "先填 Core 地址")
        if (instruction.isBlank()) return Response(false, "指令是空的")

        val payload = JSONObject().put("instruction", instruction.trim())
        if (!deviceSerial.isNullOrBlank()) {
            payload.put("device_serial", deviceSerial.trim())
        }

        return guard {
            val raw = send(base, "/tasks", "POST", token.ifBlank { null }, payload.toString(), 20000)
            when {
                raw.code in 200..299 -> parseTask(raw.body)
                raw.code == 401 || raw.code == 403 ->
                    Response(false, "令牌被拒绝：这里填的令牌要和 Core 的 SHADOW_API_TOKEN 一致")
                raw.code == 422 -> Response(false, "指令被拒（422）：${shorten(raw.body)}")
                else -> Response(false, "Core 拒绝了任务（HTTP ${raw.code}）：${shorten(raw.body)}")
            }
        }
    }

    /** 查一个任务的状态（轮询用）。 */
    fun status(baseUrl: String, token: String, taskId: String): Response {
        val base = normalize(baseUrl)
        if (base.isEmpty()) return Response(false, "先填 Core 地址")
        return guard {
            val raw = send(base, "/tasks/$taskId", "GET", token.ifBlank { null }, null, 6000)
            when {
                raw.code in 200..299 -> parseTask(raw.body, taskId)
                raw.code == 404 -> Response(false, "Core 上找不到这个任务（可能已被清理）", taskId)
                raw.code == 401 || raw.code == 403 ->
                    Response(false, "令牌被拒绝", taskId)
                else -> Response(false, "查询失败（HTTP ${raw.code}）", taskId)
            }
        }
    }

    // ---- 内部 ----

    /**
     * 统一的异常翻译。
     *
     * 三类失败在界面上必须分开说：**连不上**（地址/防火墙/PC 没开）、**超时**、
     * **Core 回了错误**。混成一句「请求失败」，用户唯一能做的就是重试。
     */
    private inline fun guard(block: () -> Response): Response = try {
        block()
    } catch (e: ConnectException) {
        Response(false, "连不上 Core：确认 PC 上 Core 已启动、地址端口正确、手机与 PC 在同一局域网")
    } catch (e: SocketTimeoutException) {
        Response(false, "连接超时：地址可能不通，或被防火墙挡了")
    } catch (e: Exception) {
        Response(false, "请求失败：${e.message ?: e.javaClass.simpleName}")
    }

    private fun send(
        base: String,
        path: String,
        method: String,
        token: String?,
        body: String?,
        timeoutMs: Int,
    ): Raw {
        val conn = URL(base + path).openConnection() as HttpURLConnection
        try {
            conn.requestMethod = method
            conn.connectTimeout = timeoutMs
            conn.readTimeout = timeoutMs
            conn.setRequestProperty("Accept", "application/json")
            if (token != null) {
                conn.setRequestProperty("Authorization", "Bearer $token")
            }
            if (body != null) {
                conn.doOutput = true
                conn.setRequestProperty("Content-Type", "application/json; charset=utf-8")
                conn.outputStream.use { it.write(body.toByteArray(Charsets.UTF_8)) }
            }
            val code = conn.responseCode
            val stream = if (code in 200..299) conn.inputStream else conn.errorStream
            val text = stream?.bufferedReader()?.use { it.readText() }.orEmpty()
            return Raw(code, text)
        } finally {
            conn.disconnect()
        }
    }

    private fun parseTask(body: String, fallbackId: String? = null): Response = try {
        val obj = JSONObject(body)
        val id = obj.optString("id", fallbackId.orEmpty())
        val status = obj.optString("status", "unknown")
        if (id.isBlank()) {
            Response(false, "Core 没有返回任务 id：${shorten(body)}")
        } else {
            Response(true, describeStatus(status), id, status)
        }
    } catch (e: Exception) {
        Response(false, "Core 的响应读不懂：${shorten(body)}", fallbackId)
    }

    private fun shorten(text: String, limit: Int = 160): String {
        val flat = text.replace(Regex("\\s+"), " ").trim()
        return if (flat.length <= limit) flat else flat.take(limit) + "…"
    }

    /** 状态码翻成人话。原始值仍会显示在括号里，排查时不用猜。 */
    fun describeStatus(status: String): String = when (status) {
        "created" -> "已创建"
        "queued" -> "排队中（等设备）"
        "running" -> "正在执行"
        "paused" -> "已暂停"
        "waiting" -> "等你确认"
        "degraded" -> "降级（状态没写进磁盘）"
        "device_unavailable" -> "等设备回来"
        "cancel_requested" -> "正在取消"
        "done" -> "已完成"
        "failed" -> "失败"
        "cancelled" -> "已取消"
        else -> status
    }

    /** 终态：与 `models/task.py` 的 `TERMINAL_STATUSES` 对齐，到了就不用再轮询。 */
    fun isTerminal(status: String): Boolean =
        status == "done" || status == "failed" || status == "cancelled" || status == "degraded"
}
