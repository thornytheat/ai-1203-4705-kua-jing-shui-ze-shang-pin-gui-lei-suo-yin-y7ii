> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 跨境税则商品归类索引（`customs_hs_bulletin`）

面向外贸关务合规复核专员的纯 Python 3.11 标准库后端服务。系统处理跨境税则子目修订增量包、双版本影子归类比对与作废裁定撤单回滚，所有持久化基于 SQLite WAL 与原子临时文件替换快照，零第三方依赖。

## 快速运行

```bash
# 运行全部单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 初始化基线并演示增量影子比对
PYTHONPATH=src python3 -m customs_hs_bulletin init-demo

# 正常归类检索与审计回执生成
PYTHONPATH=src python3 -m customs_hs_bulletin classify --query "冰鲜大西洋鲑鱼三文鱼"

# 执行作废裁定撤单并回滚至基线世代（新世代号单调递增）
PYTHONPATH=src python3 -m customs_hs_bulletin revoke --file sample_data/ruling_revocations.json

# 脏数据与空命中安全退化演示
PYTHONPATH=src python3 -m customs_hs_bulletin dirty-demo

# 重启回读持久化状态
PYTHONPATH=src python3 -m customs_hs_bulletin status

# 启动 HTTP JSON 服务（默认端口 18324）
PYTHONPATH=src python3 -m customs_hs_bulletin serve --host 0.0.0.0 --port 18324
```

## 影子转正闸门（双版本比对 → 放行/拦停回执）

`POST /api/v1/shadow/compare` 的每次比对都会登记为带证据链的**比对结论集**（`comparison_id`，逐条结论记录正式/影子侧首选与前 3 候选 `ruling_id`）。转正请求统一走幂等闸门：

```bash
# 同一 request_id 重试只返回原回执，不重复签发世代
PYTHONPATH=src python3 -m customs_hs_bulletin promote \
  --request-id PRM-20260630-001 --comparison-id CMP-xxxxxxxx
```

- **放行（`decision=APPROVED`）**：影子版核验通过（世代存在、角色为 shadow、裁定记录完整、快照可物化）、结论集仍有效且无 `severity=blocker` 的阻断级差异（含超阈值税率跳变与影子丢命中）；随后经既有 `promote_shadow_to_active` 链路签发严格递增的新正式世代，回执给出每条放行理由。
- **拦停（`decision=BLOCKED`）**：影子核验失败、比对存在阻断级税率跳变/丢命中、或引用的结论集已失效/有条目被裁定失效时，不签发世代，回执 `reasons` 给出稳定理由码与明细。
- **幂等**：`request_id` 为主键；首次请求的回执（含 `receipt_id`、`issued_generation`、理由与 JSON 快照）持久化到 SQLite 与 `runtime/snapshots/promotion_receipts/`；重试（含重启后）原样返回并标记 `idempotent_replay=true`。
- **换版/撤单失效与影响面裁定**：正式索引因换版发布新 active 世代时，绑定旧正式世代的结论集整集随即 `INVALIDATED`；撤单回滚时不做全量重验，而是按证据链逐条裁定——作废裁定构成首选依据的结论立即失效（防止作废裁定随影子版回流，签发时还会二次校验新世代不含 revoked 裁定）；作废裁定仅为未排首位候选时做单查询定向复验，首选 HS/税率未漂移则结论仍可作放行依据；与作废裁定无证据依赖的结论保持有效。可用 `POST /api/v1/shadow/conclusions/adjudicate` 手动触发裁定。

## HTTP 接口概览

- `GET /healthz`：健康检查与 SQLite WAL 日志模式确认
- `GET /routes`：查看全部已注册路由
- `GET /api/v1/status`：查询正式/影子世代、撤单版本与批次记录
- `POST /api/v1/ingest`：接入税则修订增量包并输出重复键冲突与生效窗重叠告警
- `POST /api/v1/shadow/publish`：按指定生效日期构建正式版或影子版索引世代
- `POST /api/v1/shadow/compare`：双版本影子归类比对与税率跳变裁决（登记比对结论集）
- `POST /api/v1/shadow/promote`：带核验与放行/拦停理由的幂等影子转正请求（别名 `/api/v1/shadow/promotion`）
- `GET /api/v1/shadow/promotion/receipt?request_id=`：回读转正回执；`GET /api/v1/shadow/promotions`：回执列表
- `GET /api/v1/shadow/comparisons[?comparison_id=]`：比对结论集列表/单集回读
- `POST /api/v1/shadow/conclusions/adjudicate`：撤单/换版后逐条裁定结论是否仍可作放行依据
- `POST /api/v1/rulings/revoke`：执行作废裁定撤单回滚（响应附带结论影响面裁定）
- `POST /api/v1/classify`：执行章目 BM25 与品名语义校准融合归类并写审计回执
- `GET /api/v1/audit`：列出历史审计回执
