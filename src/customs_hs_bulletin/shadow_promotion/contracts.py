"""M8 影子转正裁决（Shadow Promotion Gate）的数据契约。

把 M6 双版本归类比对结论登记为可审计、可失效、可逐条裁定的结论集，
并对转正请求提供幂等回执：放行（APPROVED/ISSUED）或拦停（BLOCKED/REJECTED），
每条结论都携带双版本候选裁定证据链，供换版/撤单后的影响面裁定使用。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from customs_hs_bulletin.duty_conflict_check.contracts import ShadowComparisonReport

# ---- 结论集 / 结论条目生命周期状态 ----
VERDICT_VALID = "VALID"          # 结论集仍绑定当前正式世代，可作放行依据候选
VERDICT_INVALIDATED = "INVALIDATED"  # 正式索引换版/撤单后整集失效
VERDICT_CONSUMED = "CONSUMED"    # 该结论集已用于一次放行签发

CONCLUSION_VALID = "VALID"            # 该条结论经裁定仍可作放行依据
CONCLUSION_INVALIDATED = "INVALIDATED"  # 该条结论的依据已失效，禁止作放行依据
CONCLUSION_RECHECK_REQUIRED = "RECHECK_REQUIRED"  # 涉及非首位作废裁定，需定向复验

# ---- 转正决定 ----
DECISION_APPROVED = "APPROVED"
DECISION_BLOCKED = "BLOCKED"
ISSUANCE_ISSUED = "ISSUED"
ISSUANCE_REJECTED = "REJECTED"

# ---- 理由码（reason code）----
RC_REQUEST_ID_REQUIRED = "PROMOTION_REQUEST_ID_REQUIRED"
RC_SHADOW_NOT_FOUND = "SHADOW_GENERATION_NOT_FOUND"
RC_SHADOW_ROLE_INVALID = "SHADOW_ROLE_INVALID"
RC_SHADOW_RULING_MISSING = "SHADOW_RULING_RECORD_MISSING"
RC_SHADOW_REVOKED_BOUND = "SHADOW_BINDS_REVOKED_RULING"
RC_SHADOW_EMPTY = "SHADOW_SNAPSHOT_EMPTY"
RC_SHADOW_MATERIALIZE_FAILED = "SHADOW_SNAPSHOT_MATERIALIZE_FAILED"
RC_VERIFICATION_FAILED = "SHADOW_VERIFICATION_FAILED"
RC_COMPARISON_NOT_FOUND = "COMPARISON_VERDICT_NOT_FOUND"
RC_COMPARISON_REQUIRED = "COMPARISON_REQUIRED_BEFORE_PROMOTE"
RC_VERDICT_INVALIDATED = "COMPARISON_VERDICT_INVALIDATED"
RC_CONCLUSION_NOT_USABLE = "COMPARISON_CONCLUSION_NOT_USABLE"
RC_BLOCKER_ITEM = "BLOCKER_COMPARISON_FINDING"
RC_BLOCKING_TAX_JUMP = "BLOCKING_DUTY_JUMP"
RC_EMPTY_COMPARISON = "EMPTY_COMPARISON_QUERY_SET"
RC_ACTIVE_REPLACED = "ACTIVE_INDEX_VERSION_REPLACED"
RC_REVOCATION_ROLLBACK = "ACTIVE_INDEX_REVOKE_ROLLBACK"
RC_NO_DEPENDENCY = "CONCLUSION_NO_DEPENDENCY_ON_REVOKED_RULING"
RC_TOP_BASIS_VOID = "VOIDED_RULING_IS_TOP_BASIS"
RC_NON_TOP_EVIDENCE = "REVOKED_RULING_IS_NON_TOP_CANDIDATE"
RC_NON_TOP_RECHECK_CONFIRMED = "NON_TOP_REVOKED_TARGETED_RECHECK_CONFIRMED"
RC_RANKING_DRIFT = "RANKING_DRIFT_AFTER_REVOCATION"
RC_TARGETED_REVERIFIED = "TARGETED_REVERIFIED_AFTER_REVOCATION"
RC_PROMOTION_ISSUED = "SHADOW_PROMOTION_ISSUED"
RC_IDEMPOTENT_REPLAY = "IDEMPOTENT_REPLAY_ORIGINAL_RECEIPT"


@dataclass(frozen=True)
class GateReason:
    """转正闸门给出的一条放行/拦停理由。"""

    code: str
    message: str
    level: str = "block"  # block | info
    query_text: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "level": self.level,
            "query_text": self.query_text,
            "details": self.details,
        }


@dataclass(frozen=True)
class VerificationCheck:
    """影子版核验的单项检查结果。"""

    code: str
    ok: bool
    message: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "ok": self.ok,
            "message": self.message,
            "details": self.details,
        }


@dataclass(frozen=True)
class ShadowVerification:
    """影子世代在转正前的核验报告（结构完整性 + 作废裁定回流检查）。"""

    shadow_generation_id: int
    ok: bool
    checks: tuple[VerificationCheck, ...]
    bound_ruling_ids: tuple[str, ...]
    missing_ruling_ids: tuple[str, ...]
    revoked_bound_ids: tuple[str, ...]
    document_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "shadow_generation_id": self.shadow_generation_id,
            "ok": self.ok,
            "checks": [check.to_dict() for check in self.checks],
            "bound_ruling_ids": list(self.bound_ruling_ids),
            "missing_ruling_ids": list(self.missing_ruling_ids),
            "revoked_bound_ids": list(self.revoked_bound_ids),
            "document_count": self.document_count,
        }


@dataclass(frozen=True)
class ConclusionRecord:
    """单条比对结论的持久化记录：差异裁决 + 双版本证据链 + 当前有效性裁定。"""

    conclusion_id: str
    comparison_id: str
    position: int
    query_text: str
    diff_kind: str
    severity: str
    adjudication_text: str
    active_generation: int
    shadow_generation: int
    active_hs_code: str | None
    shadow_hs_code: str | None
    active_mfn_rate: float | None
    shadow_mfn_rate: float | None
    duty_rate_delta: float
    active_top_ruling_id: str | None
    shadow_top_ruling_id: str | None
    active_candidate_ids: tuple[str, ...]
    shadow_candidate_ids: tuple[str, ...]
    status: str
    validity_reason_code: str
    validity_reason: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "conclusion_id": self.conclusion_id,
            "comparison_id": self.comparison_id,
            "position": self.position,
            "query_text": self.query_text,
            "diff_kind": self.diff_kind,
            "severity": self.severity,
            "adjudication": self.adjudication_text,
            "active_generation": self.active_generation,
            "shadow_generation": self.shadow_generation,
            "active_hs_code": self.active_hs_code,
            "shadow_hs_code": self.shadow_hs_code,
            "active_mfn_rate": self.active_mfn_rate,
            "shadow_mfn_rate": self.shadow_mfn_rate,
            "duty_rate_delta": round(self.duty_rate_delta, 4),
            "active_top_ruling_id": self.active_top_ruling_id,
            "shadow_top_ruling_id": self.shadow_top_ruling_id,
            "active_candidate_ids": list(self.active_candidate_ids),
            "shadow_candidate_ids": list(self.shadow_candidate_ids),
            "status": self.status,
            "validity_reason_code": self.validity_reason_code,
            "validity_reason": self.validity_reason,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class ComparisonVerdict:
    """一次双版本比对登记形成的结论集（报告 + 逐条结论 + 集合级失效状态）。"""

    comparison_id: str
    active_generation: int
    shadow_generation: int
    config_fingerprint: str
    query_set_hash: str
    queries: tuple[str, ...]
    decision: str  # PASS / BLOCK（沿用 M6 promotion_recommended）
    status: str
    invalidation_reason_code: str | None
    invalidation_reason: str | None
    created_at: str
    invalidated_at: str | None
    report: ShadowComparisonReport
    conclusions: tuple[ConclusionRecord, ...]

    @property
    def usable_conclusions(self) -> tuple[ConclusionRecord, ...]:
        return tuple(item for item in self.conclusions if item.status == CONCLUSION_VALID)

    def to_dict(self) -> dict[str, Any]:
        return {
            "comparison_id": self.comparison_id,
            "active_generation": self.active_generation,
            "shadow_generation": self.shadow_generation,
            "config_fingerprint": self.config_fingerprint,
            "query_set_hash": self.query_set_hash,
            "queries": list(self.queries),
            "decision": self.decision,
            "status": self.status,
            "invalidation_reason_code": self.invalidation_reason_code,
            "invalidation_reason": self.invalidation_reason,
            "created_at": self.created_at,
            "invalidated_at": self.invalidated_at,
            "report": self.report.to_dict(),
            "conclusions": [item.to_dict() for item in self.conclusions],
        }


@dataclass(frozen=True)
class ConclusionAdjudication:
    """撤单/换版事件后对单条结论的有效性裁定结果。"""

    conclusion_id: str
    comparison_id: str
    query_text: str
    status: str
    reason_code: str
    reason: str
    dependency_role: str  # none / top_basis / non_top_candidate
    matched_revoked_ruling_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "conclusion_id": self.conclusion_id,
            "comparison_id": self.comparison_id,
            "query_text": self.query_text,
            "status": self.status,
            "reason_code": self.reason_code,
            "reason": self.reason,
            "dependency_role": self.dependency_role,
            "matched_revoked_ruling_ids": list(self.matched_revoked_ruling_ids),
        }


@dataclass(frozen=True)
class RevocationAdjudicationOutcome:
    """一次正式索引撤单更新触发的批量结论裁定结果。"""

    event: str
    ticket_id: str | None
    from_generation: int | None
    new_generation: int | None
    revoked_ruling_ids: tuple[str, ...]
    comparison_ids: tuple[str, ...]
    adjudications: tuple[ConclusionAdjudication, ...]
    valid_count: int
    invalidated_count: int
    recheck_required_count: int
    targeted_rechecked_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "event": self.event,
            "ticket_id": self.ticket_id,
            "from_generation": self.from_generation,
            "new_generation": self.new_generation,
            "revoked_ruling_ids": list(self.revoked_ruling_ids),
            "comparison_ids": list(self.comparison_ids),
            "adjudications": [item.to_dict() for item in self.adjudications],
            "valid_count": self.valid_count,
            "invalidated_count": self.invalidated_count,
            "recheck_required_count": self.recheck_required_count,
            "targeted_rechecked_count": self.targeted_rechecked_count,
        }


@dataclass(frozen=True)
class PromotionReceipt:
    """转正请求回执：同一 request_id 重试永远返回同一回执，不重复签发世代。"""

    request_id: str
    receipt_id: str
    decision: str
    issuance_status: str
    shadow_generation_id: int
    comparison_id: str | None
    issued_generation: int | None
    config_fingerprint: str | None
    reasons: tuple[GateReason, ...]
    verification: ShadowVerification | None
    excluded_revoked_ruling_ids: tuple[str, ...]
    idempotent_replay: bool
    created_at: str
    snapshot_path: str | None
    request_fingerprint: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "receipt_id": self.receipt_id,
            "decision": self.decision,
            "issuance_status": self.issuance_status,
            "shadow_generation_id": self.shadow_generation_id,
            "comparison_id": self.comparison_id,
            "issued_generation": self.issued_generation,
            "config_fingerprint": self.config_fingerprint,
            "reasons": [reason.to_dict() for reason in self.reasons],
            "verification": self.verification.to_dict() if self.verification is not None else None,
            "excluded_revoked_ruling_ids": list(self.excluded_revoked_ruling_ids),
            "idempotent_replay": self.idempotent_replay,
            "created_at": self.created_at,
            "snapshot_path": self.snapshot_path,
            "request_fingerprint": self.request_fingerprint,
        }

    def to_dict(self) -> dict[str, Any]:
        payload = self.to_payload()
        payload["approved"] = self.decision == DECISION_APPROVED
        payload["blocked"] = self.decision == DECISION_BLOCKED
        return payload

    @classmethod
    def from_payload(cls, payload: dict[str, Any], *, idempotent_replay: bool = False) -> "PromotionReceipt":
        verification_payload = payload.get("verification")
        verification = None
        if isinstance(verification_payload, dict):
            verification = ShadowVerification(
                shadow_generation_id=int(verification_payload["shadow_generation_id"]),
                ok=bool(verification_payload["ok"]),
                checks=tuple(
                    VerificationCheck(
                        code=str(check["code"]),
                        ok=bool(check["ok"]),
                        message=str(check["message"]),
                        details=dict(check.get("details", {})),
                    )
                    for check in verification_payload.get("checks", [])
                ),
                bound_ruling_ids=tuple(verification_payload.get("bound_ruling_ids", ())),
                missing_ruling_ids=tuple(verification_payload.get("missing_ruling_ids", ())),
                revoked_bound_ids=tuple(verification_payload.get("revoked_bound_ids", ())),
                document_count=int(verification_payload.get("document_count", 0)),
            )
        return cls(
            request_id=str(payload["request_id"]),
            receipt_id=str(payload["receipt_id"]),
            decision=str(payload["decision"]),
            issuance_status=str(payload["issuance_status"]),
            shadow_generation_id=int(payload["shadow_generation_id"]),
            comparison_id=payload.get("comparison_id"),
            issued_generation=int(payload["issued_generation"]) if payload.get("issued_generation") is not None else None,
            config_fingerprint=payload.get("config_fingerprint"),
            reasons=tuple(
                GateReason(
                    code=str(reason["code"]),
                    message=str(reason["message"]),
                    level=str(reason.get("level", "block")),
                    query_text=reason.get("query_text"),
                    details=dict(reason.get("details", {})),
                )
                for reason in payload.get("reasons", [])
            ),
            verification=verification,
            excluded_revoked_ruling_ids=tuple(payload.get("excluded_revoked_ruling_ids", ())),
            idempotent_replay=idempotent_replay,
            created_at=str(payload["created_at"]),
            snapshot_path=payload.get("snapshot_path"),
            request_fingerprint=payload.get("request_fingerprint"),
        )
