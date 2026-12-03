"""``shadow_promote_mgr`` 命名别名包；实现位于 ``shadow_promotion`` 子包。"""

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
    report_from_dict,
)

__all__ = [
    "ShadowPromotionService",
    "ShadowPromotionManager",
    "PromotionGateService",
    "PromotionService",
    "PromotionGate",
    "ShadowPromotionGate",
    "PromotionManager",
    "report_from_dict",
    "ComparisonVerdict",
    "ConclusionRecord",
    "ConclusionAdjudication",
    "RevocationAdjudicationOutcome",
    "PromotionReceipt",
    "ShadowVerification",
]
