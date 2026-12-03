"""跨境税则商品归类索引编排门面：串联解析、修订库、影子发布、撤单回滚、检索比对与审计。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Sequence

from customs_hs_bulletin.chapter_bm25_engine.service import ChapterBm25Engine
from customs_hs_bulletin.customs_replay_audit.service import CustomsReplayAuditService
from customs_hs_bulletin.duty_conflict_check.service import DutyConflictChecker
from customs_hs_bulletin.hs_revision_vault.service import HsRevisionVaultService
from customs_hs_bulletin.ruling_revoke_mgr.contracts import RevocationRequest
from customs_hs_bulletin.ruling_revoke_mgr.service import RulingRevocationManager
from customs_hs_bulletin.shadow_index_pub.service import (
    ShadowIndexPublisher,
    compute_config_fingerprint,
)
from customs_hs_bulletin.shadow_promotion.service import ShadowPromotionService
from customs_hs_bulletin.tariff_db import TariffSqliteGateway
from customs_hs_bulletin.tariff_entry_ingest.service import TariffEntryIngestService


def _load_json_file(path: str | Path, fallback: dict[str, Any]) -> dict[str, Any]:
    file_path = Path(path)
    if file_path.is_file():
        return json.loads(file_path.read_text(encoding="utf-8"))
    return dict(fallback)


class CustomsBulletinPipeline:
    """统一管理税则增量接入、双版本影子比对、撤单回滚、检索与审计落盘。"""

    def __init__(
        self,
        db_path: str | Path | None = None,
        snapshot_dir: str | Path | None = None,
        policy_path: str | Path | None = None,
        weights_path: str | Path | None = None,
    ) -> None:
        base = Path.cwd()
        self.db_path = Path(db_path or os.environ.get("CUSTOMS_DB_PATH") or (base / "runtime" / "tariff_bulletin.sqlite3"))
        self.snapshot_dir = Path(snapshot_dir or os.environ.get("CUSTOMS_SNAPSHOT_DIR") or (base / "runtime" / "snapshots"))
        resolved_policy = policy_path or os.environ.get("CUSTOMS_POLICY_PATH") or (base / "configs" / "tariff_policy.json")
        resolved_weights = weights_path or os.environ.get("CUSTOMS_WEIGHTS_PATH") or (base / "configs" / "bm25_weights.json")

        self.policy_config = _load_json_file(
            resolved_policy,
            {
                "policy_version": "2026.06",
                "default_as_of_date": "2026-06-30",
                "hs_code_lengths": [6, 8, 10],
                "max_duty_jump_pct": 5.0,
            },
        )
        self.weights_config = _load_json_file(
            resolved_weights,
            {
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
            },
        )

        self.gateway = TariffSqliteGateway(self.db_path)
        allowed_lengths = tuple(int(v) for v in self.policy_config.get("hs_code_lengths", [6, 8, 10]))
        self.ingest_service = TariffEntryIngestService(allowed_hs_lengths=allowed_lengths)
        self.vault_service = HsRevisionVaultService(self.gateway)
        self.publisher = ShadowIndexPublisher(self.gateway, self.vault_service)
        self.revoke_mgr = RulingRevocationManager(self.gateway, self.vault_service, self.publisher)
        self.search_engine = ChapterBm25Engine(self.publisher)
        self.conflict_checker = DutyConflictChecker(
            self.search_engine,
            max_duty_jump_pct=float(self.policy_config.get("max_duty_jump_pct", 5.0)),
        )
        self.audit_service = CustomsReplayAuditService(self.gateway, self.snapshot_dir)
        self.promotion_service = ShadowPromotionService(
            gateway=self.gateway,
            publisher=self.publisher,
            conflict_checker=self.conflict_checker,
            vault=self.vault_service,
            snapshot_dir=self.snapshot_dir,
            max_duty_jump_pct=float(self.policy_config.get("max_duty_jump_pct", 5.0)),
        )

    def ingest_rows(
        self,
        batch_id: str,
        source_label: str,
        raw_rows: Sequence[dict[str, Any]],
        supersede_previous: bool = False,
    ) -> dict[str, Any]:
        """执行税则解析、冲突归因与修订库持久化。"""
        report = self.ingest_service.ingest_rows(raw_rows)
        commit_res = self.vault_service.commit_revision_batch(
            batch_id=batch_id,
            source_label=source_label,
            entries=report.accepted,
            conflict_count=len(report.conflicts),
            rejected_count=len(report.rejected),
            supersede_previous=supersede_previous,
        )
        return {
            "ingest": report.to_dict(),
            "vault_commit": commit_res.to_dict(),
        }

    def ingest_jsonl_file(
        self,
        batch_id: str,
        jsonl_path: str | Path,
        supersede_previous: bool = False,
    ) -> dict[str, Any]:
        """从 JSONL 文件批量导入税则子目修订包。"""
        rows = self.ingest_service.load_jsonl(jsonl_path)
        return self.ingest_rows(
            batch_id=batch_id,
            source_label=Path(jsonl_path).name,
            raw_rows=rows,
            supersede_previous=supersede_previous,
        )

    def publish_index(
        self,
        as_of_date: str | None = None,
        role: str = "active",
        note: str = "",
        weights_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """基于指定生效日期发布正式版或影子版税则索引世代。

        正式索引因换版（role=active 新世代）更新时，绑定旧正式世代的比对结论集
        随即失效，防止陈旧结论继续充当转正放行依据。
        """
        effective_date = as_of_date or str(self.policy_config.get("default_as_of_date", "2026-06-30"))
        merged_weights = dict(self.weights_config)
        if weights_override:
            merged_weights.update(weights_override)
        previous_active = self.publisher.get_current_meta("active") if role == "active" else None
        snapshot = self.publisher.publish_generation(
            as_of_date=effective_date,
            config=merged_weights,
            role=role,
            note=note,
        )
        summary = snapshot.to_summary()
        if role == "active":
            invalidated = self.promotion_service.invalidate_verdicts_for_active_change(
                new_generation_id=snapshot.meta.generation_id,
                reason_code="ACTIVE_INDEX_VERSION_REPLACED",
                previous_generation_id=previous_active.generation_id if previous_active else None,
            )
            summary["invalidated_comparison_ids"] = invalidated
        return summary

    def compare_active_and_shadow(
        self,
        queries: Sequence[str],
        weights_override: dict[str, Any] | None = None,
        persist: bool = True,
    ) -> dict[str, Any]:
        """对当前正式世代与影子世代做归类差异校验，并登记为可裁定的比对结论集。

        返回 M6 比对报告字典，并额外携带 ``comparison_id`` 与逐条结论记录，
        供转正闸门引用与撤单后的影响面裁定。
        """
        merged_weights = dict(self.weights_config)
        if weights_override:
            merged_weights.update(weights_override)
        verdict = self.promotion_service.run_comparison(
            queries=queries,
            config=merged_weights,
            persist=persist,
        )
        payload = verdict.report.to_dict()
        if persist:
            payload["comparison_id"] = verdict.comparison_id
            payload["verdict_status"] = verdict.status
            payload["config_fingerprint"] = verdict.config_fingerprint
            payload["conclusion_records"] = [item.to_dict() for item in verdict.conclusions]
        return payload

    def record_shadow_comparison(
        self,
        queries: Sequence[str],
        weights_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """显式执行并持久化双版本比对结论集（``compare_active_and_shadow`` 的领域别名）。"""
        return self.compare_active_and_shadow(queries=queries, weights_override=weights_override)

    def submit_promotion(
        self,
        request_id: str | None = None,
        shadow_generation_id: int | None = None,
        comparison_id: str | None = None,
        queries: Sequence[str] | None = None,
        operator: str = "api_reviewer",
        note: str = "",
        weights_override: dict[str, Any] | None = None,
        comparison_report: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """提交带幂等回执的影子转正请求：核验 + 阻断税率跳变闸门，放行或拦停并给出理由。

        同一 ``request_id`` 重试始终返回首次回执（``idempotent_replay=True``），
        不会重复签发正式世代。
        """
        merged_weights = dict(self.weights_config)
        if weights_override:
            merged_weights.update(weights_override)
        receipt = self.promotion_service.submit_promotion(
            request_id=request_id,
            shadow_generation_id=shadow_generation_id,
            comparison_id=comparison_id,
            queries=list(queries) if queries is not None else None,
            config=merged_weights,
            operator=operator,
            note=note,
            comparison_report=comparison_report,
        )
        return receipt.to_dict()

    # 领域化别名，便于调用方按“转正请求/带比对转正”语义调用
    promote_shadow_request = submit_promotion
    submit_shadow_promotion = submit_promotion
    promote_shadow_with_receipt = submit_promotion
    promote_shadow_with_gate = submit_promotion
    create_promotion_request = submit_promotion

    def request_shadow_promotion(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self.submit_promotion(*args, **kwargs)

    def promote_with_comparison(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self.submit_promotion(*args, **kwargs)

    def get_promotion_receipt(self, request_id: str) -> dict[str, Any] | None:
        receipt = self.promotion_service.get_receipt(request_id)
        return receipt.to_dict() if receipt is not None else None

    def list_promotion_receipts(self, limit: int = 50) -> list[dict[str, Any]]:
        return [receipt.to_dict() for receipt in self.promotion_service.list_receipts(limit=limit)]

    def get_comparison_verdict(self, comparison_id: str) -> dict[str, Any] | None:
        verdict = self.promotion_service.get_verdict(comparison_id)
        return verdict.to_dict() if verdict is not None else None

    def list_comparison_verdicts(self, limit: int = 50) -> list[dict[str, Any]]:
        return [verdict.to_dict() for verdict in self.promotion_service.list_verdicts(limit=limit)]

    def adjudicate_conclusions_after_revocation(
        self,
        revoked_ruling_ids: Sequence[str],
        *,
        ticket_id: str | None = None,
        from_generation: int | None = None,
        new_generation: int | None = None,
        comparison_id: str | None = None,
        live_recheck: bool = True,
        weights_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """撤单更新后逐条裁定既有比对结论哪些还能作放行依据（近切换窗口的定向裁定）。"""
        merged_weights = dict(self.weights_config)
        if weights_override:
            merged_weights.update(weights_override)
        outcome = self.promotion_service.adjudicate_after_revocation(
            revoked_ruling_ids=revoked_ruling_ids,
            ticket_id=ticket_id,
            from_generation=from_generation,
            new_generation=new_generation,
            comparison_id=comparison_id,
            config=merged_weights,
            live_recheck=live_recheck,
        )
        return outcome.to_dict()

    def promote_shadow(
        self,
        shadow_generation_id: int,
        note: str = "promote verified shadow",
        request_id: str | None = None,
        comparison_id: str | None = None,
        queries: Sequence[str] | None = None,
        enforce_gate: bool = False,
        operator: str = "system",
    ) -> dict[str, Any]:
        """将影子世代提升为正式生效世代。

        保持既有低层转正行为不变（无 ``request_id``/``enforce_gate`` 时直接签发，
        供既有编排与端到端流程使用）；传入 ``request_id`` 或 ``enforce_gate=True``
        时改走带比对核验、放行/拦停理由与幂等回执的转正闸门。
        """
        if request_id is not None or enforce_gate:
            return self.submit_promotion(
                request_id=request_id,
                shadow_generation_id=shadow_generation_id,
                comparison_id=comparison_id,
                queries=queries,
                operator=operator,
                note=note,
            )
        previous_active = self.publisher.get_current_meta("active")
        snap = self.publisher.promote_shadow_to_active(
            shadow_generation_id=shadow_generation_id,
            config=self.weights_config,
            note=note,
        )
        summary = snap.to_summary()
        # 既有转正路径同样属于“正式索引换版”：绑定旧正式世代的比对结论随即失效
        invalidated = self.promotion_service.invalidate_verdicts_for_active_change(
            new_generation_id=snap.meta.generation_id,
            reason_code="SHADOW_PROMOTED_AS_ACTIVE",
            previous_generation_id=previous_active.generation_id if previous_active else None,
        )
        summary["invalidated_comparison_ids"] = invalidated
        return summary

    def revoke_rulings(
        self,
        ticket_id: str,
        operator: str,
        reason: str,
        revoked_ruling_ids: Sequence[str],
        rollback_to_generation: int,
        adjudicate_conclusions: bool = True,
    ) -> dict[str, Any]:
        """执行作废裁定撤单并回滚至指定安全世代（新世代号严格递增）。

        撤单使正式索引更新为新世代；随后立即对既有比对结论做影响面裁定：
        绑定回滚前正式世代的结论按证据链逐条判定是否仍可作放行依据，
        避免全量重验错过切换窗口，并防止作废裁定随影子版回流。
        """
        req = RevocationRequest(
            ticket_id=ticket_id,
            operator=operator,
            reason=reason,
            revoked_ruling_ids=tuple(revoked_ruling_ids),
            rollback_to_generation=int(rollback_to_generation),
        )
        outcome = self.revoke_mgr.revoke_and_rollback(req, config=self.weights_config)
        result = outcome.to_dict()
        if adjudicate_conclusions:
            adjudication = self.promotion_service.adjudicate_after_revocation(
                revoked_ruling_ids=req.revoked_ruling_ids,
                ticket_id=req.ticket_id,
                from_generation=outcome.record.from_generation,
                new_generation=outcome.record.new_generation,
                config=self.weights_config,
                live_recheck=True,
            )
            result["conclusion_adjudication"] = adjudication.to_dict()
        return result

    def classify_and_audit(
        self,
        query_text: str,
        role: str = "active",
        chapter_hint: str | None = None,
        top_k: int | None = None,
        weights_override: dict[str, Any] | None = None,
        exposure_positions: dict[str, int] | None = None,
        record_audit: bool = True,
    ) -> dict[str, Any]:
        """执行税则归类检索，可选持久化绑定世代与撤单版本的审计回执。"""
        merged_weights = dict(self.weights_config)
        if weights_override:
            merged_weights.update(weights_override)
        response = self.search_engine.classify(
            query_text=query_text,
            config=merged_weights,
            role=role,
            chapter_hint=chapter_hint,
            top_k=top_k,
            exposure_positions=exposure_positions,
        )
        result: dict[str, Any] = {"classification": response.to_dict()}
        if record_audit:
            rev_ver = self.revoke_mgr.latest_revocation_version()
            receipt = self.audit_service.record_classification_receipt(
                response=response,
                revocation_version=rev_ver,
            )
            result["audit_receipt"] = {
                "receipt_id": receipt.receipt_id,
                "active_generation": receipt.active_generation,
                "revocation_version": receipt.revocation_version,
                "config_fingerprint": receipt.config_fingerprint,
                "snapshot_path": receipt.snapshot_path,
            }
        return result

    def system_status(self) -> dict[str, Any]:
        """回读当前持久化状态：WAL 模式、世代历史、撤单记录、审计回执数。"""
        active_meta = self.publisher.get_current_meta("active")
        shadow_meta = self.publisher.get_current_meta("shadow")
        return {
            "db_path": str(self.db_path),
            "journal_mode": self.gateway.journal_mode(),
            "config_fingerprint": compute_config_fingerprint(self.weights_config),
            "active_generation": active_meta.to_dict() if active_meta else None,
            "shadow_generation": shadow_meta.to_dict() if shadow_meta else None,
            "total_generations": len(self.publisher.list_generations()),
            "revocation_count": len(self.revoke_mgr.list_revocations()),
            "latest_revocation_version": self.revoke_mgr.latest_revocation_version(),
            "monotonic_generations_ok": self.revoke_mgr.verify_monotonic_generations(),
            "revision_batches": self.vault_service.list_batches(),
            "recent_receipts": [r.receipt_id for r in self.audit_service.list_receipts(limit=10)],
            "promotion_receipt_count": len(self.promotion_service.list_receipts(limit=500)),
            "comparison_verdict_count": len(self.promotion_service.list_verdicts(limit=500)),
            "latest_promotion_receipts": [
                {
                    "request_id": receipt.request_id,
                    "receipt_id": receipt.receipt_id,
                    "decision": receipt.decision,
                    "issued_generation": receipt.issued_generation,
                    "idempotent_replay": receipt.idempotent_replay,
                    "created_at": receipt.created_at,
                }
                for receipt in self.promotion_service.list_receipts(limit=10)
            ],
        }
