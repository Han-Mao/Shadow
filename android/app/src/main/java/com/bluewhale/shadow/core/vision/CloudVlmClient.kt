package com.bluewhale.shadow.core.vision

import com.bluewhale.shadow.core.model.Action
import com.bluewhale.shadow.core.model.ActionRisk
import com.bluewhale.shadow.core.model.ActionType
import com.bluewhale.shadow.core.model.Decision
import com.bluewhale.shadow.core.model.Observation
import com.bluewhale.shadow.core.model.Point
import com.bluewhale.shadow.core.model.StepLog
import com.bluewhale.shadow.core.ports.ModelPort
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL
import java.util.Base64
import java.util.concurrent.ConcurrentHashMap

/**
 * 云端 OpenAI 兼容 VLM 客户端（方案一的 `ModelPort` 默认实现）。
 *
 * 吸收 Python 侧 `vision/vlm.py` 与 `privacy/egress.py` 的全部经验：
 *   - `VlmNetworkException` 与 `VlmParseException` 严格分离；
 *   - 按 `(baseUrl, model)` 隔离结构化输出降级缓存；
 *   - `noScreenshot = true` 时直接不编码截图，并在发包前做 `assertOutbound` 兜底断言；
 *   - 408/409/425/429/5xx 自动指数退避重试，401/403 立即失败不白耗配额。
 */

data class VlmConfig(
    val baseUrl: String = DEFAULT_BASE_URL,
    val apiKey: String = "",
    val model: String = DEFAULT_MODEL,
    val noScreenshot: Boolean = false,
    val timeoutMs: Int = 60_000,
    val maxAttempts: Int = 3,
    val maxTokens: Int = 1024,
) {
    val normalizedBaseUrl: String
        get() = baseUrl.trim().trimEnd('/').ifEmpty { DEFAULT_BASE_URL }

    companion object {
        const val DEFAULT_BASE_URL = "https://api.openai.com/v1"
        const val DEFAULT_MODEL = "gpt-4o"
    }
}

open class VlmException(message: String, cause: Throwable? = null) : RuntimeException(message, cause)
class VlmNetworkException(message: String, cause: Throwable? = null) : VlmException(message, cause)
class VlmParseException(message: String, cause: Throwable? = null) : VlmException(message, cause)
class EgressBlockedException(message: String) : RuntimeException(message)

interface HttpTransport {
    fun request(
        url: String,
        method: String,
        headers: Map<String, String>,
        body: String?,
        timeoutMs: Int,
    ): HttpResult
}

data class HttpResult(val statusCode: Int, val body: String)

object UrlConnectionTransport : HttpTransport {
    override fun request(
        url: String,
        method: String,
        headers: Map<String, String>,
        body: String?,
        timeoutMs: Int,
    ): HttpResult {
        val conn = URL(url).openConnection() as HttpURLConnection
        try {
            conn.requestMethod = method
            conn.connectTimeout = timeoutMs
            conn.readTimeout = timeoutMs
            headers.forEach { (k, v) -> conn.setRequestProperty(k, v) }
            if (body != null) {
                conn.doOutput = true
                conn.outputStream.use { it.write(body.toByteArray(Charsets.UTF_8)) }
            }
            val code = conn.responseCode
            val stream = if (code in 200..299) conn.inputStream else conn.errorStream
            val text = stream?.bufferedReader(Charsets.UTF_8)?.use { it.readText() }.orEmpty()
            return HttpResult(code, text)
        } finally {
            conn.disconnect()
        }
    }
}

class CloudVlmClient(
    private val configProvider: () -> VlmConfig,
    private val transport: HttpTransport = UrlConnectionTransport,
) : ModelPort {

    constructor(config: VlmConfig, transport: HttpTransport = UrlConnectionTransport) : this(
        configProvider = { config },
        transport = transport,
    )

    companion object {
        private val RETRYABLE_CODES = setOf(408, 409, 425, 429, 500, 502, 503, 504)
        private val SCHEMA_REJECTION_HINTS = listOf("response_format", "json_schema", "structured", "schema")
        private val CODE_BLOCK_REGEX = Regex("""```(?:json)?\s*([\s\S]*?)```""")

        /** 按 (baseUrl, model) 缓存是否支持 response_format: json_schema。 */
        private val structuredSupport = ConcurrentHashMap<Pair<String, String>, Boolean>()

        fun resetStructuredCache() {
            structuredSupport.clear()
        }

        fun extractJsonObject(text: String): Map<String, Any?> {
            if (text.isBlank()) throw VlmParseException("VLM 返回内容为空")
            val candidates = mutableListOf<String>()
            for (m in CODE_BLOCK_REGEX.findAll(text)) {
                candidates += m.groupValues[1].trim()
            }
            candidates += text.trim()
            val start = text.indexOf('{')
            val end = text.lastIndexOf('}')
            if (start != -1 && end > start) {
                candidates += text.substring(start, end + 1)
            }
            for (candidate in candidates) {
                if (candidate.isEmpty()) continue
                val parsed = runCatching { SimpleJson.parseObject(candidate) }.getOrNull()
                if (parsed != null) return parsed
            }
            throw VlmParseException("无法从 VLM 响应中解析 JSON 对象: ${text.take(200)}")
        }

        @Suppress("UNCHECKED_CAST")
        fun parseDecision(data: Map<String, Any?>): Decision {
            val rawType = (data["action_type"] as? String)?.trim().orEmpty()
            if (rawType.isEmpty()) throw VlmParseException("VLM 未返回 action_type")
            var actionType = ActionType.fromWire(rawType)
                ?: throw VlmParseException("VLM 返回未知 action_type: $rawType")

            if (data["done"] == true && !actionType.isCompletion) {
                actionType = ActionType.DONE
            }

            val elementId = parseElementId(data["element_id"])
            val rawTarget = data["target"]
            var targetText: String? = null
            var point: Point? = null
            when (rawTarget) {
                is String -> targetText = rawTarget.takeIf { it.isNotBlank() }
                is Map<*, *> -> {
                    val x = (rawTarget["x"] as? Number)?.toDouble()
                    val y = (rawTarget["y"] as? Number)?.toDouble()
                    if (x != null && y != null) point = Point(x, y)
                }
            }

            val value = data["value"]?.toString()?.takeIf { it.isNotEmpty() }
            val thought = (data["thought"] as? String).orEmpty()
            val riskHint = ActionRisk.fromWire(
                (data["risk_hint"] as? String) ?: (data["risk"] as? String)
            )
            val durationMs = (data["duration_ms"] as? Number)?.toInt()

            val action = Action(
                type = actionType,
                target = targetText,
                point = point,
                elementId = elementId,
                value = value,
                durationMs = durationMs,
                reason = thought,
                riskHint = riskHint,
            )
            return Decision(
                action = action,
                thought = thought,
                stepDone = data["step_done"] == true,
            )
        }

        private fun parseElementId(raw: Any?): Int? {
            if (raw == null) return null
            if (raw is String && raw.isBlank()) return null
            if (raw is Boolean) throw VlmParseException("element_id 必须是整数，收到布尔值 $raw")
            val num = when (raw) {
                is Number -> {
                    val d = raw.toDouble()
                    if (d % 1.0 != 0.0) throw VlmParseException("element_id 不能是小数: $raw")
                    raw.toInt()
                }
                is String -> raw.trim().toIntOrNull()
                    ?: throw VlmParseException("element_id 必须是整数，收到 '$raw'")
                else -> throw VlmParseException("element_id 必须是整数，收到 $raw")
            }
            if (num < 1) throw VlmParseException("element_id 从 1 开始计数，收到 $num")
            return num
        }

        private fun decisionJsonSchema(): Map<String, Any> = mapOf(
            "name" to "next_action",
            "strict" to false,
            "schema" to mapOf(
                "type" to "object",
                "properties" to mapOf(
                    "thought" to mapOf("type" to "string"),
                    "action_type" to mapOf(
                        "type" to "string",
                        "enum" to ActionType.entries.filter { it != ActionType.DONE_REQUEST }.map { it.wireName },
                    ),
                    "element_id" to mapOf("type" to "integer"),
                    "target" to mapOf("type" to "string"),
                    "value" to mapOf("type" to "string"),
                    "step_done" to mapOf("type" to "boolean"),
                    "done" to mapOf("type" to "boolean"),
                    "risk_hint" to mapOf("type" to "string", "enum" to listOf("safe", "caution", "dangerous")),
                ),
                "required" to listOf("action_type"),
            ),
        )
    }

    override fun decideNextAction(
        instruction: String,
        observation: Observation,
        numberedElements: String,
        history: List<StepLog>,
        hint: String,
    ): Decision {
        val cfg = configProvider()
        if (cfg.apiKey.isBlank()) {
            throw VlmNetworkException("未填写 VLM API Key")
        }

        val prompt = buildPrompt(instruction, observation, numberedElements, history, hint)
        val contentParts = mutableListOf<Map<String, Any>>(
            mapOf("type" to "text", "text" to prompt)
        )

        // 无图隐私模式：跳过 Base64 编码，不外发任何截图
        val png = observation.frame.pngBytes
        if (!cfg.noScreenshot && png != null && png.isNotEmpty()) {
            val b64 = Base64.getEncoder().encodeToString(png)
            contentParts += mapOf(
                "type" to "image_url",
                "image_url" to mapOf("url" to "data:image/png;base64,$b64", "detail" to "high"),
            )
        }

        val messages = listOf(mapOf("role" to "user", "content" to contentParts))
        val content = callChatCompletions(cfg, messages)
        val data = extractJsonObject(content)
        return parseDecision(data)
    }

    override fun testConnection(): Pair<Boolean, String> {
        val cfg = configProvider()
        if (cfg.apiKey.isBlank()) return false to "请先填写 API Key"
        val url = "${cfg.normalizedBaseUrl}/models"
        val headers = mapOf("Authorization" to "Bearer ${cfg.apiKey}")
        return try {
            val res = transport.request(url, "GET", headers, null, 8_000)
            when {
                res.statusCode in 200..299 -> true to "连接正常（模型：${cfg.model}）"
                res.statusCode == 401 || res.statusCode == 403 -> false to "API Key 无效（HTTP ${res.statusCode}）"
                else -> false to "网关返回 HTTP ${res.statusCode}（部分中转站不支持 /models，可直接下任务测试）"
            }
        } catch (exc: Exception) {
            false to "连不上 VLM 网关：${exc.message ?: exc.javaClass.simpleName}"
        }
    }

    private fun callChatCompletions(cfg: VlmConfig, messages: List<Map<String, Any>>): String {
        val endpointKey = cfg.normalizedBaseUrl to cfg.model
        val useSchema = structuredSupport[endpointKey] != false

        val payload = LinkedHashMap<String, Any>().apply {
            put("model", cfg.model)
            put("messages", messages)
            put("max_tokens", cfg.maxTokens)
            if (useSchema) {
                put("response_format", mapOf("type" to "json_schema", "json_schema" to decisionJsonSchema()))
            }
        }

        assertOutbound(cfg, payload)
        var res = postWithRetry(cfg, payload)

        if (payload.containsKey("response_format") && isSchemaRejection(res)) {
            structuredSupport[endpointKey] = false
            payload.remove("response_format")
            assertOutbound(cfg, payload)
            res = postWithRetry(cfg, payload)
        }

        if (res.statusCode !in 200..299) {
            throw VlmNetworkException("VLM 请求失败（HTTP ${res.statusCode}）：${res.body.take(200)}")
        }
        if (payload.containsKey("response_format")) {
            structuredSupport[endpointKey] = true
        }
        return extractAssistantText(res.body)
    }

    private fun postWithRetry(cfg: VlmConfig, payload: Map<String, Any>): HttpResult {
        val url = "${cfg.normalizedBaseUrl}/chat/completions"
        val headers = mapOf(
            "Authorization" to "Bearer ${cfg.apiKey}",
            "Content-Type" to "application/json; charset=utf-8",
        )
        val body = SimpleJson.stringify(payload)
        var lastError = ""
        val attempts = cfg.maxAttempts.coerceAtLeast(1)

        for (attempt in 1..attempts) {
            try {
                val res = transport.request(url, "POST", headers, body, cfg.timeoutMs)
                if (res.statusCode !in RETRYABLE_CODES) return res
                lastError = "HTTP ${res.statusCode}: ${res.body.take(120)}"
            } catch (exc: IOException) {
                lastError = exc.message ?: exc.javaClass.simpleName
            }
            if (attempt < attempts) {
                runCatching { Thread.sleep(800L * attempt) }
            }
        }
        throw VlmNetworkException("VLM 请求失败（已重试 $attempts 次）：$lastError")
    }

    @Suppress("UNCHECKED_CAST")
    private fun assertOutbound(cfg: VlmConfig, payload: Map<String, Any>) {
        if (!cfg.noScreenshot) return
        val msgs = payload["messages"] as? List<Map<String, Any>> ?: return
        for (msg in msgs) {
            val parts = msg["content"] as? List<Map<String, Any>> ?: continue
            if (parts.any { it["type"] == "image_url" }) {
                throw EgressBlockedException("无图隐私模式已开启，禁止发送 image_url 到云端模型")
            }
        }
    }

    private fun isSchemaRejection(res: HttpResult): Boolean {
        if (res.statusCode !in setOf(400, 404, 422)) return false
        val snippet = res.body.take(600).lowercase()
        return SCHEMA_REJECTION_HINTS.any { snippet.contains(it) }
    }

    @Suppress("UNCHECKED_CAST")
    private fun extractAssistantText(rawBody: String): String {
        val root = try {
            SimpleJson.parseObject(rawBody)
        } catch (exc: Exception) {
            throw VlmParseException("VLM 响应不是合法 JSON：${exc.message}", exc)
        }
        val choices = root["choices"] as? List<*>
            ?: throw VlmParseException("VLM 响应缺少 choices 字段")
        val first = choices.firstOrNull() as? Map<String, Any?>
            ?: throw VlmParseException("VLM 响应 choices 为空")
        val msg = first["message"] as? Map<String, Any?>
            ?: throw VlmParseException("VLM 响应缺少 message 字段")
        val content = msg["content"]
        return when (content) {
            is String -> content
            is List<*> -> content.filterIsInstance<Map<String, Any?>>()
                .firstOrNull { it["type"] == "text" }?.get("text")?.toString().orEmpty()
            else -> ""
        }
    }

    private fun buildPrompt(
        instruction: String,
        obs: Observation,
        numberedElements: String,
        history: List<StepLog>,
        hint: String,
    ): String {
        val historyText = if (history.isEmpty()) {
            "（无）"
        } else {
            history.takeLast(6).joinToString("\n") {
                "步骤 ${it.step}: ${it.action} -> ${it.outcome}"
            }
        }
        val extraHint = if (hint.isNotBlank()) "\n额外提示：$hint\n" else ""
        return """
你是运行在 Android 手机上的 GUI Agent。请根据当前屏幕状态决定下一步单个原子动作。

任务目标：$instruction
当前页面：package=${obs.packageName.ifBlank { "未知" }} activity=${obs.activityName.ifBlank { "未知" }}
屏幕尺寸：${obs.frame.width}x${obs.frame.height}

可交互元素列表（优先用 element_id 引用）：
$numberedElements

最近执行历史：
$historyText
$extraHint
请仅返回一个 JSON 对象，字段如下：
- thought: 简短思考过程
- action_type: tap | long_press | swipe | type | back | home | launch | wait | done
- element_id: 整数编号（对应上方元素列表，tap/long_press/type 时优先提供）
- target: 目标文本、应用包名（launch 时）或滑动方向 up/down/left/right（swipe 时）
- value: 输入文本（type 时必填）
- risk_hint: safe | caution | dangerous（涉及付款、转账、发消息、删除、卸载请标 dangerous）
- done: true 表示任务已经完成
""".trimIndent()
    }
}
