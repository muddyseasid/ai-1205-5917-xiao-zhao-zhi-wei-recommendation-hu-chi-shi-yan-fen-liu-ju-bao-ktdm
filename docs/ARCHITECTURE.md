# 架构与核心设计 · campus_ab_breaker · 校招职位推荐互斥实验分流与举报超标熔断引擎

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）
- **核心机制**：围绕应届生校招职位推荐互斥槽位与虚假岗位举报护栏，组合确定性 SHA-256 分桶、Hamilton 最大余额配额守恒、显式优先级零重叠仲裁、Welford 在线曝光漂移检验、数值稳定 LogSumExp/Softmax 举报后验熔断、SQLite WAL `BEGIN IMMEDIATE` 乐观锁世代状态库及跨模块 `config_hash` 广播台账。
- **业务场景**：搜推实验平台工程师与校招风控值班人员，用于管理并发召回/重排实验的流量隔离、曝光均衡核验与虚假招聘岗位举报超标自动止损。

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| `应届生分桶路由` | 对单条与批应届生会话执行确定性 SHA-256 分桶与均匀度核验；`campus_ab_breaker.grad_bucket_assigner.GradBucketAssignerService` | `src/campus_ab_breaker/grad_bucket_assigner/bucket_hasher.py` `src/campus_ab_breaker/grad_bucket_assigner/contracts.py` `src/campus_ab_breaker/grad_bucket_assigner/service.py` | `tests/test_grad_bucket_assigner.py` |
| 解析重叠规则冲突并按显式优先级与 `config_hash` 裁决唯一槽位 | `POST /api/v1/campus-ab/route` | `src/campus_ab_breaker/mutex_slot_arbiter/slot_arbiter.py` `src/campus_ab_breaker/mutex_slot_arbiter/contracts.py` `src/campus_ab_breaker/mutex_slot_arbiter/service.py` | `tests/test_mutex_slot_arbiter.py` |
| `曝光漂移监控` | 单趟 Welford 在线计算曝光均值方差 Z 检验与 SRM 卡方核验；`campus_ab_breaker.exposure_drift_monitor.ExposureDriftMonitorService` | `src/campus_ab_breaker/exposure_drift_monitor/drift_ztest.py` `src/campus_ab_breaker/exposure_drift_monitor/contracts.py` `src/campus_ab_breaker/exposure_drift_monitor/service.py` | `tests/test_exposure_drift_monitor.py` |
| `举报熔断器` | 计算虚假岗位举报后验风险并驱动四态止损状态机 | `src/campus_ab_breaker/report_rate_circuit/report_breaker.py` `src/campus_ab_breaker/report_rate_circuit/contracts.py` `src/campus_ab_breaker/report_rate_circuit/service.py` | `tests/test_report_rate_circuit.py` |
| 按 `Decimal` 最大余额法切分互斥层桶配额并校验总额守恒 | `campus_ab_breaker.quota_remainder_guard.QuotaRemainderGuardService` | `src/campus_ab_breaker/quota_remainder_guard/slot_quota_guard.py` `src/campus_ab_breaker/quota_remainder_guard/contracts.py` `src/campus_ab_breaker/quota_remainder_guard/service.py` | `tests/test_quota_remainder_guard.py` |
| 通过 SQLite WAL 乐观锁发布/回滚世代并广播 `config_hash` | `POST /api/v1/campus-ab/epoch/publish` | `src/campus_ab_breaker/campus_exp_epoch_db/epoch_wal_store.py` `src/campus_ab_breaker/campus_exp_epoch_db/contracts.py` `src/campus_ab_breaker/campus_exp_epoch_db/service.py` | `tests/test_campus_exp_epoch_db.py` |
| `生效视图与台账` | 持久化互斥生效视图、熔断止损单与漂移复核结论并原子导出 JSON 快照 | `src/campus_ab_breaker/campus_ab_chronicle/chronicle_ledger.py` `src/campus_ab_breaker/campus_ab_chronicle/contracts.py` `src/campus_ab_breaker/campus_ab_chronicle/service.py` |
| `台账漂移复核` | 按曝光所属世代有效配额复核 SRM 卡方、熔断转基线单独归因、最小样本护栏与严重漂移熔断联动 | `src/campus_ab_breaker/exposure_ledger_audit/ledger_audit_engine.py` `src/campus_ab_breaker/exposure_ledger_audit/contracts.py` `src/campus_ab_breaker/exposure_ledger_audit/service.py` | `tests/test_exposure_ledger_audit.py` | `tests/test_campus_ab_chronicle.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | 多条互斥规则或熔断护栏命中同一桶区间：显式排序键 `(-priority_tier, -is_breaker_shield, rule_id)` 裁决并生成区间冲突记录 | `src/campus_ab_breaker/mutex_slot_arbiter/slot_arbiter.py:15` | `tests/test_mutex_slot_arbiter.py::TestMutexSlotArbiter::test_order_invariant_priority_arbitration` |
| INV-02 | 循环小数流量配额（如 `1/3`、`0.3333`）切分桶区间：`Decimal` 精确计算整除部分并按最大余额分配余数，校验半开区间连续守恒 | `src/campus_ab_breaker/quota_remainder_guard/slot_quota_guard.py:45` | `tests/test_quota_remainder_guard.py::TestQuotaRemainderGuard::test_largest_remainder_exact_conservation` |
| INV-03 | 并发或陈旧配置请求提交至世代状态库：SQLite `BEGIN IMMEDIATE` 事务内校验 `expected_version == current_version`，冲突抛 `EpochConflictError` | `src/campus_ab_breaker/campus_exp_epoch_db/epoch_wal_store.py:122` | `tests/test_campus_exp_epoch_db.py::TestCampusExpEpochDb::test_begin_immediate_optimistic_lock_rejects_stale` |
| INV-04 | 虚假岗位分类 Logits 达 `±500` 时计算后验风险：按局部最大值 `max(logits)` 平移的 `stable_logsumexp` 与 `stable_softmax` | `src/campus_ab_breaker/report_rate_circuit/report_breaker.py:19` | `tests/test_report_rate_circuit.py::TestReportRateCircuit::test_stable_logsumexp_softmax_extreme_logits` |
| INV-05 | 曝光流带有 `1e8` 常数偏移或全常数零方差：Welford 单趟在线均值与 `M2` 归约，`eps` 置于 `sqrt(se_sq + variance_epsilon)` 内并特判同值常流 | `src/campus_ab_breaker/exposure_drift_monitor/drift_ztest.py:27` | `tests/test_exposure_drift_monitor.py::TestExposureDriftMonitor::test_welford_large_offset_and_zero_variance` |
| INV-06 | 实验桶曝光数为 0 或样本单侧为空桶：返回显式状态码 `EMPTY_BUCKET` / `ZERO_TOTAL_EXPOSURES` / `INSUFFICIENT_SAMPLE` | `src/campus_ab_breaker/exposure_drift_monitor/drift_ztest.py:79` | `tests/test_exposure_drift_monitor.py::TestExposureDriftMonitor::test_empty_bucket_zero_denominator_guard` |
| INV-07 | 批分流混入空 UID、非法层或乱序请求：单条与批路由共用纯函数内核 `assign_single_kernel`，逐条独立隔离异常请求 | `src/campus_ab_breaker/grad_bucket_assigner/bucket_hasher.py:44` | `tests/test_grad_bucket_assigner.py::TestGradBucketAssigner::test_single_vs_batch_invariance` |
| INV-08 | 发布、回滚或熔断更新世代后下游继续复用旧缓存：`campus_exp_epoch_db` 广播新 `config_hash` 至 M2/M4/M7，清理旧缓存并拒绝陈旧 `expected_config_hash` | `src/campus_ab_breaker/campus_exp_epoch_db/service.py:41` | `tests/test_end_to_end.py::TestCampusAbEndToEnd::test_cross_module_config_hash_propagation_on_publish_and_rollback` |
| INV-09 | 跨世代台账拿当前份额套历史曝光会把配额变更误判成漂移：按每行 `epoch_version` 选取该世代有效配额，逐世代卡方后池化，并在证据中保留世代 `config_hash` | `src/campus_ab_breaker/exposure_ledger_audit/ledger_audit_engine.py:74` | `tests/test_exposure_ledger_audit.py::TestEpochQuotaAwareSrm::test_mixed_epoch_ledger_pools_epoch_evidence_with_generation_quotas` |
| INV-10 | 举报熔断后改投基线的曝光若计入对照会制造虚假 SRM：`FALLBACK_DIVERTED` 行单独归因，不进入任一侧计数且保留来源止损单号 | `src/campus_ab_breaker/exposure_ledger_audit/ledger_audit_engine.py:60` | `tests/test_exposure_ledger_audit.py::TestFallbackAttribution::test_fallback_diversion_cannot_manufacture_control_skew` |
| INV-11 | 迟到小样本被过早下结论：任一侧低于最小样本只返回 `INSUFFICIENT_SAMPLE` 且禁止熔断；严重漂移结论与证据链落库，可按实验与世代追溯 | `src/campus_ab_breaker/exposure_ledger_audit/ledger_audit_engine.py:161` | `tests/test_exposure_ledger_audit_e2e.py::TestLedgerAuditRuntime::test_late_samples_are_held_without_any_halt` |
