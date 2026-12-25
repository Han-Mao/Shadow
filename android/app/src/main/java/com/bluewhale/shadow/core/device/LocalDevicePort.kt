package com.bluewhale.shadow.core.device

import android.content.Context
import com.bluewhale.shadow.core.model.UserActivitySnapshot
import com.bluewhale.shadow.core.ports.DevicePort
import com.bluewhale.shadow.device.AndroidBridgeImpl

/**
 * 将已有的 `AndroidBridgeImpl` 适配成端侧 Core 的 `DevicePort`。
 * 复用全部既有的无障碍、MediaProjection、AppLauncher 与用户活动监测实现，零重复代码。
 */
class LocalDevicePort(context: Context) : DevicePort {

    private val bridge = AndroidBridgeImpl(context.applicationContext)

    override fun screenSize(): Pair<Int, Int> {
        val size = bridge.screen_size()
        return (size.getOrNull(0) ?: 1080) to (size.getOrNull(1) ?: 2400)
    }

    override fun currentFocus(): Pair<String, String> {
        val focus = bridge.current_focus()
        return (focus.getOrNull(0).orEmpty()) to (focus.getOrNull(1).orEmpty())
    }

    override fun dumpUiXml(): String = bridge.dump_ui()

    override fun capturePngBytes(): ByteArray = bridge.screenshot_bytes()

    override fun state(): String = bridge.state()

    override fun userActivity(): UserActivitySnapshot? {
        val map = bridge.user_activity() ?: return null
        return UserActivitySnapshot(
            confirmed = map["confirmed"] == true,
            active = map["active"] == true,
            idleSeconds = (map["idle_seconds"] as? Number)?.toDouble(),
            foregroundPackage = map["foreground_package"] as? String,
            screenLocked = map["screen_locked"] as? Boolean,
            reason = (map["reason"] as? String).orEmpty(),
        )
    }

    override fun tap(x: Int, y: Int) = bridge.tap(x, y)

    override fun longPress(x: Int, y: Int, durationMs: Int) = bridge.long_press(x, y, durationMs)

    override fun swipe(x1: Int, y1: Int, x2: Int, y2: Int, durationMs: Int) =
        bridge.swipe(x1, y1, x2, y2, durationMs)

    override fun setText(value: String) = bridge.set_text(value)

    override fun pressBack() = bridge.press_back()

    override fun pressHome() = bridge.press_home()

    override fun launchApp(packageName: String, activityName: String?) =
        bridge.launch(packageName, activityName)
}
