"""转正流程命名的根级兼容模块，实现位于 ``shadow_promotion`` 子包。"""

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
    "ShadowPromotionService",
    "PromotionGateService",
    "PromotionService",
    "PromotionGate",
    "ShadowPromotionGate",
    "ShadowPromotionManager",
    "PromotionManager",
    "ComparisonVerdict",
    "ConclusionRecord",
    "ConclusionAdjudication",
    "RevocationAdjudicationOutcome",
    "PromotionReceipt",
    "ShadowVerification",
]
