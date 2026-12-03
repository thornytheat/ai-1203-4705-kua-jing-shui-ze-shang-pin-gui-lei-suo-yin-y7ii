"""``shadow_promote`` 命名别名包，实现与接口均位于 ``shadow_promotion``。"""

from customs_hs_bulletin.shadow_promotion.contracts import *  # noqa: F401,F403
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
