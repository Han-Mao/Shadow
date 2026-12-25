package com.bluewhale.shadow.core.vision

import com.bluewhale.shadow.core.model.Action
import com.bluewhale.shadow.core.model.ActionType
import com.bluewhale.shadow.core.model.Point
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Test

class UiTreeParserTest {

    private val sampleXml = """
        <hierarchy rotation="0">
          <node index="0" text="" resource-id="" class="android.widget.FrameLayout" package="com.demo" clickable="false" enabled="true" scrollable="false" bounds="[0,0][1080,2400]">
            <node index="1" text="搜索商品" resource-id="com.demo:id/search_box" class="android.widget.EditText" package="com.demo" clickable="true" enabled="true" scrollable="false" bounds="[40,120][1040,220]" />
            <node index="2" text="立即购买" resource-id="com.demo:id/btn_buy" class="android.widget.Button" package="com.demo" clickable="true" enabled="true" scrollable="false" bounds="[600,2100][1040,2260]" />
          </node>
        </hierarchy>
    """.trimIndent()

    @Test
    fun numbers_elements_in_visual_order_and_resolves_by_element_id() {
        val numbered = UiTreeParser.numberedElements(sampleXml, 1080, 2400)
        assertEquals(2, numbered.size)
        assertEquals("搜索商品", numbered[0].label)
        assertEquals("立即购买", numbered[1].label)

        val pt = UiTreeParser.resolvePoint(
            Action(type = ActionType.TAP, elementId = 2),
            numbered,
            UiTreeParser.parseAll(sampleXml),
            1080,
            2400,
        )
        assertEquals(820 to 2180, pt)
    }

    @Test
    fun resolves_normalized_and_pixel_coordinates_and_target_element() {
        val all = UiTreeParser.parseAll(sampleXml)
        val numbered = UiTreeParser.numberedElements(sampleXml, 1080, 2400)

        val normalizedPt = UiTreeParser.resolvePoint(
            Action(type = ActionType.TAP, point = Point(0.5, 0.5)),
            numbered,
            all,
            1080,
            2400,
        )
        assertEquals(540 to 1200, normalizedPt)

        // 按坐标反查最具体的叶子控件，供 RiskGate 识别「立即购买」
        val targetEl = UiTreeParser.resolveTargetElement(
            Action(type = ActionType.TAP, point = Point(800.0, 2180.0)),
            numbered,
            all,
            1080,
            2400,
        )
        assertNotNull(targetEl)
        assertEquals("立即购买", targetEl!!.text)
    }

    @Test
    fun parses_golden_ui_tree_resource() {
        val stream = javaClass.classLoader!!.getResourceAsStream("golden_ui_tree.xml")
        assertNotNull("golden_ui_tree.xml 应在测试 classpath 根下", stream)
        val xml = stream!!.bufferedReader().use { it.readText() }
        val elements = UiTreeParser.numberedElements(xml, 1080, 2400)
        assertTrue("golden UI 树应至少解析出 1 个元素", elements.isNotEmpty())
    }
}
