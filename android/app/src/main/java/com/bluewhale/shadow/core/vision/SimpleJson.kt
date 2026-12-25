package com.bluewhale.shadow.core.vision

/**
 * 轻量纯 Kotlin JSON 读写器（零第三方依赖、不依赖 android.jar 的 org.json 桩）。
 *
 * 为什么单独写这 150 行：
 * `verify_kotlin_compile.py` 在 JVM 上跑单测时，`android.jar` 里的 `org.json.JSONObject`
 * 方法体全是 `throw new RuntimeException("Stub!")`。用纯 Kotlin 实现后，
 * `CloudVlmClient` 的请求构造、响应解析和异常分支可以 100% 在本地 JVM 上自动回归。
 */
object SimpleJson {

    fun stringify(value: Any?): String {
        val sb = StringBuilder()
        writeValue(value, sb)
        return sb.toString()
    }

    fun parse(text: String): Any? {
        val parser = Parser(text)
        val result = parser.parseValue()
        parser.skipWhitespace()
        if (!parser.eof()) {
            throw IllegalArgumentException("JSON 末尾存在多余字符（位置 ${parser.pos}）")
        }
        return result
    }

    @Suppress("UNCHECKED_CAST")
    fun parseObject(text: String): Map<String, Any?> {
        val value = parse(text)
        return value as? Map<String, Any?>
            ?: throw IllegalArgumentException("期望 JSON 对象，实际为 ${value?.javaClass?.simpleName}")
    }

    private fun writeValue(value: Any?, sb: StringBuilder) {
        when (value) {
            null -> sb.append("null")
            is Boolean -> sb.append(if (value) "true" else "false")
            is Number -> sb.append(value.toString())
            is String -> writeString(value, sb)
            is Map<*, *> -> {
                sb.append('{')
                var first = true
                for ((k, v) in value) {
                    if (!first) sb.append(',')
                    first = false
                    writeString(k.toString(), sb)
                    sb.append(':')
                    writeValue(v, sb)
                }
                sb.append('}')
            }
            is Iterable<*> -> {
                sb.append('[')
                var first = true
                for (item in value) {
                    if (!first) sb.append(',')
                    first = false
                    writeValue(item, sb)
                }
                sb.append(']')
            }
            is Array<*> -> writeValue(value.toList(), sb)
            else -> writeString(value.toString(), sb)
        }
    }

    private fun writeString(text: String, sb: StringBuilder) {
        sb.append('"')
        for (ch in text) {
            when (ch) {
                '"' -> sb.append("\\\"")
                '\\' -> sb.append("\\\\")
                '\b' -> sb.append("\\b")
                '\u000C' -> sb.append("\\f")
                '\n' -> sb.append("\\n")
                '\r' -> sb.append("\\r")
                '\t' -> sb.append("\\t")
                else -> if (ch.code < 0x20) {
                    sb.append("\\u").append(ch.code.toString(16).padStart(4, '0'))
                } else {
                    sb.append(ch)
                }
            }
        }
        sb.append('"')
    }

    private class Parser(private val s: String) {
        var pos = 0

        fun eof(): Boolean = pos >= s.length

        fun skipWhitespace() {
            while (pos < s.length && s[pos] in charArrayOf(' ', '\t', '\r', '\n')) {
                pos++
            }
        }

        fun parseValue(): Any? {
            skipWhitespace()
            if (eof()) throw IllegalArgumentException("JSON 意外结束")
            return when (s[pos]) {
                '{' -> parseObject()
                '[' -> parseArray()
                '"' -> parseString()
                't' -> expectLiteral("true", true)
                'f' -> expectLiteral("false", false)
                'n' -> expectLiteral("null", null)
                '-', in '0'..'9' -> parseNumber()
                else -> throw IllegalArgumentException("无法解析字符 '${s[pos]}'（位置 $pos）")
            }
        }

        private fun parseObject(): Map<String, Any?> {
            pos++ // '{'
            skipWhitespace()
            val map = LinkedHashMap<String, Any?>()
            if (!eof() && s[pos] == '}') {
                pos++
                return map
            }
            while (true) {
                skipWhitespace()
                if (eof() || s[pos] != '"') {
                    throw IllegalArgumentException("JSON 对象期望字符串键（位置 $pos）")
                }
                val key = parseString()
                skipWhitespace()
                if (eof() || s[pos] != ':') {
                    throw IllegalArgumentException("JSON 对象期望 ':'（位置 $pos）")
                }
                pos++
                val value = parseValue()
                map[key] = value
                skipWhitespace()
                if (eof()) throw IllegalArgumentException("JSON 对象未闭合")
                when (s[pos]) {
                    ',' -> pos++
                    '}' -> {
                        pos++
                        return map
                    }
                    else -> throw IllegalArgumentException("JSON 对象期望 ',' 或 '}'（位置 $pos）")
                }
            }
        }

        private fun parseArray(): List<Any?> {
            pos++ // '['
            skipWhitespace()
            val list = ArrayList<Any?>()
            if (!eof() && s[pos] == ']') {
                pos++
                return list
            }
            while (true) {
                list.add(parseValue())
                skipWhitespace()
                if (eof()) throw IllegalArgumentException("JSON 数组未闭合")
                when (s[pos]) {
                    ',' -> pos++
                    ']' -> {
                        pos++
                        return list
                    }
                    else -> throw IllegalArgumentException("JSON 数组期望 ',' 或 ']'（位置 $pos）")
                }
            }
        }

        private fun parseString(): String {
            pos++ // '"'
            val sb = StringBuilder()
            while (!eof()) {
                val ch = s[pos++]
                when (ch) {
                    '"' -> return sb.toString()
                    '\\' -> {
                        if (eof()) throw IllegalArgumentException("字符串转义未结束")
                        when (val esc = s[pos++]) {
                            '"' -> sb.append('"')
                            '\\' -> sb.append('\\')
                            '/' -> sb.append('/')
                            'b' -> sb.append('\b')
                            'f' -> sb.append('\u000C')
                            'n' -> sb.append('\n')
                            'r' -> sb.append('\r')
                            't' -> sb.append('\t')
                            'u' -> {
                                if (pos + 4 > s.length) {
                                    throw IllegalArgumentException("Unicode 转义不完整")
                                }
                                val hex = s.substring(pos, pos + 4)
                                pos += 4
                                sb.append(hex.toInt(16).toChar())
                            }
                            else -> throw IllegalArgumentException("非法转义字符 '\\$esc'")
                        }
                    }
                    else -> sb.append(ch)
                }
            }
            throw IllegalArgumentException("JSON 字符串未闭合")
        }

        private fun parseNumber(): Number {
            val start = pos
            if (s[pos] == '-') pos++
            while (!eof() && s[pos] in '0'..'9') pos++
            var isFloat = false
            if (!eof() && s[pos] == '.') {
                isFloat = true
                pos++
                while (!eof() && s[pos] in '0'..'9') pos++
            }
            if (!eof() && (s[pos] == 'e' || s[pos] == 'E')) {
                isFloat = true
                pos++
                if (!eof() && (s[pos] == '+' || s[pos] == '-')) pos++
                while (!eof() && s[pos] in '0'..'9') pos++
            }
            val raw = s.substring(start, pos)
            return if (isFloat) raw.toDouble() else raw.toLong()
        }

        private fun <T> expectLiteral(literal: String, value: T): T {
            if (!s.startsWith(literal, pos)) {
                throw IllegalArgumentException("期望 $literal（位置 $pos）")
            }
            pos += literal.length
            return value
        }
    }
}
