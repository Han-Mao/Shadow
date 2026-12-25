package com.bluewhale.shadow.core.safety

import com.bluewhale.shadow.core.model.Action
import com.bluewhale.shadow.core.model.ActionRisk
import com.bluewhale.shadow.core.model.ActionType
import com.bluewhale.shadow.core.vision.UiElement

/**
 * 端侧统一风险门禁（对应 Python `agent/risk_gate.py` + `models/policy.py`）。
 *
 * 三态处置：
 *   - `ALLOW`：安全或低风险，直接放行；
 *   - `APPROVE`：高风险（付款、发消息、删除、敏感页提交等），必须弹出人工确认；
 *   - `DENY`：硬红线（输入密码/验证码/银行卡号、恢复出厂设置等），绝不允许由 Agent 代做。
 *
 * 铁律：`effective = max(policyRisk, modelRisk)`——模型只能抬高风险，绝不能降低策略判定。
 */

enum class Enforcement {
    ALLOW,
    APPROVE,
    DENY,
}

data class RiskAssessment(
    val effective: ActionRisk,
    val policy: ActionRisk,
    val model: ActionRisk,
    val enforcement: Enforcement,
    val downgradeBlocked: Boolean,
    val reasons: List<String>,
    val targetLabel: String,
) {
    val requiresConfirmation: Boolean get() = enforcement == Enforcement.APPROVE
    val isDenied: Boolean get() = enforcement == Enforcement.DENY

    fun summary(): String = reasons.ifEmpty { listOf("risk=${effective.wireName}") }.joinToString("；")
}

object RiskGate {

    private val HARD_DENY_INPUT_MARKERS = listOf(
        "密码", "支付密码", "交易密码", "pin", "password", "passcode",
        "验证码", "otp", "cvv", "银行卡号", "身份证号",
    )

    private val HARD_DENY_ACTION_MARKERS = listOf(
        "恢复出厂", "清除所有数据", "格式化", "factory reset", "erase all data",
    )

    private val DANGEROUS_MARKERS = listOf(
        "付款", "支付", "立即购买", "确认支付", "去结算", "提交订单", "下单",
        "转账", "提现", "充值", "红包", "打赏",
        "发送", "发布", "发表", "群发",
        "删除", "清空", "移除", "卸载", "注销", "解散", "退出登录",
        "同意并继续", "确认授权", "始终允许",
        "pay", "purchase", "checkout", "transfer", "send", "publish",
        "delete", "uninstall", "remove", "confirm",
    )

    private val SENSITIVE_PACKAGE_MARKERS = listOf(
        "alipay", "wallet", "bank", "cmb", "icbc", "ccb", "boc", "abc",
        "unionpay", "paypal", "cashier", "payment",
    )

    private val SENSITIVE_ACTIVITY_MARKERS = listOf(
        "pay", "cashier", "checkout", "transfer", "wallet", "password", "auth",
    )

    fun assess(
        action: Action,
        packageName: String = "",
        activityName: String = "",
        targetElement: UiElement? = null,
    ): RiskAssessment {
        val modelRisk = action.riskHint ?: ActionRisk.SAFE
        val targetLabel = targetElement?.label ?: action.target.orEmpty()

        if (action.type.isReadOnlyOrPassive) {
            return RiskAssessment(
                effective = ActionRisk.SAFE,
                policy = ActionRisk.SAFE,
                model = modelRisk,
                enforcement = Enforcement.ALLOW,
                downgradeBlocked = false,
                reasons = emptyList(),
                targetLabel = targetLabel,
            )
        }

        val reasons = mutableListOf<String>()
        val targetEvidence = buildString {
            append(action.target.orEmpty())
            append(' ')
            append(targetElement?.combinedText().orEmpty())
        }.lowercase()

        // 1. 硬红线检查（DENY：不给人工放行口子，直接换策略）
        if (action.type == ActionType.TYPE) {
            val hit = HARD_DENY_INPUT_MARKERS.firstOrNull { targetEvidence.contains(it) }
            if (hit != null) {
                reasons += "命中硬红线：禁止代为向敏感输入框（$hit）输入内容"
                return RiskAssessment(
                    effective = ActionRisk.DANGEROUS,
                    policy = ActionRisk.DANGEROUS,
                    model = modelRisk,
                    enforcement = Enforcement.DENY,
                    downgradeBlocked = modelRisk.rank < ActionRisk.DANGEROUS.rank,
                    reasons = reasons,
                    targetLabel = targetLabel,
                )
            }
        }
        val denyHit = HARD_DENY_ACTION_MARKERS.firstOrNull { targetEvidence.contains(it) }
        if (denyHit != null) {
            reasons += "命中硬红线：禁止执行高破坏性操作（$denyHit）"
            return RiskAssessment(
                effective = ActionRisk.DANGEROUS,
                policy = ActionRisk.DANGEROUS,
                model = modelRisk,
                enforcement = Enforcement.DENY,
                downgradeBlocked = modelRisk.rank < ActionRisk.DANGEROUS.rank,
                reasons = reasons,
                targetLabel = targetLabel,
            )
        }

        // 2. 策略风险计算
        var policyRisk = when (action.type) {
            ActionType.BACK, ActionType.HOME, ActionType.SWIPE -> ActionRisk.SAFE
            ActionType.TAP, ActionType.LONG_PRESS, ActionType.TYPE, ActionType.LAUNCH -> ActionRisk.CAUTION
            else -> ActionRisk.SAFE
        }

        val dangerHit = DANGEROUS_MARKERS.firstOrNull { targetEvidence.contains(it) }
        if (dangerHit != null) {
            policyRisk = ActionRisk.DANGEROUS
            reasons += "目标包含危险词「$dangerHit」"
        }

        val pkgLower = packageName.lowercase()
        val actLower = activityName.lowercase()
        val onSensitiveScreen = SENSITIVE_PACKAGE_MARKERS.any { pkgLower.contains(it) } ||
            SENSITIVE_ACTIVITY_MARKERS.any { actLower.contains(it) }
        if (onSensitiveScreen && action.type in setOf(ActionType.TAP, ActionType.LONG_PRESS, ActionType.TYPE)) {
            policyRisk = ActionRisk.DANGEROUS
            reasons += "当前位于支付/敏感页面（${packageName.ifBlank { activityName }}）"
        }

        // 3. 合成有效风险：模型只能抬不能降
        val effective = ActionRisk.strictest(policyRisk, modelRisk)
        val downgradeBlocked = action.riskHint != null && modelRisk.rank < policyRisk.rank
        if (modelRisk == ActionRisk.DANGEROUS && policyRisk != ActionRisk.DANGEROUS) {
            reasons += "模型提示该动作为高风险"
        }

        val enforcement = when (effective) {
            ActionRisk.DANGEROUS -> Enforcement.APPROVE
            else -> Enforcement.ALLOW
        }

        return RiskAssessment(
            effective = effective,
            policy = policyRisk,
            model = modelRisk,
            enforcement = enforcement,
            downgradeBlocked = downgradeBlocked,
            reasons = reasons,
            targetLabel = targetLabel,
        )
    }
}
