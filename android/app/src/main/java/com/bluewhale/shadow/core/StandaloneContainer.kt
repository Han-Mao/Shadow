package com.bluewhale.shadow.core

import android.content.Context
import com.bluewhale.shadow.core.device.LocalDevicePort
import com.bluewhale.shadow.core.runtime.StandaloneTaskManager
import com.bluewhale.shadow.core.storage.SqliteTaskStore
import com.bluewhale.shadow.core.vision.CloudVlmClient
import com.bluewhale.shadow.core.vision.VlmConfig

/**
 * 进程级轻量容器：把 `StandaloneTaskManager` 的生命周期与 Activity 解耦。
 *
 * Agent 执行时会切去操作其他 App，`MainActivity` 随时可能被后台销毁重建；
 * 任务状态与执行线程必须挂在 Application 级容器里，界面回来时重新订阅即可。
 */
object StandaloneContainer {

    private const val PREFS_VLM = "shadow_standalone_vlm"
    private const val KEY_BASE_URL = "vlm_base_url"
    private const val KEY_API_KEY = "vlm_api_key"
    private const val KEY_MODEL = "vlm_model"
    private const val KEY_NO_SCREENSHOT = "vlm_no_screenshot"

    @Volatile private var managerInstance: StandaloneTaskManager? = null
    @Volatile private var vlmClientInstance: CloudVlmClient? = null

    fun loadVlmConfig(context: Context): VlmConfig {
        val prefs = context.applicationContext.getSharedPreferences(PREFS_VLM, Context.MODE_PRIVATE)
        return VlmConfig(
            baseUrl = prefs.getString(KEY_BASE_URL, VlmConfig.DEFAULT_BASE_URL) ?: VlmConfig.DEFAULT_BASE_URL,
            apiKey = prefs.getString(KEY_API_KEY, "") ?: "",
            model = prefs.getString(KEY_MODEL, VlmConfig.DEFAULT_MODEL) ?: VlmConfig.DEFAULT_MODEL,
            noScreenshot = prefs.getBoolean(KEY_NO_SCREENSHOT, false),
        )
    }

    fun saveVlmConfig(context: Context, config: VlmConfig) {
        context.applicationContext.getSharedPreferences(PREFS_VLM, Context.MODE_PRIVATE).edit()
            .putString(KEY_BASE_URL, config.baseUrl.trim().ifEmpty { VlmConfig.DEFAULT_BASE_URL })
            .putString(KEY_API_KEY, config.apiKey.trim())
            .putString(KEY_MODEL, config.model.trim().ifEmpty { VlmConfig.DEFAULT_MODEL })
            .putBoolean(KEY_NO_SCREENSHOT, config.noScreenshot)
            .apply()
    }

    fun vlmClient(context: Context): CloudVlmClient {
        val appCtx = context.applicationContext
        return vlmClientInstance ?: synchronized(this) {
            vlmClientInstance ?: CloudVlmClient(configProvider = { loadVlmConfig(appCtx) }).also {
                vlmClientInstance = it
            }
        }
    }

    fun taskManager(context: Context): StandaloneTaskManager {
        val appCtx = context.applicationContext
        return managerInstance ?: synchronized(this) {
            managerInstance ?: StandaloneTaskManager(
                device = LocalDevicePort(appCtx),
                model = vlmClient(appCtx),
                store = SqliteTaskStore(appCtx),
            ).also { managerInstance = it }
        }
    }
}
