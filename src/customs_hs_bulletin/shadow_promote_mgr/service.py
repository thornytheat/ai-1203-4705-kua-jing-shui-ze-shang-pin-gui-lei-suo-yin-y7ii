"""别名：shadow_promote_mgr.service 重导出 M8 转正裁决服务。"""

from customs_hs_bulletin.shadow_promotion.service import (
    DEFAULT_RECHECK_CONFIG,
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
    "DEFAULT_RECHECK_CONFIG",
    "report_from_dict",
]
