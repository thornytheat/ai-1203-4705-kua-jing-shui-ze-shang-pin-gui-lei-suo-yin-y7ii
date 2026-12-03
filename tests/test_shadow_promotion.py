"""M8 影子转正闸门测试：双版本比对接入转正流程、放行/拦停理由、幂等回执、
换版/撤单结论失效与临近切换的影响面逐条裁定。"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from customs_hs_bulletin.bulletin_pipeline import CustomsBulletinPipeline
from customs_hs_bulletin.cli_runner import main as cli_main
from customs_hs_bulletin.http_gateway import build_http_server
from customs_hs_bulletin.promotion_gate import PromotionGate as RootPromotionGate
from customs_hs_bulletin.shadow_promotion import PromotionGate as PackagePromotionGate
from customs_hs_bulletin.shadow_promotion import ShadowPromotionService


PROJECT_ROOT = Path(__file__).resolve().parent.parent
POLICY_PATH = PROJECT_ROOT / "configs" / "tariff_policy.json"
WEIGHTS_PATH = PROJECT_ROOT / "configs" / "bm25_weights.json"
SAMPLE_DIR = PROJECT_ROOT / "sample_data"


def craft_rows() -> list[dict]:
    """构造“未排首位裁定”场景：R-NONTOP 对蓄电池查询位列第 2，且与茶/马查询无关。"""
    return [
        {
            "ruling_id": "R-TOP",
            "hs_code": "85076000",
            "chapter": "85",
            "goods_name": "磷酸铁锂锂离子蓄电池组",
            "spec_notes": "储能模组 动力电芯 磷酸铁锂",
            "mfn_rate": 10.0,
            "effective_from": "2026-01-01",
            "effective_to": "2026-12-31",
            "priority": 10,
        },
        {
            "ruling_id": "R-NONTOP",
            "hs_code": "85078000",
            "chapter": "85",
            "goods_name": "磷酸铁锂储能蓄电池模组",
            "spec_notes": "储能电站 磷酸铁锂电芯 模组",
            "mfn_rate": 12.0,
            "effective_from": "2026-01-01",
            "effective_to": "2026-12-31",
            "priority": 10,
        },
        {
            "ruling_id": "R-TEA",
            "hs_code": "09023090",
            "chapter": "09",
            "goods_name": "小包装红茶茶包",
            "spec_notes": "红碎茶 内包装",
            "mfn_rate": 15.0,
            "effective_from": "2026-01-01",
            "effective_to": "2026-12-31",
            "priority": 10,
        },
        {
            "ruling_id": "R-HORSE",
            "hs_code": "01012100",
            "chapter": "01",
            "goods_name": "改良种用纯种马",
            "spec_notes": "活马 纯种繁育",
            "mfn_rate": 0.0,
            "effective_from": "2026-01-01",
            "effective_to": "2026-12-31",
            "priority": 10,
        },
    ]


CRAFT_QUERIES = ["磷酸铁锂蓄电池组", "小包装红茶茶包", "改良种用纯种马"]


class ShadowPromotionTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "promotion.sqlite3"
        self.snap_dir = self.tmp_dir / "snapshots"
        self.pipe = CustomsBulletinPipeline(
            db_path=self.db_path,
            snapshot_dir=self.snap_dir,
            policy_path=POLICY_PATH,
            weights_path=WEIGHTS_PATH,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def restart_pipeline(self) -> CustomsBulletinPipeline:
        return CustomsBulletinPipeline(
            db_path=self.db_path,
            snapshot_dir=self.snap_dir,
            policy_path=POLICY_PATH,
            weights_path=WEIGHTS_PATH,
        )

    def build_clean_pair(self) -> tuple[dict, dict]:
        self.pipe.ingest_rows("B-CRAFT", "craft", craft_rows())
        active = self.pipe.publish_index(as_of_date="2026-06-30", role="active", note="craft active")
        shadow = self.pipe.publish_index(as_of_date="2026-06-30", role="shadow", note="craft shadow")
        return active, shadow

    def generation_ids(self, pipe: CustomsBulletinPipeline | None = None) -> list[int]:
        target = pipe or self.pipe
        return [meta.generation_id for meta in target.publisher.list_generations()]

    @staticmethod
    def reason_codes(receipt: dict) -> set[str]:
        return {reason["code"] for reason in receipt["reasons"]}


class TestShadowPromotionGate(ShadowPromotionTestBase):
    def test_alias_classes_point_to_same_service(self) -> None:
        self.assertIs(PackagePromotionGate, ShadowPromotionService)
        self.assertIs(RootPromotionGate, ShadowPromotionService)

    def test_approved_promotion_returns_receipt_and_retry_is_idempotent(self) -> None:
        active, shadow = self.build_clean_pair()
        comparison = self.pipe.compare_active_and_shadow(CRAFT_QUERIES)
        comparison_id = comparison["comparison_id"]
        self.assertTrue(comparison["promotion_recommended"])

        receipt = self.pipe.submit_promotion(
            request_id="REQ-OK-1",
            comparison_id=comparison_id,
            operator="switch_ops",
            note="切换窗口放行",
        )
        self.assertEqual(receipt["decision"], "APPROVED")
        self.assertTrue(receipt["approved"])
        self.assertEqual(receipt["issuance_status"], "ISSUED")
        self.assertEqual(receipt["shadow_generation_id"], shadow["generation_id"])
        self.assertEqual(receipt["comparison_id"], comparison_id)
        self.assertGreater(receipt["issued_generation"], shadow["generation_id"])
        self.assertFalse(receipt["idempotent_replay"])
        self.assertIn("SHADOW_PROMOTION_ISSUED", self.reason_codes(receipt))
        self.assertTrue(any(r["level"] == "info" for r in receipt["reasons"]))

        # 回执可按 request_id 回读，且原子快照文件已落盘
        stored = self.pipe.get_promotion_receipt("REQ-OK-1")
        self.assertIsNotNone(stored)
        self.assertEqual(stored["receipt_id"], receipt["receipt_id"])  # type: ignore[index]
        self.assertTrue(Path(receipt["snapshot_path"]).is_file())

        before_retry = self.generation_ids()
        retry = self.pipe.submit_promotion(request_id="REQ-OK-1")
        after_retry = self.generation_ids()
        self.assertTrue(retry["idempotent_replay"])
        self.assertEqual(retry["receipt_id"], receipt["receipt_id"])
        self.assertEqual(retry["issued_generation"], receipt["issued_generation"])
        self.assertEqual(before_retry, after_retry)
        self.assertEqual(len(self.pipe.list_promotion_receipts()), 1)

        # 模拟重启回读 SQLite：同一请求重试仍返回原回执，不重复签发
        restarted = self.restart_pipeline()
        restart_retry = restarted.submit_promotion(request_id="REQ-OK-1")
        self.assertTrue(restart_retry["idempotent_replay"])
        self.assertEqual(restart_retry["receipt_id"], receipt["receipt_id"])
        self.assertEqual(restart_retry["issued_generation"], receipt["issued_generation"])
        self.assertEqual(self.generation_ids(restarted), before_retry)
        status = restarted.system_status()
        self.assertEqual(status["promotion_receipt_count"], 1)
        self.assertGreaterEqual(status["comparison_verdict_count"], 1)

    def test_blocker_tax_jump_blocks_promotion_with_reasons(self) -> None:
        self.pipe.ingest_jsonl_file("B-Q1", SAMPLE_DIR / "hs_bulletin_2026q1.jsonl")
        self.pipe.publish_index(as_of_date="2026-03-31", role="active")
        self.pipe.ingest_jsonl_file(
            "B-Q2", SAMPLE_DIR / "hs_revision_delta_2026q2.jsonl", supersede_previous=True
        )
        self.pipe.publish_index(as_of_date="2026-06-30", role="shadow")

        # 茶包查询在正式侧命中咖啡税号、影子侧切换到红茶税号且税率 +7%（阻断级跳变）
        receipt = self.pipe.submit_promotion(
            request_id="REQ-BLOCK-TAX-1",
            queries=["小包装红茶茶包"],
            operator="compliance",
        )
        self.assertEqual(receipt["decision"], "BLOCKED")
        self.assertFalse(receipt["approved"])
        self.assertEqual(receipt["issuance_status"], "REJECTED")
        self.assertIsNone(receipt["issued_generation"])
        codes = self.reason_codes(receipt)
        self.assertIn("BLOCKER_COMPARISON_FINDING", codes)
        self.assertIn("BLOCKING_DUTY_JUMP", codes)
        jump_reason = next(r for r in receipt["reasons"] if r["code"] == "BLOCKING_DUTY_JUMP")
        self.assertIn("09012100", jump_reason["message"])
        self.assertIn("09023090", jump_reason["message"])

        # 拦停回执同样持久化；重试返回原拦停回执且不签发新世代
        self.assertEqual(self.generation_ids(), [1, 2])
        retry = self.pipe.submit_promotion(request_id="REQ-BLOCK-TAX-1", queries=["小包装红茶茶包"])
        self.assertTrue(retry["idempotent_replay"])
        self.assertEqual(retry["receipt_id"], receipt["receipt_id"])
        self.assertEqual(retry["decision"], "BLOCKED")
        self.assertEqual(self.generation_ids(), [1, 2])
        self.assertEqual(len(self.pipe.list_promotion_receipts()), 1)

    def test_shadow_verification_failure_blocks_unknown_generation(self) -> None:
        receipt = self.pipe.submit_promotion(
            request_id="REQ-VERIFY-FAIL-1",
            shadow_generation_id=999999,
        )
        self.assertEqual(receipt["decision"], "BLOCKED")
        codes = self.reason_codes(receipt)
        self.assertIn("SHADOW_GENERATION_NOT_FOUND", codes)
        self.assertIn("COMPARISON_REQUIRED_BEFORE_PROMOTE", codes)
        self.assertIsNone(receipt["issued_generation"])

    def test_verdict_invalidated_immediately_on_active_version_replace(self) -> None:
        active, shadow = self.build_clean_pair()
        comparison = self.pipe.compare_active_and_shadow(CRAFT_QUERIES)
        comparison_id = comparison["comparison_id"]

        # 正式索引换版发布新 active 世代：受影响结论集随即失效
        republish = self.pipe.publish_index(as_of_date="2026-06-30", role="active", note="换版修订")
        new_active_id = republish["generation_id"]
        self.assertGreater(new_active_id, active["generation_id"])
        self.assertIn(comparison_id, republish["invalidated_comparison_ids"])

        verdict = self.pipe.get_comparison_verdict(comparison_id)
        self.assertEqual(verdict["status"], "INVALIDATED")
        self.assertEqual(verdict["invalidation_reason_code"], "ACTIVE_INDEX_VERSION_REPLACED")
        self.assertTrue(all(c["status"] == "INVALIDATED" for c in verdict["conclusions"]))

        receipt = self.pipe.submit_promotion(
            request_id="REQ-STALE-1",
            shadow_generation_id=shadow["generation_id"],
            comparison_id=comparison_id,
        )
        self.assertEqual(receipt["decision"], "BLOCKED")
        self.assertIn("COMPARISON_VERDICT_INVALIDATED", self.reason_codes(receipt))
        self.assertIsNone(receipt["issued_generation"])

    def test_near_switch_revocation_of_non_top_ruling_adjudicates_and_keeps_release_basis(self) -> None:
        active, shadow = self.build_clean_pair()
        comparison = self.pipe.compare_active_and_shadow(CRAFT_QUERIES)
        comparison_id = comparison["comparison_id"]

        battery_item = next(i for i in comparison["items"] if i["query_text"] == "磷酸铁锂蓄电池组")
        self.assertEqual(battery_item["active_top_ruling_id"], "R-TOP")
        self.assertEqual(battery_item["shadow_top_ruling_id"], "R-TOP")
        self.assertEqual(battery_item["active_candidate_ids"], ["R-TOP", "R-NONTOP"])
        self.assertEqual(battery_item["shadow_candidate_ids"], ["R-TOP", "R-NONTOP"])

        # 临近切换才撤掉未排首位的 R-NONTOP；回滚目标就是当前正式世代（仅剔除该裁定）
        revoke_result = self.pipe.revoke_rulings(
            ticket_id="REV-NEAR-SWITCH",
            operator="reviewer_z",
            reason="临近切换撤回一条未排首位的裁定",
            revoked_ruling_ids=["R-NONTOP"],
            rollback_to_generation=active["generation_id"],
        )
        self.assertGreater(
            revoke_result["record"]["new_generation"], revoke_result["record"]["from_generation"]
        )
        adjudication = revoke_result["conclusion_adjudication"]
        self.assertEqual(adjudication["revoked_ruling_ids"], ["R-NONTOP"])
        self.assertEqual(adjudication["valid_count"], 3)
        self.assertEqual(adjudication["invalidated_count"], 0)
        self.assertEqual(adjudication["targeted_rechecked_count"], 1)

        by_query = {item["query_text"]: item for item in adjudication["adjudications"]}
        battery = by_query["磷酸铁锂蓄电池组"]
        self.assertEqual(battery["status"], "VALID")
        self.assertEqual(battery["dependency_role"], "non_top_candidate")
        self.assertEqual(battery["reason_code"], "NON_TOP_REVOKED_TARGETED_RECHECK_CONFIRMED")
        self.assertEqual(battery["matched_revoked_ruling_ids"], ["R-NONTOP"])
        for query in ("小包装红茶茶包", "改良种用纯种马"):
            self.assertEqual(by_query[query]["status"], "VALID")
            self.assertEqual(by_query[query]["reason_code"], "CONCLUSION_NO_DEPENDENCY_ON_REVOKED_RULING")

        # 裁定后这些结论仍可作放行依据：转正放行，且作废裁定在签发时被剔除、不回流
        receipt = self.pipe.submit_promotion(
            request_id="REQ-SWITCH-1",
            comparison_id=comparison_id,
            operator="switch_ops",
        )
        self.assertEqual(receipt["decision"], "APPROVED", msg=json.dumps(receipt, ensure_ascii=False))
        self.assertEqual(receipt["issued_generation"], revoke_result["record"]["new_generation"] + 1)
        self.assertEqual(receipt["excluded_revoked_ruling_ids"], ["R-NONTOP"])

        current_active = self.pipe.publisher.get_current_meta("active")
        self.assertIsNotNone(current_active)
        self.assertNotIn("R-NONTOP", current_active.ruling_ids)
        revoked_rows = self.pipe.vault_service.list_rulings(status="revoked")
        self.assertEqual([r.ruling_id for r in revoked_rows], ["R-NONTOP"])

        classify = self.pipe.classify_and_audit("磷酸铁锂蓄电池组", role="active", record_audit=False)
        top = classify["classification"]["candidates"][0]
        self.assertEqual(top["ruling_id"], "R-TOP")
        self.assertEqual(top["hs_code"], "85076000")
        self.assertEqual(top["mfn_rate"], 10.0)

        # 重试不重复签发
        retry = self.pipe.submit_promotion(request_id="REQ-SWITCH-1", comparison_id=comparison_id)
        self.assertTrue(retry["idempotent_replay"])
        self.assertEqual(retry["receipt_id"], receipt["receipt_id"])
        self.assertEqual(self.generation_ids(), [1, 2, 3, 4])

    def test_revoked_top_basis_conclusion_is_invalidated_and_blocks_promotion(self) -> None:
        self.pipe.ingest_jsonl_file("B-Q1", SAMPLE_DIR / "hs_bulletin_2026q1.jsonl")
        gen1 = self.pipe.publish_index(as_of_date="2026-03-31", role="active")
        self.assertEqual(gen1["generation_id"], 1)
        self.pipe.ingest_jsonl_file(
            "B-Q2", SAMPLE_DIR / "hs_revision_delta_2026q2.jsonl", supersede_previous=True
        )
        shadow = self.pipe.publish_index(as_of_date="2026-06-30", role="shadow")
        comparison = self.pipe.compare_active_and_shadow(
            ["锂离子蓄电池储能模组", "冰鲜大西洋鲑鱼三文鱼", "改良种用纯种马"]
        )
        comparison_id = comparison["comparison_id"]
        battery = next(i for i in comparison["items"] if i["query_text"] == "锂离子蓄电池储能模组")
        self.assertEqual(battery["shadow_top_ruling_id"], "RUL-2026-013")

        revoke_result = self.pipe.revoke_rulings(
            ticket_id="REV-2026-0520",
            operator="compliance_reviewer_01",
            reason="海关总署公告撤回固态电池暂定税率归类预裁定并恢复原税则",
            revoked_ruling_ids=["RUL-2026-013"],
            rollback_to_generation=gen1["generation_id"],
        )
        adjudication = revoke_result["conclusion_adjudication"]
        battery_adj = next(
            item for item in adjudication["adjudications"] if item["query_text"] == "锂离子蓄电池储能模组"
        )
        self.assertEqual(battery_adj["status"], "INVALIDATED")
        self.assertEqual(battery_adj["dependency_role"], "top_basis")
        self.assertEqual(battery_adj["reason_code"], "VOIDED_RULING_IS_TOP_BASIS")

        receipt = self.pipe.submit_promotion(
            request_id="REQ-REV-TOP-1",
            comparison_id=comparison_id,
        )
        self.assertEqual(receipt["decision"], "BLOCKED")
        codes = self.reason_codes(receipt)
        self.assertIn("COMPARISON_CONCLUSION_NOT_USABLE", codes)
        self.assertIn("VOIDED_RULING_IS_TOP_BASIS", codes)
        self.assertIsNone(receipt["issued_generation"])
        # 撤单产生 gen3；被拦停的转正不得再签发 gen4
        self.assertEqual(self.generation_ids(), [1, 2, 3])

    def test_rule_only_adjudication_requires_targeted_recheck_before_release(self) -> None:
        self.build_clean_pair()
        comparison = self.pipe.compare_active_and_shadow(CRAFT_QUERIES)
        comparison_id = comparison["comparison_id"]

        outcome = self.pipe.promotion_service.adjudicate_after_revocation(
            ["R-NONTOP"],
            comparison_id=comparison_id,
            live_recheck=False,
        )
        self.assertEqual(outcome.recheck_required_count, 1)
        battery = next(a for a in outcome.adjudications if a.query_text == "磷酸铁锂蓄电池组")
        self.assertEqual(battery.status, "RECHECK_REQUIRED")
        self.assertEqual(battery.reason_code, "REVOKED_RULING_IS_NON_TOP_CANDIDATE")

        receipt = self.pipe.submit_promotion(
            request_id="REQ-RECHECK-1",
            comparison_id=comparison_id,
        )
        self.assertEqual(receipt["decision"], "BLOCKED")
        self.assertIn("COMPARISON_CONCLUSION_NOT_USABLE", self.reason_codes(receipt))

    def test_legacy_promote_shadow_extended_with_request_id_uses_gate(self) -> None:
        active, shadow = self.build_clean_pair()
        comparison = self.pipe.compare_active_and_shadow(["磷酸铁锂蓄电池组"])
        comparison_id = comparison["comparison_id"]

        # 既有 promote_shadow 增加 request_id 后改走闸门，返回回执而非裸 summary
        receipt = self.pipe.promote_shadow(
            shadow["generation_id"],
            request_id="LEGACY-GATE-1",
            comparison_id=comparison_id,
        )
        self.assertEqual(receipt["decision"], "APPROVED")
        self.assertEqual(receipt["issued_generation"], active["generation_id"] + 2)

        # 同一请求经旧入口重试仍返回原回执
        replay = self.pipe.promote_shadow(
            shadow["generation_id"],
            request_id="LEGACY-GATE-1",
            comparison_id=comparison_id,
        )
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(replay["receipt_id"], receipt["receipt_id"])

        # 不带新参数时保持既有低层行为：返回带 generation_id 的 summary，不经过回执表
        summary = self.pipe.promote_shadow(shadow["generation_id"], note="legacy raw promote")
        self.assertEqual(summary["role"], "active")
        self.assertGreater(summary["generation_id"], receipt["issued_generation"])
        self.assertNotIn("decision", summary)

    def test_http_gateway_promote_compare_adjudicate_and_replay(self) -> None:
        self.build_clean_pair()
        server = build_http_server(self.pipe, host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"
        try:
            with urllib.request.urlopen(f"{base}/routes", timeout=5) as resp:
                routes = json.loads(resp.read().decode("utf-8"))["routes"]
            paths = {route["path"] for route in routes}
            self.assertIn("/api/v1/shadow/promote", paths)
            self.assertIn("/api/v1/shadow/comparisons", paths)
            self.assertIn("/api/v1/shadow/conclusions/adjudicate", paths)

            compare_payload = self._http_post(
                base, "/api/v1/shadow/compare", {"queries": CRAFT_QUERIES}
            )
            comparison_id = compare_payload["comparison_id"]
            self.assertTrue(compare_payload["promotion_recommended"])

            receipt = self._http_post(
                base,
                "/api/v1/shadow/promote",
                {"request_id": "HTTP-REQ-1", "comparison_id": comparison_id, "operator": "http_ops"},
            )
            self.assertEqual(receipt["decision"], "APPROVED")
            self.assertEqual(receipt["receipt_id"], receipt["receipt_id"])
            self.assertGreater(receipt["issued_generation"], 0)

            replay = self._http_post(
                base,
                "/api/v1/shadow/promote",
                {"request_id": "HTTP-REQ-1", "comparison_id": comparison_id},
            )
            self.assertTrue(replay["idempotent_replay"])
            self.assertEqual(replay["receipt_id"], receipt["receipt_id"])

            fetched = self._http_get(base, "/api/v1/shadow/promotion/receipt?request_id=HTTP-REQ-1")
            self.assertEqual(fetched["receipt_id"], receipt["receipt_id"])

            comparisons = self._http_get(base, "/api/v1/shadow/comparisons")
            self.assertGreaterEqual(comparisons["count"], 1)
            one = self._http_get(base, f"/api/v1/shadow/comparisons?comparison_id={comparison_id}")
            self.assertEqual(one["comparison"]["comparison_id"], comparison_id)

            blocked = self._http_post(
                base,
                "/api/v1/shadow/promote",
                {"request_id": "HTTP-BLOCK-1", "shadow_generation_id": 999999},
            )
            self.assertEqual(blocked["decision"], "BLOCKED")
            self.assertIn("SHADOW_GENERATION_NOT_FOUND", self.reason_codes(blocked))

            adjudication = self._http_post(
                base,
                "/api/v1/shadow/conclusions/adjudicate",
                {"revoked_ruling_ids": ["R-NONTOP"], "live_recheck": False},
            )
            self.assertIn("adjudications", adjudication)
            self.assertIn("valid_count", adjudication)
        finally:
            server.shutdown()
            server.server_close()

    def test_cli_promote_approved_and_blocked(self) -> None:
        self.build_clean_pair()
        common = [
            "--db", str(self.db_path),
            "--snapshots", str(self.snap_dir),
            "--policy", str(POLICY_PATH),
            "--weights", str(WEIGHTS_PATH),
        ]

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(common + ["promote", "--request-id", "CLI-OK-1", "--query", "磷酸铁锂蓄电池组"])
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["decision"], "APPROVED", msg=json.dumps(out, ensure_ascii=False))
        self.assertTrue(out["idempotent_replay"] is False)

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = cli_main(
                common
                + [
                    "promote",
                    "--request-id",
                    "CLI-BLOCK-1",
                    "--shadow-generation",
                    "999999",
                ]
            )
        self.assertEqual(rc2, 0)
        blocked_out = json.loads(buf2.getvalue())
        self.assertEqual(blocked_out["decision"], "BLOCKED")

        # CLI 重试同一请求编号返回原回执
        buf3 = io.StringIO()
        with redirect_stdout(buf3):
            cli_main(common + ["promote", "--request-id", "CLI-OK-1", "--query", "磷酸铁锂蓄电池组"])
        replay_out = json.loads(buf3.getvalue())
        self.assertTrue(replay_out["idempotent_replay"])
        self.assertEqual(replay_out["receipt_id"], out["receipt_id"])

    @staticmethod
    def _http_post(base: str, path: str, payload: dict) -> dict:
        request = urllib.request.Request(
            f"{base}{path}",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.loads(response.read().decode("utf-8"))

    @staticmethod
    def _http_get(base: str, path: str) -> dict:
        with urllib.request.urlopen(f"{base}{path}", timeout=5) as response:
            return json.loads(response.read().decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
