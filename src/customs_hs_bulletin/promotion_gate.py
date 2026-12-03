"""影子转正闸门的根级兼容入口（实现位于 ``shadow_promotion`` 子包）。"""

from customs_hs_bulletin.shadow_promotion.contracts import (
    ComparisonVerdict,
    ConclusionAdjudication,
    ConclusionRecord,
    PromotionReceipt,
    RevocationAdjudicationOutcome,
    ShadowVerification,
)
from customs_hs_bulletin.shadow_promotion.service import (
    PromotionGate,
    PromotionGateService,
    PromotionManager,
    PromotionService,
    ShadowPromotionGate,
    ShadowPromotionManager,
    ShadowPromotionService,
)

__all__ = [
    "PromotionGate",
    "PromotionGateService",
    "PromotionService",
    "ShadowPromotionGate",
    "ShadowPromotionManager",
    "PromotionManager",
    "ShadowPromotionService",
    "ComparisonVerdict",
    "ConclusionRecord",
    "ConclusionAdjudication",
    "RevocationAdjudicationOutcome",
    "PromotionReceipt",
    "ShadowVerification",
]
