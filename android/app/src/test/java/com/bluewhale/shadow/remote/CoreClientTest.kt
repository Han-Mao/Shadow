package com.bluewhale.shadow.remote

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * `CoreClient.normalize` 是「填错一定连不上」的那段逻辑，所以单独钉住。
 *
 * 用户在手机上填地址时不会写全协议和端口——三种写法都必须能用：
 * `192.168.1.10`、`192.168.1.10:8000`、`http://192.168.1.10:8000/`。
 *
 * 最容易写错的是**带端口的那个**：如果没有判断「已经含冒号」，
 * `192.168.1.10:8000` 会被补成 `192.168.1.10:8000:8000`，于是永远连不上，
 * 而界面只会说「连不上 Core」——用户会去查 Wi-Fi。
 */
class CoreClientTest {

    @Test
    fun bare_address_gets_scheme_and_default_port() {
        assertEquals("http://192.168.1.10:8000", CoreClient.normalize("192.168.1.10"))
    }

    @Test
    fun explicit_port_is_not_double_appended() {
        assertEquals("http://192.168.1.10:9000", CoreClient.normalize("192.168.1.10:9000"))
    }

    @Test
    fun trailing_slash_is_removed_and_scheme_kept() {
        assertEquals("http://192.168.1.10:8000", CoreClient.normalize("http://192.168.1.10:8000/"))
        assertEquals("https://core.example.com", CoreClient.normalize("https://core.example.com/"))
    }

    @Test
    fun surrounding_whitespace_is_trimmed() {
        assertEquals("http://192.168.1.10:8000", CoreClient.normalize("  192.168.1.10  "))
    }

    @Test
    fun empty_input_stays_empty() {
        // 空地址必须原样返回空串：调用方据此给出「先填 Core 地址」，
        // 而不是拿 "http://:8000" 去发请求再报一个看不懂的错。
        assertEquals("", CoreClient.normalize(""))
        assertEquals("", CoreClient.normalize("   "))
    }

    @Test
    fun https_address_is_kept_as_is() {
        // 换公网 Core 时会是 https，不能因为「补端口」把它改成 http。
        assertEquals("https://core.example.com:8443", CoreClient.normalize("https://core.example.com:8443"))
    }

    @Test
    fun terminal_statuses_match_python_side() {
        // 与 models/task.py 的 TERMINAL_STATUSES 对齐；对不齐的表现是「一直转圈」。
        assertTrue(CoreClient.isTerminal("done"))
        assertTrue(CoreClient.isTerminal("failed"))
        assertTrue(CoreClient.isTerminal("cancelled"))
        assertTrue(CoreClient.isTerminal("degraded"))

        assertFalse(CoreClient.isTerminal("queued"))
        assertFalse(CoreClient.isTerminal("running"))
        assertFalse(CoreClient.isTerminal("waiting"))
        assertFalse(CoreClient.isTerminal("cancel_requested"))
    }

    @Test
    fun unknown_status_is_described_verbatim_instead_of_swallowed() {
        // Core 以后加了新状态而手机端没跟上时，界面上要看得到原始值，
        // 而不是显示成空白或「未知」然后没法排查。
        assertEquals("some_future_state", CoreClient.describeStatus("some_future_state"))
        assertEquals("正在执行", CoreClient.describeStatus("running"))
    }
}
