# 跨境税则商品归类索引技术契约规范（SPEC）

## 1. 模块依赖 DAG 契约

7 个独立业务子包严格遵循单向有向无环依赖，跨模块只允许导入公开 `contracts` / `service` 接口，禁止循环依赖：

```
M1 tariff_entry_ingest
  └──► M2 hs_revision_vault (+ tariff_db)
         └──► M3 shadow_index_pub
                ├──► M4 ruling_revoke_mgr
                └──► M5 chapter_bm25_engine
                       └──► M6 duty_conflict_check
                              └──► M7 customs_replay_audit (+ tariff_db)
M8 shadow_promotion（转正闸门）
  ├──► M3 shadow_index_pub（世代核验与转正签发）
  ├──► M6 duty_conflict_check（阻断级差异/税率跳变与证据链）
  └──► tariff_db（comparison_verdicts / comparison_conclusions / promotion_receipts）
  事件接线由 bulletin_pipeline 门面完成：M3 换版发布与 M4 撤单回滚后调用 M8 失效/裁定
```

## 2. 核心数据契约与边界规则

### 2.1 HS 编码前导零保形
- 所有 `hs_code` 必须为 6、8 或 10 位纯数字字符串（如 `"01012100"`、`"03021400"`）。
- 禁止以 `int` 或 `float` 传入或存储，系统同时记录 `leading_zero_count` 供关务核对。

### 2.2 字符级 Offset 对齐契约
- 对含全角字母、数字、组合变音符、中英混排和 Emoji 的商品品名，`tokenize_with_offsets` 为每个 `TokenSpan` 记录 `[char_start, char_end)`。
- 恒等式要求：`raw_text[span.char_start:span.char_end] == span.raw_slice`。

### 2.3 重复业务键冲突归因与生效窗重叠判定
- 同一批次出现相同 `ruling_id` 时，按优先级降序、生效日更晚、先到保留三条规则仲裁，被取代行进入 `ConflictRecord` 并保留差异字段与完整快照。
- 税则生效时间窗显式声明 `interval_mode`（默认 `half_open` 即 `[effective_from, effective_to)`，可选 `closed` 即 `[effective_from, effective_to]`）。同 `hs_code` 重叠区间写入 `OverlapAlert` 并默认阻断放行。

### 2.4 防未来穿越 IDF 与缓存失效契约
- 索引构建与 BM25 平滑 IDF：
  `IDF(t) = ln(1 + (N_eff - df_eff(t) + 0.5) / (df_eff(t) + 0.5))`
  其中 `N_eff` 与 `df_eff(t)` 仅统计满足 `effective_from <= as_of_date` 且未作废的裁定。修改或新增未来生效裁定对历史 `as_of_date` 的 IDF 影响严格为 `0`。
- 快照缓存键固定为 `gen:<generation_id>|fp:<config_fingerprint>|date:<as_of_date>`；权重变更、新世代发布或撤单回滚时立即失效并重建。

### 2.5 异构分数校准、IPS 纠偏与空命中语义
- BM25 分数与字符 n-gram 余弦相似度通过 Z-Score 标准化或 RRF（`1 / (rrf_k + rank)`）融合，满足正比例缩放不变性。
- 曝光位置纠偏采用逆倾向权重 `propensity = max(0.15, (1 / pos) ** ips_decay)`。
- 无命中查询返回 `status_code="EMPTY_MATCH"` 且候选列表为空；离线评估在空正样本与全负场景下返回约定状态码（`ALL_EMPTY_POSITIVE` / `PARTIAL_EMPTY_POSITIVE`），零除零异常。

### 2.6 撤单回滚世代单调性
- 每次撤单回滚后，新签发的 `generation_id` 必须严格大于回滚前当前正式世代号，并在 `ruling_revocations` 中保留工单号、操作员、撤单原因与作废裁定列表。

### 2.7 影子转正闸门、幂等回执与结论时效裁定（M8）
- 每次 M6 比对必须登记为 `comparison_verdicts` 结论集（绑定 `active_generation`/`shadow_generation`/配置指纹/查询集哈希），并逐查询落 `comparison_conclusions`；每条结论保存双版本首选 `ruling_id` 与前 3 候选证据链 `active/shadow_candidate_ids`，差异条目新增的证据字段向后兼容。
- 转正请求以客户端 `request_id` 为幂等键持久化于 `promotion_receipts`（主键）。首次请求经闸门裁决后签发或拦停；同一 `request_id` 重试（含进程重启后）必须返回同一 `receipt_id` 与同一 `issued_generation` 的原回执，回放响应标记 `idempotent_replay=true`，且不得新增任何索引世代或回执行。
- 放行的必要条件：影子世代存在且角色为 `shadow`、绑定裁定记录完整、快照可物化（影子核验通过）；引用的结论集状态为 `VALID` 且无 `INVALIDATED`/`RECHECK_REQUIRED` 条目；比对报告不存在 `severity=blocker` 条目（含 `|税率差| >= max_duty_jump_pct` 的阻断级税率跳变与影子丢命中）。任一不满足返回 `decision=BLOCKED`、`issuance_status=REJECTED`、`issued_generation=NULL`，并在 `reasons` 中给出稳定理由码与可读理由；放行回执给出 `APPROVED/ISSUED` 与签发世代。
- 正式索引因换版（新 active 世代）更新时，所有绑定旧正式世代且仍为 `VALID` 的结论集及其条目立即置 `INVALIDATED`（理由码 `ACTIVE_INDEX_VERSION_REPLACED`）。
- 撤单更新触发按证据链的影响面裁定（不全量重验）：作废裁定为某结论正式/影子首选依据时，该结论立即 `INVALIDATED`（`VOIDED_RULING_IS_TOP_BASIS`）；作废裁定仅出现在候选集且非首位时，执行该单查询定向复验，首选 HS/税率不变则维持/恢复 `VALID`（`NON_TOP_REVOKED_TARGETED_RECHECK_CONFIRMED`），发生漂移则 `INVALIDATED`（`RANKING_DRIFT_AFTER_REVOCATION`），未复验前为 `RECHECK_REQUIRED`；与作废裁定无证据依赖的结论保持 `VALID`（`CONCLUSION_NO_DEPENDENCY_ON_REVOKED_RULING`）。
- 作废裁定防回流双保险：M3 转正签发沿用“`status='revoked'` 不进入新世代”的过滤，M8 签发后校验新 active 世代 `ruling_ids` 与当前 revoked 集合交集为空，并在回执 `excluded_revoked_ruling_ids` 中登记被剔除的作废裁定；`ShadowIndexPublisher.load_snapshot` 重建快照时同样排除 revoked 裁定。
