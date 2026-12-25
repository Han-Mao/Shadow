package com.bluewhale.shadow.core.vision

import com.bluewhale.shadow.core.model.Action
import org.w3c.dom.Element
import org.xml.sax.InputSource
import java.io.StringReader
import javax.xml.parsers.DocumentBuilderFactory

/**
 * UI 树解析、元素编号与目标坐标定位（对应 Python `vision/elements.py` + `vision/grounding.py`）。
 *
 * 纯 Kotlin + JDK `javax.xml.parsers` 实现，不依赖 Android Framework，
 * 与 `UiTreeSerializer` 产出的 uiautomator XML 完全对齐，可直接跑 JVM 单测。
 */

data class Bounds(val left: Int, val top: Int, val right: Int, val bottom: Int) {
    val width: Int get() = right - left
    val height: Int get() = bottom - top
    val centerX: Int get() = (left + right) / 2
    val centerY: Int get() = (top + bottom) / 2
    val area: Long get() = width.toLong().coerceAtLeast(0L) * height.toLong().coerceAtLeast(0L)

    fun isValid(): Boolean = right > left && bottom > top

    fun contains(x: Int, y: Int): Boolean = x in left..right && y in top..bottom
}

data class UiElement(
    val index: Int,
    val text: String,
    val contentDesc: String,
    val resourceId: String,
    val className: String,
    val packageName: String,
    val clickable: Boolean,
    val enabled: Boolean,
    val scrollable: Boolean,
    val bounds: Bounds,
) {
    val label: String
        get() = when {
            text.isNotBlank() -> text.trim()
            contentDesc.isNotBlank() -> contentDesc.trim()
            resourceId.isNotBlank() -> resourceId.substringAfterLast('/')
            else -> className.substringAfterLast('.')
        }

    fun combinedText(): String =
        listOf(text, contentDesc, resourceId).filter { it.isNotBlank() }.joinToString(" ")
}

object UiTreeParser {

    const val MAX_NUMBERED_ELEMENTS = 60
    private val BOUNDS_REGEX = Regex("""\[(-?\d+),(-?\d+)]\[(-?\d+),(-?\d+)]""")

    /** 解析 XML 中所有带合法 bounds 的节点（不做数量裁剪，供风险门禁和精确定位使用）。 */
    fun parseAll(xml: String?): List<UiElement> {
        if (xml.isNullOrBlank()) return emptyList()
        val doc = try {
            val factory = DocumentBuilderFactory.newInstance().apply {
                isNamespaceAware = false
                // 防止 XXE（虽是本机生成的 XML，保持安全默认）
                runCatching { setFeature("http://apache.org/xml/features/disallow-doctype-decl", true) }
            }
            factory.newDocumentBuilder().parse(InputSource(StringReader(xml)))
        } catch (_: Exception) {
            return emptyList()
        }

        val nodes = doc.getElementsByTagName("node")
        val result = ArrayList<UiElement>(nodes.length)
        for (i in 0 until nodes.length) {
            val el = nodes.item(i) as? Element ?: continue
            val bounds = parseBounds(el.getAttribute("bounds")) ?: continue
            if (!bounds.isValid()) continue
            result += UiElement(
                index = 0,
                text = el.getAttribute("text").orEmpty(),
                contentDesc = el.getAttribute("content-desc").orEmpty(),
                resourceId = el.getAttribute("resource-id").orEmpty(),
                className = el.getAttribute("class").orEmpty(),
                packageName = el.getAttribute("package").orEmpty(),
                clickable = el.getAttribute("clickable").equals("true", ignoreCase = true),
                enabled = !el.getAttribute("enabled").equals("false", ignoreCase = true),
                scrollable = el.getAttribute("scrollable").equals("true", ignoreCase = true),
                bounds = bounds,
            )
        }
        return result
    }

    /**
     * 筛出值得展示给模型的元素并按视觉顺序（从上到下、从左到右）编 1-based 编号。
     * 模型看到的编号与 `resolvePoint()` 回查用的列表来自同一份函数，避免编号错位。
     */
    fun numberedElements(
        xml: String?,
        screenWidth: Int = 0,
        screenHeight: Int = 0,
        maxNodes: Int = MAX_NUMBERED_ELEMENTS,
    ): List<UiElement> {
        val all = parseAll(xml)
        val filtered = all.filter { node ->
            val onScreen = if (screenWidth > 0 && screenHeight > 0) {
                node.bounds.right > 0 && node.bounds.bottom > 0 &&
                    node.bounds.left < screenWidth && node.bounds.top < screenHeight
            } else {
                node.bounds.right > 0 && node.bounds.bottom > 0
            }
            val meaningful = node.clickable || node.scrollable ||
                node.text.isNotBlank() || node.contentDesc.isNotBlank()
            onScreen && meaningful
        }
        val sorted = filtered.sortedWith(
            compareBy<UiElement> { it.bounds.top / 24 }.thenBy { it.bounds.left }
        )
        return sorted.take(maxNodes).mapIndexed { idx, el -> el.copy(index = idx + 1) }
    }

    /** 渲染成喂给 VLM 的紧凑编号列表。 */
    fun renderNumberedLines(elements: List<UiElement>): String {
        if (elements.isEmpty()) return "（当前未读取到可用控件）"
        return elements.joinToString("\n") { el ->
            val flags = buildList {
                if (el.clickable) add("可点")
                if (el.scrollable) add("可滑")
                if (!el.enabled) add("禁用")
            }.joinToString(",")
            val idPart = el.resourceId.substringAfterLast('/').takeIf { it.isNotBlank() }?.let { " id=$it" }.orEmpty()
            val flagPart = if (flags.isNotEmpty()) " [$flags]" else ""
            "[${el.index}] ${el.label}$idPart$flagPart (${el.bounds.centerX},${el.bounds.centerY})"
        }
    }

    /** 解析动作目标为具体屏幕坐标 `(x, y)`。 */
    fun resolvePoint(
        action: Action,
        numbered: List<UiElement>,
        allNodes: List<UiElement>,
        screenWidth: Int,
        screenHeight: Int,
    ): Pair<Int, Int>? {
        // 1. 优先按 element_id 精确回查
        val elId = action.elementId
        if (elId != null) {
            val hit = numbered.firstOrNull { it.index == elId }
            if (hit != null) return hit.bounds.centerX to hit.bounds.centerY
        }

        // 2. 显式坐标（支持 0..1 归一化坐标与像素坐标）
        val pt = action.point
        if (pt != null) {
            val x = if (pt.x in 0.0..1.0 && screenWidth > 1) (pt.x * screenWidth).toInt() else pt.x.toInt()
            val y = if (pt.y in 0.0..1.0 && screenHeight > 1) (pt.y * screenHeight).toInt() else pt.y.toInt()
            return x.coerceIn(0, (screenWidth - 1).coerceAtLeast(0)) to
                y.coerceIn(0, (screenHeight - 1).coerceAtLeast(0))
        }

        // 3. 按 target 文本 / content-desc / resource-id 匹配
        val target = action.target?.trim().orEmpty()
        if (target.isNotEmpty()) {
            val match = findByTargetText(target, numbered) ?: findByTargetText(target, allNodes)
            if (match != null) return match.bounds.centerX to match.bounds.centerY
        }

        return null
    }

    /** 供风险门禁反查「这次点击实际落在了哪个控件上」。 */
    fun resolveTargetElement(
        action: Action,
        numbered: List<UiElement>,
        allNodes: List<UiElement>,
        screenWidth: Int,
        screenHeight: Int,
    ): UiElement? {
        val elId = action.elementId
        if (elId != null) {
            numbered.firstOrNull { it.index == elId }?.let { return it }
        }
        val target = action.target?.trim().orEmpty()
        if (target.isNotEmpty()) {
            (findByTargetText(target, numbered) ?: findByTargetText(target, allNodes))?.let { return it }
        }
        val pt = resolvePoint(action, numbered, allNodes, screenWidth, screenHeight) ?: return null
        // 选包含该坐标且面积最小的节点（最具体的叶子控件）
        return allNodes
            .filter { it.bounds.contains(pt.first, pt.second) }
            .minByOrNull { it.bounds.area }
    }

    /** 把滑动方向（up/down/left/right）换算成起止坐标。 */
    fun resolveSwipeEndpoints(
        direction: String?,
        screenWidth: Int,
        screenHeight: Int,
    ): List<Int> {
        val w = screenWidth.coerceAtLeast(100)
        val h = screenHeight.coerceAtLeast(100)
        val cx = w / 2
        val cy = h / 2
        return when (direction?.trim()?.lowercase()) {
            "down" -> listOf(cx, (h * 0.25).toInt(), cx, (h * 0.78).toInt())
            "left" -> listOf((w * 0.82).toInt(), cy, (w * 0.18).toInt(), cy)
            "right" -> listOf((w * 0.18).toInt(), cy, (w * 0.82).toInt(), cy)
            else -> listOf(cx, (h * 0.78).toInt(), cx, (h * 0.25).toInt()) // 默认向上滑（翻看下方内容）
        }
    }

    private fun findByTargetText(target: String, nodes: List<UiElement>): UiElement? {
        val lower = target.lowercase()
        // 精确匹配优先，其次包含匹配
        return nodes.firstOrNull {
            it.text.equals(target, ignoreCase = true) ||
                it.contentDesc.equals(target, ignoreCase = true) ||
                it.resourceId.substringAfterLast('/').equals(target, ignoreCase = true)
        } ?: nodes.firstOrNull {
            it.text.lowercase().contains(lower) ||
                it.contentDesc.lowercase().contains(lower) ||
                it.resourceId.lowercase().contains(lower)
        }
    }

    fun parseBounds(raw: String?): Bounds? {
        if (raw.isNullOrBlank()) return null
        val m = BOUNDS_REGEX.matchEntire(raw.trim()) ?: return null
        val (l, t, r, b) = m.destructured
        return Bounds(l.toInt(), t.toInt(), r.toInt(), b.toInt())
    }
}
