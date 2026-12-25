package com.bluewhale.shadow.core.vision

import com.bluewhale.shadow.core.model.ActionRisk
import com.bluewhale.shadow.core.model.ActionType
import com.bluewhale.shadow.core.model.Observation
import com.bluewhale.shadow.core.model.ScreenFrame
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test

class CloudVlmClientTest {

    @Before
    fun setUp() {
        CloudVlmClient.resetStructuredCache()
    }

    private fun sampleObs(): Observation = Observation(
        step = 1,
        frame = ScreenFrame(pngBytes = byteArrayOf(1, 2, 3, 4), width = 1080, height = 2400),
        uiTreeXml = "<hierarchy/>",
        packageName = "com.demo",
        activityName = ".Main",
    )

    @Test
    fun extracts_json_from_markdown_fence_and_parses_decision() {
        val raw = """
            好的，我看到搜索框在 1 号位置：
            ```json
            {"thought":"点击搜索框","action_type":"tap","element_id":1,"risk_hint":"caution"}
            ```
        """.trimIndent()
        val obj = CloudVlmClient.extractJsonObject(raw)
        val decision = CloudVlmClient.parseDecision(obj)
        assertEquals(ActionType.TAP, decision.action.type)
        assertEquals(1, decision.action.elementId)
        assertEquals(ActionRisk.CAUTION, decision.action.riskHint)
    }

    @Test
    fun no_screenshot_mode_omits_image_url_from_outbound_payload() {
        val seenBodies = mutableListOf<String>()
        val transport = object : HttpTransport {
            override fun request(
                url: String,
                method: String,
                headers: Map<String, String>,
                body: String?,
                timeoutMs: Int,
            ): HttpResult {
                seenBodies += body.orEmpty()
                return HttpResult(
                    200,
                    """{"choices":[{"message":{"content":"{\"action_type\":\"back\",\"thought\":\"返回\"}"}}]}""",
                )
            }
        }
        val client = CloudVlmClient(
            VlmConfig(baseUrl = "https://mock.vlm/v1", apiKey = "k-test", model = "m1", noScreenshot = true),
            transport = transport,
        )

        val decision = client.decideNextAction("返回上一页", sampleObs(), "[1] 返回", emptyList())
        assertEquals(ActionType.BACK, decision.action.type)
        assertEquals(1, seenBodies.size)
        assertFalse("无图模式下外发报文不应包含 image_url", seenBodies[0].contains("image_url"))
    }

    @Test
    fun structured_output_fallback_is_isolated_per_endpoint() {
        val seenHasSchema = mutableListOf<Pair<String, Boolean>>()
        val transport = object : HttpTransport {
            override fun request(
                url: String,
                method: String,
                headers: Map<String, String>,
                body: String?,
                timeoutMs: Int,
            ): HttpResult {
                val hasSchema = body.orEmpty().contains("response_format")
                seenHasSchema += url to hasSchema
                if (url.contains("legacy.vlm") && hasSchema) {
                    return HttpResult(400, """{"error":"response_format json_schema unsupported"}""")
                }
                return HttpResult(
                    200,
                    """{"choices":[{"message":{"content":"{\"action_type\":\"done\",\"thought\":\"ok\"}"}}]}""",
                )
            }
        }

        val modern = CloudVlmClient(VlmConfig("https://modern.vlm/v1", "k", "m1", noScreenshot = true), transport)
        val legacy = CloudVlmClient(VlmConfig("https://legacy.vlm/v1", "k", "m2", noScreenshot = true), transport)

        modern.decideNextAction("t", sampleObs(), "", emptyList())
        legacy.decideNextAction("t", sampleObs(), "", emptyList())
        modern.decideNextAction("t", sampleObs(), "", emptyList())

        assertEquals(
            listOf(
                "https://modern.vlm/v1/chat/completions" to true,
                "https://legacy.vlm/v1/chat/completions" to true,
                "https://legacy.vlm/v1/chat/completions" to false,
                "https://modern.vlm/v1/chat/completions" to true,
            ),
            seenHasSchema,
        )
    }

    @Test
    fun network_error_throws_vlm_network_exception_not_parse_exception() {
        val transport = object : HttpTransport {
            override fun request(
                url: String,
                method: String,
                headers: Map<String, String>,
                body: String?,
                timeoutMs: Int,
            ): HttpResult = HttpResult(401, """{"error":"invalid api key"}""")
        }
        val client = CloudVlmClient(VlmConfig("https://mock.vlm/v1", "bad-key", "m1", noScreenshot = true), transport)

        var caught: Throwable? = null
        try {
            client.decideNextAction("t", sampleObs(), "", emptyList())
        } catch (exc: Throwable) {
            caught = exc
        }
        assertTrue("401 应抛出 VlmNetworkException", caught is VlmNetworkException)
    }
}
