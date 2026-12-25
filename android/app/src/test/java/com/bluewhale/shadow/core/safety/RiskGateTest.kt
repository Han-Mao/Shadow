package com.bluewhale.shadow.core.safety

import com.bluewhale.shadow.core.model.Action
import com.bluewhale.shadow.core.model.ActionRisk
import com.bluewhale.shadow.core.model.ActionType
import com.bluewhale.shadow.core.vision.Bounds
import com.bluewhale.shadow.core.vision.UiElement
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class RiskGateTest {

    private fun fakeButton(text: String, resId: String = "com.demo:id/btn"): UiElement = UiElement(
        index = 1,
        text = text,
        contentDesc = "",
        resourceId = resId,
        className = "android.widget.Button",
        packageName = "com.demo",
        clickable = true,
        enabled = true,
        scrollable = false,
        bounds = Bounds(100, 100, 300, 200),
    )

    @Test
    fun target_button_text_escalates_risk_and_blocks_model_downgrade() {
        val action = Action(type = ActionType.TAP, target = "红色按钮", riskHint = ActionRisk.SAFE)
        val assessment = RiskGate.assess(action, targetElement = fakeButton("立即购买"))

        assertEquals(ActionRisk.DANGEROUS, assessment.effective)
        assertEquals(Enforcement.APPROVE, assessment.enforcement)
        assertTrue(assessment.requiresConfirmation)
        assertTrue(assessment.downgradeBlocked)
    }

    @Test
    fun typing_into_password_or_otp_field_hits_hard_deny() {
        val action = Action(type = ActionType.TYPE, value = "123456", riskHint = ActionRisk.SAFE)
        val assessment = RiskGate.assess(
            action,
            targetElement = fakeButton("请输入支付密码", resId = "com.pay:id/et_password"),
        )

        assertEquals(Enforcement.DENY, assessment.enforcement)
        assertTrue(assessment.isDenied)
    }

    @Test
    fun sensitive_payment_package_requires_confirmation() {
        val action = Action(type = ActionType.TAP, target = "下一步")
        val assessment = RiskGate.assess(
            action,
            packageName = "com.eg.android.AlipayGphone",
            activityName = ".CashierActivity",
        )

        assertEquals(ActionRisk.DANGEROUS, assessment.effective)
        assertEquals(Enforcement.APPROVE, assessment.enforcement)
    }

    @Test
    fun harmless_navigation_is_allowed() {
        val assessment = RiskGate.assess(Action(type = ActionType.BACK))
        assertEquals(Enforcement.ALLOW, assessment.enforcement)
        assertEquals(ActionRisk.SAFE, assessment.effective)
    }
}
