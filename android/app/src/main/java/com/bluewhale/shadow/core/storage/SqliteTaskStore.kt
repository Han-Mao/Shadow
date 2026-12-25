package com.bluewhale.shadow.core.storage

import android.content.ContentValues
import android.content.Context
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper
import com.bluewhale.shadow.core.model.StepLog
import com.bluewhale.shadow.core.model.TaskRecord
import com.bluewhale.shadow.core.model.TaskStatus
import com.bluewhale.shadow.core.ports.TaskStorePort
import com.bluewhale.shadow.core.vision.SimpleJson

/**
 * 端侧 SQLite 任务历史存储（使用 Android 标准库 SQLiteOpenHelper，零第三方依赖）。
 */
class SqliteTaskStore(context: Context) :
    SQLiteOpenHelper(context.applicationContext, DB_NAME, null, DB_VERSION),
    TaskStorePort {

    companion object {
        private const val DB_NAME = "shadow_standalone.db"
        private const val DB_VERSION = 1
        private const val TABLE = "tasks"
    }

    override fun onCreate(db: SQLiteDatabase) {
        db.execSQL(
            """
            CREATE TABLE IF NOT EXISTS $TABLE (
                id TEXT PRIMARY KEY,
                instruction TEXT NOT NULL,
                status TEXT NOT NULL,
                summary TEXT NOT NULL,
                error TEXT NOT NULL,
                step_count INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                logs_json TEXT NOT NULL
            )
            """.trimIndent()
        )
        db.execSQL("CREATE INDEX IF NOT EXISTS idx_tasks_updated ON $TABLE(updated_at DESC)")
    }

    override fun onUpgrade(db: SQLiteDatabase, oldVersion: Int, newVersion: Int) {
        // 后续版本迁移入口
    }

    override fun save(record: TaskRecord) {
        val values = ContentValues().apply {
            put("id", record.id)
            put("instruction", record.instruction)
            put("status", record.status.wireName)
            put("summary", record.summary)
            put("error", record.error)
            put("step_count", record.stepCount)
            put("created_at", record.createdAtMs)
            put("updated_at", record.updatedAtMs)
            put("logs_json", encodeLogs(record.logs))
        }
        writableDatabase.insertWithOnConflict(TABLE, null, values, SQLiteDatabase.CONFLICT_REPLACE)
    }

    override fun get(taskId: String): TaskRecord? {
        readableDatabase.query(
            TABLE,
            null,
            "id = ?",
            arrayOf(taskId),
            null,
            null,
            null,
            "1",
        ).use { cursor ->
            if (!cursor.moveToFirst()) return null
            return readRow(cursor)
        }
    }

    override fun listRecent(limit: Int): List<TaskRecord> {
        val result = mutableListOf<TaskRecord>()
        readableDatabase.query(
            TABLE,
            null,
            null,
            null,
            null,
            null,
            "updated_at DESC",
            limit.coerceAtLeast(1).toString(),
        ).use { cursor ->
            while (cursor.moveToNext()) {
                result += readRow(cursor)
            }
        }
        return result
    }

    override fun clear() {
        writableDatabase.delete(TABLE, null, null)
    }

    private fun readRow(cursor: android.database.Cursor): TaskRecord = TaskRecord(
        id = cursor.getString(cursor.getColumnIndexOrThrow("id")),
        instruction = cursor.getString(cursor.getColumnIndexOrThrow("instruction")),
        status = TaskStatus.fromWire(cursor.getString(cursor.getColumnIndexOrThrow("status"))),
        summary = cursor.getString(cursor.getColumnIndexOrThrow("summary")),
        error = cursor.getString(cursor.getColumnIndexOrThrow("error")),
        stepCount = cursor.getInt(cursor.getColumnIndexOrThrow("step_count")),
        createdAtMs = cursor.getLong(cursor.getColumnIndexOrThrow("created_at")),
        updatedAtMs = cursor.getLong(cursor.getColumnIndexOrThrow("updated_at")),
        logs = decodeLogs(cursor.getString(cursor.getColumnIndexOrThrow("logs_json"))),
    )

    private fun encodeLogs(logs: List<StepLog>): String {
        val list = logs.map {
            mapOf(
                "step" to it.step,
                "action" to it.action,
                "thought" to it.thought,
                "outcome" to it.outcome,
                "ts" to it.timestampMs,
            )
        }
        return SimpleJson.stringify(list)
    }

    @Suppress("UNCHECKED_CAST")
    private fun decodeLogs(raw: String?): List<StepLog> {
        if (raw.isNullOrBlank()) return emptyList()
        val parsed = runCatching { SimpleJson.parse(raw) as? List<*> }.getOrNull() ?: return emptyList()
        return parsed.mapNotNull { item ->
            val map = item as? Map<String, Any?> ?: return@mapNotNull null
            StepLog(
                step = (map["step"] as? Number)?.toInt() ?: 0,
                action = (map["action"] as? String).orEmpty(),
                thought = (map["thought"] as? String).orEmpty(),
                outcome = (map["outcome"] as? String).orEmpty(),
                timestampMs = (map["ts"] as? Number)?.toLong() ?: 0L,
            )
        }
    }
}
