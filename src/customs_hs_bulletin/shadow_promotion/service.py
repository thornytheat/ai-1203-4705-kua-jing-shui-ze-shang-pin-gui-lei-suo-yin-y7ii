"""M8 影子转正裁决服务：比对结论登记、转正闸门、幂等回执与撤单影响面裁定。

设计要点：
- 每次 M6 双版本比对都登记为一个 ``ComparisonVerdict`` 结论集，逐条结论保存
  双版本首选/候选裁定证据链（ruling_id），结论与世代绑定；
- 转正请求以客户端 ``request_id`` 为幂等键：首次请求按“影子核验 + 阻断级
  税率跳变 + 结论有效性裁定”放行或拦停并签发新正式世代；重试原样返回原回执，
  绝不重复签发；
- 正式索引因换版（新 active 世代）更新时，绑定旧正式世代的结论集整集随即失效；
  因撤单更新时不做昂贵的全量重验，而是按证据链逐条裁定：
  作废裁定构成首选依据的结论失效；仅作为未排首位候选的结论做定向复验；
  与作废裁定无依赖的结论继续作放行依据。
"""

from __future__ import annotations

import hashlib
import json
import threading
import uuid
from pathlib import Path
from typing import Any, Sequence

from customs_hs_bulletin.duty_conflict_check.contracts import (
    QueryDiffItem,
    ShadowComparisonReport,
)
from customs_hs_bulletin.duty_conflict_check.service import DutyConflictChecker
from customs_hs_bulletin.shadow_index_pub.service import (
    ShadowIndexPublisher,
    compute_config_fingerprint,
)
from customs_hs_bulletin.shadow_promotion.contracts import (
    CONCLUSION_INVALIDATED,
    CONCLUSION_RECHECK_REQUIRED,
    CONCLUSION_VALID,
    DECISION_APPROVED,
    DECISION_BLOCKED,
    ISSUANCE_ISSUED,
    ISSUANCE_REJECTED,
    RC_ACTIVE_REPLACED,
    RC_BLOCKER_ITEM,
    RC_BLOCKING_TAX_JUMP,
    RC_COMPARISON_NOT_FOUND,
    RC_COMPARISON_REQUIRED,
    RC_CONCLUSION_NOT_USABLE,
    RC_EMPTY_COMPARISON,
    RC_IDEMPOTENT_REPLAY,
    RC_NON_TOP_EVIDENCE,
    RC_NON_TOP_RECHECK_CONFIRMED,
    RC_NO_DEPENDENCY,
    RC_PROMOTION_ISSUED,
    RC_RANKING_DRIFT,
    RC_REVOCATION_ROLLBACK,
    RC_SHADOW_EMPTY,
    RC_SHADOW_MATERIALIZE_FAILED,
    RC_SHADOW_NOT_FOUND,
    RC_SHADOW_RULING_MISSING,
    RC_SHADOW_REVOKED_BOUND,
    RC_SHADOW_ROLE_INVALID,
    RC_TOP_BASIS_VOID,
    RC_TARGETED_REVERIFIED,
    RC_VERDICT_INVALIDATED,
    RC_VERIFICATION_FAILED,
    VERDICT_CONSUMED,
    VERDICT_INVALIDATED,
    VERDICT_VALID,
    ComparisonVerdict,
    ConclusionAdjudication,
    ConclusionRecord,
    GateReason,
    PromotionReceipt,
    RevocationAdjudicationOutcome,
    ShadowVerification,
    VerificationCheck,
)
from customs_hs_bulletin.tariff_db import (
    TariffSqliteGateway,
    atomic_write_json,
    utc_now_iso,
)

# 定向复验在调用方未显式提供权重时使用的规范排序配置（与 configs/bm25_weights.json 对齐）。
DEFAULT_RECHECK_CONFIG: dict[str, Any] = {
    "config_version": "rank-2026.06",
    "k1": 1.35,
    "b": 0.72,
    "title_boost": 2.1,
    "chapter_boost": 1.4,
    "fusion_method": "zscore_calibrated",
    "bm25_weight": 0.62,
    "semantic_weight": 0.38,
    "ips_decay": 0.85,
    "rrf_k": 60,
    "top_k": 5,
}


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12].upper()}"


def _query_set_hash(queries: Sequence[str]) -> str:
    canonical = "\n".join(str(q).strip() for q in queries if str(q).strip())
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def report_from_dict(data: dict[str, Any]) -> ShadowComparisonReport:
    """把落盘的比对报告 JSON 重建为 M6 报告对象（证据元组还原）。"""
    items: list[QueryDiffItem] = []
    for raw in data.get("items", []):
        items.append(
            QueryDiffItem(
                query_text=str(raw["query_text"]),
                active_hs_code=raw.get("active_hs_code"),
                shadow_hs_code=raw.get("shadow_hs_code"),
                active_mfn_rate=raw.get("active_mfn_rate"),
                shadow_mfn_rate=raw.get("shadow_mfn_rate"),
                duty_rate_delta=float(raw.get("duty_rate_delta", 0.0)),
                diff_kind=str(raw["diff_kind"]),
                severity=str(raw["severity"]),
                adjudication=str(raw["adjudication"]),
                active_top_ruling_id=raw.get("active_top_ruling_id"),
                shadow_top_ruling_id=raw.get("shadow_top_ruling_id"),
                active_candidate_ids=tuple(raw.get("active_candidate_ids", [])),
                shadow_candidate_ids=tuple(raw.get("shadow_candidate_ids", [])),
            )
        )
    return ShadowComparisonReport(
        active_generation=int(data["active_generation"]),
        shadow_generation=int(data["shadow_generation"]),
        total_queries=int(data.get("total_queries", len(items))),
        changed_hs_count=int(data.get("changed_hs_count", 0)),
        duty_jump_count=int(data.get("duty_jump_count", 0)),
        empty_both_count=int(data.get("empty_both_count", 0)),
        agreement_rate=float(data.get("agreement_rate", 0.0)),
        promotion_recommended=bool(data.get("promotion_recommended", False)),
        decision_reason=str(data.get("decision_reason", "")),
        items=tuple(items),
    )


class ShadowPromotionService:
    """登记双版本比对结论、执行转正闸门、维护幂等回执与结论有效性裁定。"""

    def __init__(
        self,
        gateway: TariffSqliteGateway,
        publisher: ShadowIndexPublisher,
        conflict_checker: DutyConflictChecker,
        vault: Any | None = None,
        snapshot_dir: str | Path | None = None,
        max_duty_jump_pct: float = 5.0,
    ) -> None:
        self.gateway = gateway
        self.publisher = publisher
        self.checker = conflict_checker
        self.engine = conflict_checker.engine
        self.vault = vault
        self.snapshot_dir = Path(snapshot_dir) if snapshot_dir is not None else None
        self.max_duty_jump_pct = float(max_duty_jump_pct)
        # 进程内串行化同一进程的转正签发；DB 主键 request_id 提供跨进程幂等兜底。
        self._submit_lock = threading.Lock()

    # ------------------------------------------------------------------
    # 比对结论登记与读取
    # ------------------------------------------------------------------

    def record_comparison(
        self,
        report: ShadowComparisonReport,
        queries: Sequence[str] | None = None,
        config_fingerprint: str | None = None,
    ) -> ComparisonVerdict:
        """把一次 M6 比对报告登记为持久化结论集，并为每条结论保存证据链。"""
        query_list = tuple(
            str(q).strip()
            for q in (queries if queries is not None else [item.query_text for item in report.items])
            if str(q).strip()
        )
        comparison_id = _new_id("CMP")
        now_ts = utc_now_iso()
        verdict_config_fp = config_fingerprint or compute_config_fingerprint(
            {"active_generation": report.active_generation, "shadow_generation": report.shadow_generation}
        )
        conclusions: list[ConclusionRecord] = []
        conclusion_rows: list[tuple[Any, ...]] = []
        for position, item in enumerate(report.items):
            conclusion_id = _new_id("CON")
            reason_code = "CONCLUSION_RECORDED_FRESH"
            reason = "结论随比对报告首次登记，证据链完整，当前可作放行依据候选"
            record = ConclusionRecord(
                conclusion_id=conclusion_id,
                comparison_id=comparison_id,
                position=position,
                query_text=item.query_text,
                diff_kind=item.diff_kind,
                severity=item.severity,
                adjudication_text=item.adjudication,
                active_generation=report.active_generation,
                shadow_generation=report.shadow_generation,
                active_hs_code=item.active_hs_code,
                shadow_hs_code=item.shadow_hs_code,
                active_mfn_rate=item.active_mfn_rate,
                shadow_mfn_rate=item.shadow_mfn_rate,
                duty_rate_delta=item.duty_rate_delta,
                active_top_ruling_id=item.active_top_ruling_id,
                shadow_top_ruling_id=item.shadow_top_ruling_id,
                active_candidate_ids=tuple(item.active_candidate_ids),
                shadow_candidate_ids=tuple(item.shadow_candidate_ids),
                status=CONCLUSION_VALID,
                validity_reason_code=reason_code,
                validity_reason=reason,
                updated_at=now_ts,
            )
            conclusions.append(record)
            conclusion_rows.append(
                (
                    conclusion_id,
                    comparison_id,
                    position,
                    item.query_text,
                    item.diff_kind,
                    item.severity,
                    item.adjudication,
                    report.active_generation,
                    report.shadow_generation,
                    item.active_hs_code,
                    item.shadow_hs_code,
                    item.active_mfn_rate,
                    item.shadow_mfn_rate,
                    item.duty_rate_delta,
                    item.active_top_ruling_id,
                    item.shadow_top_ruling_id,
                    json.dumps(list(item.active_candidate_ids), ensure_ascii=False),
                    json.dumps(list(item.shadow_candidate_ids), ensure_ascii=False),
                    CONCLUSION_VALID,
                    reason_code,
                    reason,
                    now_ts,
                )
            )

        verdict = ComparisonVerdict(
            comparison_id=comparison_id,
            active_generation=report.active_generation,
            shadow_generation=report.shadow_generation,
            config_fingerprint=verdict_config_fp,
            query_set_hash=_query_set_hash(query_list),
            queries=query_list,
            decision="PASS" if report.promotion_recommended else "BLOCK",
            status=VERDICT_VALID,
            invalidation_reason_code=None,
            invalidation_reason=None,
            created_at=now_ts,
            invalidated_at=None,
            report=report,
            conclusions=tuple(conclusions),
        )

        with self.gateway.transaction() as conn:
            conn.execute(
                """
                INSERT INTO comparison_verdicts
                (comparison_id, active_generation, shadow_generation, config_fingerprint,
                 query_set_hash, queries_json, report_json, decision, status,
                 invalidation_reason_code, invalidation_reason, created_at, invalidated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    comparison_id,
                    report.active_generation,
                    report.shadow_generation,
                    verdict_config_fp,
                    verdict.query_set_hash,
                    json.dumps(list(query_list), ensure_ascii=False),
                    json.dumps(report.to_dict(), ensure_ascii=False),
                    verdict.decision,
                    VERDICT_VALID,
                    None,
                    None,
                    now_ts,
                    None,
                ),
            )
            conn.executemany(
                """
                INSERT INTO comparison_conclusions
                (conclusion_id, comparison_id, position, query_text, diff_kind, severity,
                 adjudication_text, active_generation, shadow_generation, active_hs_code,
                 shadow_hs_code, active_mfn_rate, shadow_mfn_rate, duty_rate_delta,
                 active_top_ruling_id, shadow_top_ruling_id, active_candidate_ids_json,
                 shadow_candidate_ids_json, status, validity_reason_code, validity_reason,
                 updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                conclusion_rows,
            )
        return verdict

    def run_comparison(
        self,
        queries: Sequence[str],
        config: dict[str, Any],
        active_generation_id: int | None = None,
        shadow_generation_id: int | None = None,
        persist: bool = True,
    ) -> ComparisonVerdict:
        """加载指定（或当前 active/shadow）世代快照，执行 M6 比对并登记结论集。"""
        if active_generation_id is not None:
            active_snapshot = self.publisher.load_snapshot(config=config, generation_id=int(active_generation_id))
        else:
            active_snapshot = self.publisher.load_snapshot(config=config, role="active")
        if shadow_generation_id is not None:
            shadow_snapshot = self.publisher.load_snapshot(config=config, generation_id=int(shadow_generation_id))
        else:
            shadow_snapshot = self.publisher.load_snapshot(config=config, role="shadow")

        report = self.checker.compare_snapshots(
            active_snapshot=active_snapshot,
            shadow_snapshot=shadow_snapshot,
            queries=queries,
            config=config,
        )
        if not persist:
            return ComparisonVerdict(
                comparison_id=_new_id("CMP"),
                active_generation=report.active_generation,
                shadow_generation=report.shadow_generation,
                config_fingerprint=compute_config_fingerprint(config),
                query_set_hash=_query_set_hash(queries),
                queries=tuple(str(q).strip() for q in queries if str(q).strip()),
                decision="PASS" if report.promotion_recommended else "BLOCK",
                status=VERDICT_VALID,
                invalidation_reason_code=None,
                invalidation_reason=None,
                created_at=utc_now_iso(),
                invalidated_at=None,
                report=report,
                conclusions=(),
            )
        verdict = self.record_comparison(
            report,
            queries=queries,
            config_fingerprint=compute_config_fingerprint(config),
        )
        return verdict

    def _row_to_verdict(self, row: dict[str, Any]) -> ComparisonVerdict | None:
        report = report_from_dict(json.loads(str(row["report_json"])))
        conclusion_rows = self.gateway.fetch_all(
            "SELECT * FROM comparison_conclusions WHERE comparison_id = ? ORDER BY position ASC",
            (str(row["comparison_id"]),),
        )
        conclusions = tuple(self._row_to_conclusion(crow) for crow in conclusion_rows)
        return ComparisonVerdict(
            comparison_id=str(row["comparison_id"]),
            active_generation=int(row["active_generation"]),
            shadow_generation=int(row["shadow_generation"]),
            config_fingerprint=str(row["config_fingerprint"]),
            query_set_hash=str(row["query_set_hash"]),
            queries=tuple(json.loads(str(row["queries_json"]))),
            decision=str(row["decision"]),
            status=str(row["status"]),
            invalidation_reason_code=row["invalidation_reason_code"],
            invalidation_reason=row["invalidation_reason"],
            created_at=str(row["created_at"]),
            invalidated_at=row["invalidated_at"],
            report=report,
            conclusions=conclusions,
        )

    def _row_to_conclusion(self, row: dict[str, Any]) -> ConclusionRecord:
        return ConclusionRecord(
            conclusion_id=str(row["conclusion_id"]),
            comparison_id=str(row["comparison_id"]),
            position=int(row["position"]),
            query_text=str(row["query_text"]),
            diff_kind=str(row["diff_kind"]),
            severity=str(row["severity"]),
            adjudication_text=str(row["adjudication_text"]),
            active_generation=int(row["active_generation"]),
            shadow_generation=int(row["shadow_generation"]),
            active_hs_code=row["active_hs_code"],
            shadow_hs_code=row["shadow_hs_code"],
            active_mfn_rate=float(row["active_mfn_rate"]) if row["active_mfn_rate"] is not None else None,
            shadow_mfn_rate=float(row["shadow_mfn_rate"]) if row["shadow_mfn_rate"] is not None else None,
            duty_rate_delta=float(row["duty_rate_delta"]),
            active_top_ruling_id=row["active_top_ruling_id"],
            shadow_top_ruling_id=row["shadow_top_ruling_id"],
            active_candidate_ids=tuple(json.loads(str(row["active_candidate_ids_json"]))),
            shadow_candidate_ids=tuple(json.loads(str(row["shadow_candidate_ids_json"]))),
            status=str(row["status"]),
            validity_reason_code=str(row["validity_reason_code"]),
            validity_reason=str(row["validity_reason"]),
            updated_at=str(row["updated_at"]),
        )

    def get_verdict(self, comparison_id: str) -> ComparisonVerdict | None:
        row = self.gateway.fetch_one(
            "SELECT * FROM comparison_verdicts WHERE comparison_id = ?",
            (comparison_id,),
        )
        return self._row_to_verdict(row) if row is not None else None

    def list_verdicts(self, limit: int = 50) -> list[ComparisonVerdict]:
        rows = self.gateway.fetch_all(
            "SELECT * FROM comparison_verdicts ORDER BY created_at DESC, comparison_id DESC LIMIT ?",
            (max(1, int(limit)),),
        )
        return [verdict for row in rows if (verdict := self._row_to_verdict(row)) is not None]

    def latest_valid_verdict_for_shadow(
        self,
        shadow_generation_id: int,
        active_generation_id: int | None = None,
    ) -> ComparisonVerdict | None:
        sql = (
            "SELECT * FROM comparison_verdicts WHERE shadow_generation = ? AND status = 'VALID' "
            + ("AND active_generation = ? " if active_generation_id is not None else "")
            + "ORDER BY created_at DESC, comparison_id DESC LIMIT 1"
        )
        params: tuple[Any, ...] = (shadow_generation_id,)
        if active_generation_id is not None:
            params = (shadow_generation_id, active_generation_id)
        row = self.gateway.fetch_one(sql, params)
        return self._row_to_verdict(row) if row is not None else None

    # ------------------------------------------------------------------
    # 影子版核验
    # ------------------------------------------------------------------

    def _current_revoked_ids(self) -> tuple[str, ...]:
        rows = self.gateway.fetch_all("SELECT ruling_id FROM tariff_rulings WHERE status = 'revoked'")
        return tuple(str(row["ruling_id"]) for row in rows)

    def verify_shadow(
        self,
        shadow_generation_id: int | None,
        config: dict[str, Any] | None = None,
    ) -> ShadowVerification:
        """核验影子世代存在性、角色、裁定记录完整性与快照可物化性。

        绑定了已作废裁定会作为风险检查项返回（``RC_SHADOW_REVOKED_BOUND``）：
        该风险由结论证据裁定与转正签发时的作废过滤共同兜底，不单独构成结构核验失败。
        """
        gid = int(shadow_generation_id) if shadow_generation_id is not None else 0
        if shadow_generation_id is None:
            return ShadowVerification(
                shadow_generation_id=0,
                ok=False,
                checks=(
                    VerificationCheck(
                        RC_SHADOW_NOT_FOUND,
                        False,
                        "当前没有可用的影子世代（role='shadow' 的 current 世代不存在）",
                    ),
                ),
                bound_ruling_ids=(),
                missing_ruling_ids=(),
                revoked_bound_ids=(),
                document_count=0,
            )

        meta = self.publisher.get_generation_meta(gid)
        if meta is None:
            return ShadowVerification(
                shadow_generation_id=gid,
                ok=False,
                checks=(
                    VerificationCheck(RC_SHADOW_NOT_FOUND, False, f"影子世代 {gid} 不存在于索引世代表"),
                ),
                bound_ruling_ids=(),
                missing_ruling_ids=(),
                revoked_bound_ids=(),
                document_count=0,
            )

        checks: list[VerificationCheck] = []
        if meta.role != "shadow":
            checks.append(
                VerificationCheck(
                    RC_SHADOW_ROLE_INVALID,
                    False,
                    f"世代 {gid} 的角色为 '{meta.role}'，转正目标必须是 shadow 世代",
                    {"actual_role": meta.role},
                )
            )
        else:
            checks.append(
                VerificationCheck("SHADOW_ROLE_OK", True, f"世代 {gid} 角色确认为 shadow，截止日 {meta.as_of_date}")
            )

        bound = tuple(meta.ruling_ids)
        missing: tuple[str, ...] = ()
        revoked_bound: tuple[str, ...] = ()
        if bound:
            placeholders = ",".join("?" for _ in bound)
            rows = self.gateway.fetch_all(
                f"SELECT ruling_id, status FROM tariff_rulings WHERE ruling_id IN ({placeholders})",
                bound,
            )
            status_map = {str(row["ruling_id"]): str(row["status"]) for row in rows}
            missing = tuple(rid for rid in bound if rid not in status_map)
            revoked_bound = tuple(rid for rid in bound if status_map.get(rid) == "revoked")
            if missing:
                checks.append(
                    VerificationCheck(
                        RC_SHADOW_RULING_MISSING,
                        False,
                        f"影子世代绑定的裁定记录缺失：{list(missing)}",
                        {"missing_ruling_ids": list(missing)},
                    )
                )
            else:
                checks.append(
                    VerificationCheck("SHADOW_RULING_RECORDS_OK", True, f"影子世代绑定的 {len(bound)} 条裁定记录均存在")
                )
            if revoked_bound:
                checks.append(
                    VerificationCheck(
                        RC_SHADOW_REVOKED_BOUND,
                        True,
                        f"影子世代仍绑定 {len(revoked_bound)} 条已作废裁定 {list(revoked_bound)}；"
                        "转正签发将剔除这些裁定，且引用它们的比对结论必须先经有效性裁定",
                        {"revoked_bound_ids": list(revoked_bound)},
                    )
                )
            else:
                checks.append(VerificationCheck("SHADOW_NO_REVOKED_BOUND", True, "影子世代未绑定任何已作废裁定"))

        document_count = 0
        if config is not None:
            try:
                snapshot = self.publisher.load_snapshot(config=config, generation_id=gid)
                document_count = len(snapshot.documents)
                if document_count <= 0:
                    checks.append(
                        VerificationCheck(RC_SHADOW_EMPTY, False, f"影子世代 {gid} 物化后文档数为 0，无法支撑归类核验")
                    )
                else:
                    checks.append(
                        VerificationCheck(
                            "SHADOW_SNAPSHOT_MATERIALIZED",
                            True,
                            f"影子快照物化成功，文档数 {document_count}，词表 {len(snapshot.idf_table)}",
                            {"document_count": document_count},
                        )
                    )
            except Exception as exc:  # 物化失败本身就是核验不通过
                checks.append(
                    VerificationCheck(
                        RC_SHADOW_MATERIALIZE_FAILED,
                        False,
                        f"影子世代 {gid} 快照物化失败：{exc}",
                    )
                )

        structural_ok = all(check.ok or check.code == RC_SHADOW_REVOKED_BOUND for check in checks)
        return ShadowVerification(
            shadow_generation_id=gid,
            ok=structural_ok,
            checks=tuple(checks),
            bound_ruling_ids=bound,
            missing_ruling_ids=missing,
            revoked_bound_ids=revoked_bound,
            document_count=document_count,
        )

    # ------------------------------------------------------------------
    # 转正闸门与幂等回执
    # ------------------------------------------------------------------

    def _evaluate_gate(
        self,
        *,
        verification: ShadowVerification,
        verdict: ComparisonVerdict | None,
    ) -> list[GateReason]:
        """汇总影子核验、结论集时效与阻断级差异，返回全部拦停理由（空列表即放行）。"""
        reasons: list[GateReason] = []

        for check in verification.checks:
            if not check.ok and check.code != RC_SHADOW_REVOKED_BOUND:
                reasons.append(
                    GateReason(
                        code=check.code,
                        message=f"影子版核验未通过（{check.code}）：{check.message}",
                        details={"category": RC_VERIFICATION_FAILED, **check.to_dict()},
                    )
                )
        if verification.revoked_bound_ids:
            reasons.append(
                GateReason(
                    RC_SHADOW_REVOKED_BOUND,
                    "影子版绑定已作废裁定 "
                    f"{list(verification.revoked_bound_ids)}；转正签发会剔除，"
                    "但相关比对结论必须已裁定为有效或被定向复验确认",
                    level="info",
                    details={"revoked_bound_ids": list(verification.revoked_bound_ids)},
                )
            )

        if verdict is None:
            reasons.append(
                GateReason(
                    RC_COMPARISON_REQUIRED,
                    "转正前必须先对该影子世代执行双版本归类比对并登记结论（策略 require_shadow_diff_before_promote）",
                )
            )
            return reasons

        if verdict.status == VERDICT_INVALIDATED:
            reasons.append(
                GateReason(
                    RC_VERDICT_INVALIDATED,
                    f"比对结论集 {verdict.comparison_id} 已失效"
                    f"（{verdict.invalidation_reason_code or 'UNKNOWN'}：{verdict.invalidation_reason or ''}），"
                    "不能作为转正放行依据，请重新比对",
                    details={
                        "comparison_id": verdict.comparison_id,
                        "active_generation": verdict.active_generation,
                        "shadow_generation": verdict.shadow_generation,
                    },
                )
            )

        current_revoked = set(self._current_revoked_ids())
        for conclusion in verdict.conclusions:
            if conclusion.status == CONCLUSION_INVALIDATED:
                reasons.append(
                    GateReason(
                        RC_CONCLUSION_NOT_USABLE,
                        f"结论[{conclusion.query_text}]已被裁定失效"
                        f"（{conclusion.validity_reason_code}）：{conclusion.validity_reason}",
                        query_text=conclusion.query_text,
                        details={
                            "conclusion_id": conclusion.conclusion_id,
                            "reason_code": conclusion.validity_reason_code,
                        },
                    )
                )
            elif conclusion.status == CONCLUSION_RECHECK_REQUIRED:
                reasons.append(
                    GateReason(
                        RC_CONCLUSION_NOT_USABLE,
                        f"结论[{conclusion.query_text}]涉及未排首位的作废裁定，尚待定向复验，"
                        "复验确认前不能作放行依据",
                        query_text=conclusion.query_text,
                        details={
                            "conclusion_id": conclusion.conclusion_id,
                            "reason_code": conclusion.validity_reason_code,
                        },
                    )
                )
            # 闸门自身的新鲜度兜底：无论持久化裁定状态如何，作废裁定一旦成为首选依据即拦停
            top_basis = list(
                dict.fromkeys(
                    rid
                    for rid in (conclusion.active_top_ruling_id, conclusion.shadow_top_ruling_id)
                    if rid and rid in current_revoked
                )
            )
            if top_basis:
                reasons.append(
                    GateReason(
                        RC_TOP_BASIS_VOID,
                        f"结论[{conclusion.query_text}]的首选依据裁定 {top_basis} 已作废，"
                        "作废裁定不得随影子版回流，禁止转正",
                        query_text=conclusion.query_text,
                        details={"voided_top_ruling_ids": top_basis},
                    )
                )

        for item in verdict.report.items:
            if item.severity == "blocker":
                reasons.append(
                    GateReason(
                        RC_BLOCKER_ITEM,
                        f"阻断级比对差异：查询“{item.query_text}”｜{item.diff_kind}｜{item.adjudication}",
                        query_text=item.query_text,
                        details={
                            "diff_kind": item.diff_kind,
                            "active_hs_code": item.active_hs_code,
                            "shadow_hs_code": item.shadow_hs_code,
                            "duty_rate_delta": round(item.duty_rate_delta, 4),
                        },
                    )
                )
                if abs(item.duty_rate_delta) >= self.max_duty_jump_pct - 1e-9:
                    reasons.append(
                        GateReason(
                            RC_BLOCKING_TAX_JUMP,
                            f"阻断级税率跳变：查询“{item.query_text}”HS 编码 "
                            f"{item.active_hs_code}→{item.shadow_hs_code}，税率 "
                            f"{item.active_mfn_rate}%→{item.shadow_mfn_rate}%"
                            f"（{item.duty_rate_delta:+.2f} 个百分点），"
                            f"达到/超过阻断阈值 {self.max_duty_jump_pct:.2f}%，不能转正",
                            query_text=item.query_text,
                            details={
                                "active_hs_code": item.active_hs_code,
                                "shadow_hs_code": item.shadow_hs_code,
                                "active_mfn_rate": item.active_mfn_rate,
                                "shadow_mfn_rate": item.shadow_mfn_rate,
                                "duty_rate_delta": round(item.duty_rate_delta, 4),
                                "threshold_pct": self.max_duty_jump_pct,
                            },
                        )
                    )

        if verdict.report.total_queries == 0:
            reasons.append(
                GateReason(
                    RC_EMPTY_COMPARISON,
                    verdict.report.decision_reason or "比对复核查询集为空，无法给出放行结论",
                )
            )

        return reasons

    def submit_promotion(
        self,
        request_id: str | None = None,
        *,
        shadow_generation_id: int | None = None,
        comparison_id: str | None = None,
        queries: Sequence[str] | None = None,
        config: dict[str, Any] | None = None,
        operator: str = "api_reviewer",
        note: str = "",
        comparison_report: ShadowComparisonReport | dict[str, Any] | None = None,
    ) -> PromotionReceipt:
        """提交影子转正请求；同 request_id 重试返回原回执，不重复签发。"""
        request_id = (str(request_id).strip() if request_id else "") or _new_id("PRQ")
        cfg = dict(config or DEFAULT_RECHECK_CONFIG)
        config_fp = compute_config_fingerprint(cfg)

        with self._submit_lock:
            existing = self.get_receipt(request_id)
            if existing is not None:
                # 幂等重试：原样返回首次回执，仅标记本次为回放，不产生任何新世代/新回执
                return PromotionReceipt.from_payload(existing.to_payload(), idempotent_replay=True)

            # 1) 解析目标影子世代
            shadow_meta = None
            if shadow_generation_id is not None:
                shadow_meta = self.publisher.get_generation_meta(int(shadow_generation_id))
                target_shadow_gid = int(shadow_generation_id)
            else:
                shadow_meta = self.publisher.get_current_meta("shadow")
                target_shadow_gid = shadow_meta.generation_id if shadow_meta is not None else 0

            # 2) 解析/执行比对结论集
            verdict: ComparisonVerdict | None = None
            if comparison_id:
                verdict = self.get_verdict(str(comparison_id))
                if verdict is None:
                    receipt = self._build_blocked_receipt(
                        request_id=request_id,
                        shadow_generation_id=target_shadow_gid,
                        comparison_id=str(comparison_id),
                        config_fp=config_fp,
                        reasons=[
                            GateReason(
                                RC_COMPARISON_NOT_FOUND,
                                f"指定的比对结论集 {comparison_id} 不存在或已被清理",
                            )
                        ],
                    )
                    return self._persist_receipt(receipt)
            elif comparison_report is not None:
                report = (
                    comparison_report
                    if isinstance(comparison_report, ShadowComparisonReport)
                    else report_from_dict(comparison_report)
                )
                verdict = self.record_comparison(report)
                comparison_id = verdict.comparison_id
            elif queries:
                verdict = self.run_comparison(queries, config=cfg, shadow_generation_id=target_shadow_gid or None)
                comparison_id = verdict.comparison_id
            else:
                if target_shadow_gid:
                    verdict = self.latest_valid_verdict_for_shadow(target_shadow_gid)
                    if verdict is not None:
                        comparison_id = verdict.comparison_id

            # 3) 影子版核验
            verification = self.verify_shadow(target_shadow_gid or None, config=cfg)

            # 4) 闸门裁决
            reasons = self._evaluate_gate(verification=verification, verdict=verdict)
            block_reasons = [reason for reason in reasons if reason.level == "block"]

            if block_reasons:
                return self._persist_receipt(
                    self._build_blocked_receipt(
                        request_id=request_id,
                        shadow_generation_id=target_shadow_gid,
                        comparison_id=comparison_id,
                        config_fp=config_fp,
                        reasons=reasons,
                        verification=verification,
                    )
                )

            # 5) 放行：走既有影子转正签发链路（世代号严格单调递增）
            if shadow_meta is None or shadow_meta.role != "shadow":
                # 核验本应拦截；兜底保护
                return self._persist_receipt(
                    self._build_blocked_receipt(
                        request_id=request_id,
                        shadow_generation_id=target_shadow_gid,
                        comparison_id=comparison_id,
                        config_fp=config_fp,
                        reasons=[
                            GateReason(
                                RC_SHADOW_ROLE_INVALID,
                                f"目标世代 {target_shadow_gid} 不是可转正的 shadow 世代",
                            )
                        ],
                        verification=verification,
                    )
                )

            promotion_note = note.strip() or f"promotion request={request_id} operator={operator}"
            new_snapshot = self.publisher.promote_shadow_to_active(
                shadow_generation_id=target_shadow_gid,
                config=cfg,
                note=promotion_note,
            )
            new_generation_id = new_snapshot.meta.generation_id

            # 6) 作废裁定回流兜底校验：签发后的正式世代不得包含任何当前已作废裁定
            revoked_now = set(self._current_revoked_ids())
            leaked = tuple(rid for rid in new_snapshot.meta.ruling_ids if rid in revoked_now)
            if leaked:
                raise RuntimeError(
                    f"REVOKED_RULING_LEAKED_INTO_ACTIVE_GENERATION:{','.join(leaked)}"
                )
            excluded_revoked = tuple(sorted(set(shadow_meta.ruling_ids) & revoked_now))

            # 7) 消费本次结论集，并令绑定旧正式世代的其他有效结论集随即失效
            if verdict is not None:
                self._update_verdict_status(
                    verdict.comparison_id,
                    VERDICT_CONSUMED,
                    RC_PROMOTION_ISSUED,
                    f"结论集 {verdict.comparison_id} 已随转正请求 {request_id} 签发正式世代 {new_generation_id}",
                )
            self.invalidate_verdicts_for_active_change(
                new_generation_id,
                RC_PROMOTION_ISSUED,
                f"影子世代 {target_shadow_gid} 经转正请求 {request_id} 换版为正式世代 {new_generation_id}",
            )

            success_reasons = [
                GateReason(
                    RC_PROMOTION_ISSUED,
                    f"转正放行：影子世代 {target_shadow_gid} 已签发为正式世代 {new_generation_id}；"
                    f"比对结论集 {comparison_id or '（即时比对）'} 无阻断级差异且全部结论有效",
                    level="info",
                    details={
                        "new_generation": new_generation_id,
                        "comparison_id": comparison_id,
                        "excluded_revoked_ruling_ids": list(excluded_revoked),
                    },
                )
            ]
            if excluded_revoked:
                success_reasons.append(
                    GateReason(
                        RC_SHADOW_REVOKED_BOUND,
                        f"转正签发已剔除 {len(excluded_revoked)} 条作废裁定 {list(excluded_revoked)}，"
                        "作废裁定未随影子版回流正式索引",
                        level="info",
                        details={"excluded_revoked_ruling_ids": list(excluded_revoked)},
                    )
                )

            receipt_id = _new_id("PRC")
            now_ts = utc_now_iso()
            snapshot_path = self._receipt_snapshot_path(receipt_id)
            receipt = PromotionReceipt(
                request_id=request_id,
                receipt_id=receipt_id,
                decision=DECISION_APPROVED,
                issuance_status=ISSUANCE_ISSUED,
                shadow_generation_id=target_shadow_gid,
                comparison_id=comparison_id,
                issued_generation=new_generation_id,
                config_fingerprint=config_fp,
                reasons=tuple(success_reasons),
                verification=verification,
                excluded_revoked_ruling_ids=excluded_revoked,
                idempotent_replay=False,
                created_at=now_ts,
                snapshot_path=snapshot_path,
                request_fingerprint=_request_fingerprint(target_shadow_gid, comparison_id, cfg),
            )
            return self._persist_receipt(receipt)

    def _build_blocked_receipt(
        self,
        *,
        request_id: str,
        shadow_generation_id: int,
        comparison_id: str | None,
        config_fp: str,
        reasons: Sequence[GateReason],
        verification: ShadowVerification | None = None,
    ) -> PromotionReceipt:
        receipt_id = _new_id("PRC")
        return PromotionReceipt(
            request_id=request_id,
            receipt_id=receipt_id,
            decision=DECISION_BLOCKED,
            issuance_status=ISSUANCE_REJECTED,
            shadow_generation_id=shadow_generation_id,
            comparison_id=comparison_id,
            issued_generation=None,
            config_fingerprint=config_fp,
            reasons=tuple(reasons),
            verification=verification,
            excluded_revoked_ruling_ids=(),
            idempotent_replay=False,
            created_at=utc_now_iso(),
            snapshot_path=self._receipt_snapshot_path(receipt_id),
        )

    def _receipt_snapshot_path(self, receipt_id: str) -> str | None:
        if self.snapshot_dir is None:
            return None
        return str(self.snapshot_dir / "promotion_receipts" / f"{receipt_id}.json")

    def _persist_receipt(self, receipt: PromotionReceipt) -> PromotionReceipt:
        """原子写回执 JSON 快照并落库；request_id 主键冲突时返回已存在的原回执。"""
        payload = receipt.to_payload()
        if receipt.snapshot_path:
            atomic_write_json(Path(receipt.snapshot_path), payload)
        try:
            with self.gateway.transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO promotion_receipts
                    (request_id, receipt_id, shadow_generation, comparison_id, decision,
                     issuance_status, issued_generation, config_fingerprint, reasons_json,
                     receipt_json, request_fingerprint, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        receipt.request_id,
                        receipt.receipt_id,
                        receipt.shadow_generation_id,
                        receipt.comparison_id,
                        receipt.decision,
                        receipt.issuance_status,
                        receipt.issued_generation,
                        receipt.config_fingerprint,
                        json.dumps([r.to_dict() for r in receipt.reasons], ensure_ascii=False),
                        json.dumps(payload, ensure_ascii=False),
                        receipt.request_fingerprint,
                        receipt.created_at,
                    ),
                )
        except Exception as exc:  # 并发/重试下主键冲突：回读原回执
            if "UNIQUE constraint failed: promotion_receipts.request_id" in str(exc):
                existing = self.get_receipt(receipt.request_id)
                if existing is not None:
                    return PromotionReceipt.from_payload(existing.to_payload(), idempotent_replay=True)
            raise
        return receipt

    def get_receipt(self, request_id: str) -> PromotionReceipt | None:
        row = self.gateway.fetch_one(
            "SELECT * FROM promotion_receipts WHERE request_id = ?",
            (str(request_id),),
        )
        if row is None:
            return None
        payload = json.loads(str(row["receipt_json"]))
        return PromotionReceipt.from_payload(payload, idempotent_replay=False)

    def get_receipt_by_id(self, receipt_id: str) -> PromotionReceipt | None:
        row = self.gateway.fetch_one(
            "SELECT * FROM promotion_receipts WHERE receipt_id = ?",
            (str(receipt_id),),
        )
        if row is None:
            return None
        return PromotionReceipt.from_payload(json.loads(str(row["receipt_json"])))

    def list_receipts(self, limit: int = 50) -> list[PromotionReceipt]:
        rows = self.gateway.fetch_all(
            "SELECT * FROM promotion_receipts ORDER BY created_at DESC, request_id DESC LIMIT ?",
            (max(1, int(limit)),),
        )
        return [PromotionReceipt.from_payload(json.loads(str(row["receipt_json"]))) for row in rows]

    # ------------------------------------------------------------------
    # 正式索引更新时的结论失效与撤单影响面裁定
    # ------------------------------------------------------------------

    def _update_verdict_status(
        self,
        comparison_id: str,
        status: str,
        reason_code: str,
        reason: str,
    ) -> None:
        now_ts = utc_now_iso()
        with self.gateway.transaction() as conn:
            conn.execute(
                """
                UPDATE comparison_verdicts
                SET status = ?, invalidation_reason_code = ?, invalidation_reason = ?,
                    invalidated_at = CASE WHEN ? = 'INVALIDATED' THEN ? ELSE invalidated_at END
                WHERE comparison_id = ?
                """,
                (status, reason_code, reason, status, now_ts, comparison_id),
            )

    def invalidate_verdicts_for_active_change(
        self,
        new_generation_id: int,
        reason_code: str = RC_ACTIVE_REPLACED,
        reason: str | None = None,
        *,
        previous_generation_id: int | None = None,
    ) -> list[str]:
        """正式索引换版：所有仍有效且未绑定新正式世代的结论集整集随即失效。"""
        reason_text = reason or (
            f"正式索引已换版至世代 {new_generation_id}"
            + (f"（原世代 {previous_generation_id}）" if previous_generation_id is not None else "")
            + "，原比对结论绑定的正式世代不再是线上版本"
        )
        rows = self.gateway.fetch_all(
            "SELECT comparison_id FROM comparison_verdicts WHERE status = 'VALID' AND active_generation != ?",
            (int(new_generation_id),),
        )
        ids = [str(row["comparison_id"]) for row in rows]
        now_ts = utc_now_iso()
        with self.gateway.transaction() as conn:
            for comparison_id in ids:
                conn.execute(
                    """
                    UPDATE comparison_verdicts
                    SET status = 'INVALIDATED', invalidation_reason_code = ?,
                        invalidation_reason = ?, invalidated_at = ?
                    WHERE comparison_id = ?
                    """,
                    (reason_code, reason_text, now_ts, comparison_id),
                )
                conn.execute(
                    """
                    UPDATE comparison_conclusions
                    SET status = 'INVALIDATED', validity_reason_code = ?,
                        validity_reason = ?, updated_at = ?
                    WHERE comparison_id = ?
                    """,
                    (reason_code, reason_text, now_ts, comparison_id),
                )
        return ids

    def _dependency_role(
        self,
        conclusion: ConclusionRecord,
        revoked_set: set[str],
    ) -> tuple[str, tuple[str, ...]]:
        top_matches: list[str] = []
        if conclusion.active_top_ruling_id and conclusion.active_top_ruling_id in revoked_set:
            top_matches.append(conclusion.active_top_ruling_id)
        if conclusion.shadow_top_ruling_id and conclusion.shadow_top_ruling_id in revoked_set:
            top_matches.append(conclusion.shadow_top_ruling_id)
        if top_matches:
            return "top_basis", tuple(sorted(set(top_matches)))
        candidate_matches = [
            rid
            for rid in (*conclusion.active_candidate_ids, *conclusion.shadow_candidate_ids)
            if rid in revoked_set
        ]
        if candidate_matches:
            return "non_top_candidate", tuple(sorted(set(candidate_matches)))
        return "none", ()

    def _live_recheck_conclusion(
        self,
        conclusion: ConclusionRecord,
        config: dict[str, Any],
        active_generation_id: int | None,
    ) -> tuple[bool, str]:
        """对单条涉及非首位作废裁定的结论做定向复验（只重跑该查询，不做全量重验）。

        比较当前正式世代与该结论绑定的影子世代上的首选 HS/税率是否漂移。
        返回 (是否仍可作放行依据, 说明)。
        """
        try:
            if active_generation_id is not None:
                active_snap = self.publisher.load_snapshot(config=config, generation_id=int(active_generation_id))
            else:
                active_snap = self.publisher.load_snapshot(config=config, role="active")
            shadow_snap = self.publisher.load_snapshot(
                config=config, generation_id=conclusion.shadow_generation
            )
            active_resp = self.engine.search_snapshot(
                active_snap, conclusion.query_text, config=config, top_k=3
            )
            shadow_resp = self.engine.search_snapshot(
                shadow_snap, conclusion.query_text, config=config, top_k=3
            )
            active_top = active_resp.candidates[0] if active_resp.candidates else None
            shadow_top = shadow_resp.candidates[0] if shadow_resp.candidates else None

            def _basis(top: Any) -> tuple[str | None, float | None]:
                return (top.hs_code if top is not None else None, round(top.mfn_rate, 4) if top is not None else None)

            old_active = (conclusion.active_hs_code, round(conclusion.active_mfn_rate, 4) if conclusion.active_mfn_rate is not None else None)
            old_shadow = (conclusion.shadow_hs_code, round(conclusion.shadow_mfn_rate, 4) if conclusion.shadow_mfn_rate is not None else None)
            new_active = _basis(active_top)
            new_shadow = _basis(shadow_top)
            stable = new_active == old_active and new_shadow == old_shadow
            if stable:
                return True, (
                    "定向复验该查询：撤掉未排首位裁定后双版本首选 HS 编码与税率均未漂移，"
                    "原结论仍可作放行依据"
                )
            return False, (
                f"定向复验发现排序/归类漂移：正式侧 {old_active}->{new_active}，"
                f"影子侧 {old_shadow}->{new_shadow}，原结论不得继续作放行依据"
            )
        except Exception as exc:
            return False, f"定向复验执行失败，按保守原则裁定失效：{exc}"

    def adjudicate_after_revocation(
        self,
        revoked_ruling_ids: Sequence[str],
        *,
        ticket_id: str | None = None,
        from_generation: int | None = None,
        new_generation: int | None = None,
        comparison_id: str | None = None,
        config: dict[str, Any] | None = None,
        live_recheck: bool = True,
    ) -> RevocationAdjudicationOutcome:
        """撤单更新后逐条裁定既有结论哪些还能作放行依据，并立即落库。"""
        revoked_set = {str(rid).strip() for rid in revoked_ruling_ids if str(rid).strip()}
        cfg = dict(config or DEFAULT_RECHECK_CONFIG)
        now_ts = utc_now_iso()

        if comparison_id:
            verdict = self.get_verdict(str(comparison_id))
            verdicts = [verdict] if verdict is not None else []
        else:
            sql = "SELECT comparison_id FROM comparison_verdicts WHERE status = 'VALID'"
            params: tuple[Any, ...] = ()
            if from_generation is not None:
                sql += " AND active_generation = ?"
                params = (int(from_generation),)
            sql += " ORDER BY created_at ASC"
            rows = self.gateway.fetch_all(sql, params)
            verdicts = [v for row in rows if (v := self.get_verdict(str(row["comparison_id"]))) is not None]

        adjudications: list[ConclusionAdjudication] = []
        comparison_ids: list[str] = []
        valid_count = invalidated_count = recheck_count = rechecked_count = 0

        with self.gateway.transaction() as conn:
            for verdict in verdicts:
                comparison_ids.append(verdict.comparison_id)
                for conclusion in verdict.conclusions:
                    role, matched = self._dependency_role(conclusion, revoked_set)
                    if role == "none":
                        status = CONCLUSION_VALID
                        code = RC_NO_DEPENDENCY
                        reason = (
                            f"作废裁定 {sorted(revoked_set)} 未出现在该结论双版本前 3 候选证据中，"
                            "结论与本次撤单无依赖，继续作为放行依据"
                        )
                    elif role == "top_basis":
                        status = CONCLUSION_INVALIDATED
                        code = RC_TOP_BASIS_VOID
                        reason = (
                            f"作废裁定 {list(matched)} 是该查询正式/影子侧首选依据，"
                            "原比对结论随裁定作废，禁止作为放行依据，需重新比对"
                        )
                    else:  # non_top_candidate：撤掉的是未排首位裁定
                        if live_recheck:
                            rechecked_count += 1
                            still_valid, detail = self._live_recheck_conclusion(
                                conclusion, cfg, new_generation
                            )
                            if still_valid:
                                status = CONCLUSION_VALID
                                code = RC_NON_TOP_RECHECK_CONFIRMED
                                reason = (
                                    f"作废裁定 {list(matched)} 仅处于非首位候选位置；{detail}"
                                )
                            else:
                                status = CONCLUSION_INVALIDATED
                                code = RC_RANKING_DRIFT
                                reason = f"作废裁定 {list(matched)} 移出候选后，{detail}"
                        else:
                            status = CONCLUSION_RECHECK_REQUIRED
                            code = RC_NON_TOP_EVIDENCE
                            reason = (
                                f"作废裁定 {list(matched)} 在该结论中仅为未排首位候选，"
                                "因语料统计变化可能引起排序漂移，需定向复验后才能作放行依据"
                            )
                            recheck_count += 1

                    if status == CONCLUSION_VALID:
                        valid_count += 1
                    elif status == CONCLUSION_INVALIDATED:
                        invalidated_count += 1

                    adjudications.append(
                        ConclusionAdjudication(
                            conclusion_id=conclusion.conclusion_id,
                            comparison_id=verdict.comparison_id,
                            query_text=conclusion.query_text,
                            status=status,
                            reason_code=code,
                            reason=reason,
                            dependency_role=role,
                            matched_revoked_ruling_ids=matched,
                        )
                    )
                    conn.execute(
                        """
                        UPDATE comparison_conclusions
                        SET status = ?, validity_reason_code = ?, validity_reason = ?, updated_at = ?
                        WHERE conclusion_id = ?
                        """,
                        (status, code, reason, now_ts, conclusion.conclusion_id),
                    )

        return RevocationAdjudicationOutcome(
            event=RC_REVOCATION_ROLLBACK,
            ticket_id=ticket_id,
            from_generation=from_generation,
            new_generation=new_generation,
            revoked_ruling_ids=tuple(sorted(revoked_set)),
            comparison_ids=tuple(comparison_ids),
            adjudications=tuple(adjudications),
            valid_count=valid_count,
            invalidated_count=invalidated_count,
            recheck_required_count=recheck_count,
            targeted_rechecked_count=rechecked_count,
        )

    # 语义别名：便于上层以“裁定哪些结论仍可放行”的领域命名调用
    adjudicate_conclusions = adjudicate_after_revocation


def _request_fingerprint(
    shadow_generation_id: int,
    comparison_id: str | None,
    config: dict[str, Any],
) -> str:
    canonical = json.dumps(
        {
            "shadow_generation_id": shadow_generation_id,
            "comparison_id": comparison_id,
            "config_fp": compute_config_fingerprint(config),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


# 领域化类名别名，兼容不同调用方的命名习惯
PromotionGateService = ShadowPromotionService
PromotionService = ShadowPromotionService
PromotionGate = ShadowPromotionService
ShadowPromotionGate = ShadowPromotionService
ShadowPromotionManager = ShadowPromotionService
PromotionManager = ShadowPromotionService
