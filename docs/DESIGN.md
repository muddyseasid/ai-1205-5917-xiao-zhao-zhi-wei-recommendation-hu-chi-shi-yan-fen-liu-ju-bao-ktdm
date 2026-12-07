# 系统设计文档 · 校招职位推荐互斥实验分流与举报超标熔断（`campus_ab_breaker`）

## 1. 系统定位与架构概览

- **领域**：AI/ML - 搜索与推荐
- **核心机制**：围绕应届生校招职位推荐互斥槽位与虚假岗位举报护栏，组合确定性 SHA-256 分桶、Hamilton 最大余额配额守恒、显式优先级零重叠仲裁、Welford 在线曝光漂移检验、数值稳定 LogSumExp/Softmax 举报后验熔断、SQLite WAL `BEGIN IMMEDIATE` 乐观锁世代状态库及跨模块 `config_hash` 广播台账。
- **使用者与场景**：搜推实验平台工程师与校招风控值班人员，用于管理并发召回/重排实验的流量隔离、曝光均衡核验与虚假招聘岗位举报超标自动止损。
- **业务对象与输出**：对象：应届生校招职位推荐互斥槽位与虚假岗位举报护栏；结果：零污染互斥实验生效视图与举报超标止损熔断单
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| 应届生分桶路由 | 对单条与批应届生会话执行确定性 SHA-256 分桶与均匀度核验 | `campus_ab_breaker.grad_bucket_assigner.GradBucketAssignerService` | `src/campus_ab_breaker/grad_bucket_assigner/bucket_hasher.py` `src/campus_ab_breaker/grad_bucket_assigner/contracts.py` `src/campus_ab_breaker/grad_bucket_assigner/service.py` | `tests/test_grad_bucket_assigner.py` |
| 互斥槽位仲裁 | 解析重叠规则冲突并按显式优先级与 `config_hash` 裁决唯一槽位 | `POST /api/v1/campus-ab/route` | `src/campus_ab_breaker/mutex_slot_arbiter/slot_arbiter.py` `src/campus_ab_breaker/mutex_slot_arbiter/contracts.py` `src/campus_ab_breaker/mutex_slot_arbiter/service.py` | `tests/test_mutex_slot_arbiter.py` |
| 曝光漂移监控 | 单趟 Welford 在线计算曝光均值方差 Z 检验与 SRM 卡方核验 | `campus_ab_breaker.exposure_drift_monitor.ExposureDriftMonitorService` | `src/campus_ab_breaker/exposure_drift_monitor/drift_ztest.py` `src/campus_ab_breaker/exposure_drift_monitor/contracts.py` `src/campus_ab_breaker/exposure_drift_monitor/service.py` | `tests/test_exposure_drift_monitor.py` |
| 举报熔断器 | 计算虚假岗位举报后验风险并驱动四态止损状态机 | `POST /api/v1/campus-ab/guardrail/trip` | `src/campus_ab_breaker/report_rate_circuit/report_breaker.py` `src/campus_ab_breaker/report_rate_circuit/contracts.py` `src/campus_ab_breaker/report_rate_circuit/service.py` | `tests/test_report_rate_circuit.py` |
| 配额余额守卫 | 按 `Decimal` 最大余额法切分互斥层桶配额并校验总额守恒 | `campus_ab_breaker.quota_remainder_guard.QuotaRemainderGuardService` | `src/campus_ab_breaker/quota_remainder_guard/slot_quota_guard.py` `src/campus_ab_breaker/quota_remainder_guard/contracts.py` `src/campus_ab_breaker/quota_remainder_guard/service.py` | `tests/test_quota_remainder_guard.py` |
| 实验世代状态库 | 通过 SQLite WAL 乐观锁发布/回滚世代并广播 `config_hash` | `POST /api/v1/campus-ab/epoch/publish` | `src/campus_ab_breaker/campus_exp_epoch_db/epoch_wal_store.py` `src/campus_ab_breaker/campus_exp_epoch_db/contracts.py` `src/campus_ab_breaker/campus_exp_epoch_db/service.py` | `tests/test_campus_exp_epoch_db.py` |
| 生效视图与台账 | 持久化互斥生效视图、熔断止损单与漂移复核结论并原子导出 JSON 快照 | `GET /api/v1/campus-ab/chronicle/recent` | `src/campus_ab_breaker/campus_ab_chronicle/chronicle_ledger.py` `src/campus_ab_breaker/campus_ab_chronicle/contracts.py` `src/campus_ab_breaker/campus_ab_chronicle/service.py` | `tests/test_campus_ab_chronicle.py` |
| 台账漂移复核 | 从台账实际曝光按所属世代有效配额复核 SRM，转基线曝光单独归因，严重漂移联动熔断并留存可追溯证据 | `POST /api/v1/campus-ab/drift/audit-ledger` `GET /api/v1/campus-ab/drift/reviews` | `src/campus_ab_breaker/exposure_ledger_audit/ledger_audit_engine.py` `src/campus_ab_breaker/exposure_ledger_audit/contracts.py` `src/campus_ab_breaker/exposure_ledger_audit/service.py` | `tests/test_exposure_ledger_audit.py` `tests/test_exposure_ledger_audit_e2e.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 规则优先级冲突仲裁 | 多条互斥规则或熔断护栏命中同一桶区间；直觉处理易导致：按列表顺序覆盖，打乱规则顺序导致命中结果变化 | 显式排序键 `(-priority_tier, -is_breaker_shield, rule_id)` 裁决并生成区间冲突记录 | `src/campus_ab_breaker/mutex_slot_arbiter/slot_arbiter.py:15` | `tests/test_mutex_slot_arbiter.py::TestMutexSlotArbiter::test_order_invariant_priority_arbitration` |
| 离散配额舍入守恒分配 | 循环小数流量配额（如 `1/3`、`0.3333`）切分桶区间；直觉处理易导致：各槽位独立四舍五入后总桶数不等于 `total_buckets` | `Decimal` 精确计算整除部分并按最大余额分配余数，校验半开区间连续守恒 | `src/campus_ab_breaker/quota_remainder_guard/slot_quota_guard.py:45` | `tests/test_quota_remainder_guard.py::TestQuotaRemainderGuard::test_largest_remainder_exact_conservation` |
| 并发更新乐观锁冲突拦截 | 并发或陈旧配置请求提交至世代状态库；直觉处理易导致：后写直接覆盖新版本配置，导致实验拓扑回退丢失 | SQLite `BEGIN IMMEDIATE` 事务内校验 `expected_version == current_version`，冲突抛 `EpochConflictError` | `src/campus_ab_breaker/campus_exp_epoch_db/epoch_wal_store.py:122` | `tests/test_campus_exp_epoch_db.py::TestCampusExpEpochDb::test_begin_immediate_optimistic_lock_rejects_stale` |
| 极端得分数值溢出稳定性 | 虚假岗位分类 Logits 达 `±500` 时计算后验风险；直觉处理易导致：直接调用 `math.exp(500)` 触发 `OverflowError` 或 `0/0` `NaN` | 按局部最大值 `max(logits)` 平移的 `stable_logsumexp` 与 `stable_softmax` | `src/campus_ab_breaker/report_rate_circuit/report_breaker.py:19` | `tests/test_report_rate_circuit.py::TestReportRateCircuit::test_stable_logsumexp_softmax_extreme_logits` |
| 单趟方差归约与零方差保护 | 曝光流带有 `1e8` 常数偏移或全常数零方差；直觉处理易导致：朴素 `E[x^2]-E[x]^2` 出现负方差 `NaN` 或零方差除零崩溃 | Welford 单趟在线均值与 `M2` 归约，`eps` 置于 `sqrt(se_sq + variance_epsilon)` 内并特判同值常流 | `src/campus_ab_breaker/exposure_drift_monitor/drift_ztest.py:27` | `tests/test_exposure_drift_monitor.py::TestExposureDriftMonitor::test_welford_large_offset_and_zero_variance` |
| 空集与零正样本安全评测 | 实验桶曝光数为 0 或样本单侧为空桶；直觉处理易导致：Z 检验与 SRM 卡方出现 `0/0` `ZeroDivisionError` 或误告警 | 返回显式状态码 `EMPTY_BUCKET` / `ZERO_TOTAL_EXPOSURES` / `INSUFFICIENT_SAMPLE` | `src/campus_ab_breaker/exposure_drift_monitor/drift_ztest.py:79` | `tests/test_exposure_drift_monitor.py::TestExposureDriftMonitor::test_empty_bucket_zero_denominator_guard` |
| 单条与拼批推理结果一致性 | 批分流混入空 UID、非法层或乱序请求；直觉处理易导致：批统计或全局状态污染相邻正常应届生请求的桶号 | 单条与批路由共用纯函数内核 `assign_single_kernel`，逐条独立隔离异常请求 | `src/campus_ab_breaker/grad_bucket_assigner/bucket_hasher.py:44` | `tests/test_grad_bucket_assigner.py::TestGradBucketAssigner::test_single_vs_batch_invariance` |
| 版本与参数变更缓存自动失效 | 发布、回滚或熔断更新世代后下游继续复用旧缓存；直觉处理易导致：槽位仲裁、熔断阈值与台账沿用陈旧规则造成错分流 | `campus_exp_epoch_db` 广播新 `config_hash` 至 M2/M4/M7，清理旧缓存并拒绝陈旧 `expected_config_hash` | `src/campus_ab_breaker/campus_exp_epoch_db/service.py:41` | `tests/test_end_to_end.py::TestCampusAbEndToEnd::test_cross_module_config_hash_propagation_on_publish_and_rollback` |
| 跨世代台账配额漂移误判 | 实验跨多个世代且中途调整配额，直觉处理易导致：拿当前份额套历史曝光，把正常的配额切换误报成 SRM 异常并错误止损 | 每行按 `epoch_version` 绑定该世代有效配额，逐世代卡方后池化；无配额行判 `UNQUOTED` 而非默认 50/50 | `src/campus_ab_breaker/exposure_ledger_audit/ledger_audit_engine.py:74` | `tests/test_exposure_ledger_audit.py::TestEpochQuotaAwareSrm::test_expected_share_uses_own_epoch_quota` |
| 熔断转基线污染对照组 | 举报熔断后改投基线的曝光直觉处理易导致：被计入原对照组，人为制造样本比例失衡并触发二次误熔断 | `FALLBACK_DIVERTED` 行保留原比较臂但排除在双侧计数外，单独归因并记录来源止损单号 | `src/campus_ab_breaker/exposure_ledger_audit/ledger_audit_engine.py:60` | `tests/test_exposure_ledger_audit.py::TestFallbackAttribution::test_fallback_diverted_rows_excluded_from_both_arms` |
| 迟到样本过早止损 | 世代刚发布、台账仅回流少量曝光，直觉处理易导致：小样本卡方波动触发熔断，误伤健康实验 | 最小样本护栏优先于卡方判定，不足时固定返回 `INSUFFICIENT_SAMPLE` 且 `breaker_trigger_recommended=False`；严重漂移复核幂等，已熔断不重复下发 | `src/campus_ab_breaker/exposure_ledger_audit/ledger_audit_engine.py:161` | `tests/test_exposure_ledger_audit_e2e.py::TestLedgerAuditRuntime::test_critical_drift_triggers_existing_breaker_halt` |

## 4. 核心不变式与一致性约束

- **分桶批不变性**：任意合法 `GradSessionRequest`，在单条接口与混杂脏数据的批量接口中得到的 `bucket_id` 与 `hash_digest_prefix` 逐位一致。
- **配额守恒律**：经 `QuotaRemainderGuardService` 切分的半开区间 `[start_bucket, end_bucket)` 无间隙、无重叠，且 `sum(bucket_count) == total_buckets`。
- **数值误差上界**：`stable_logsumexp` 与 `stable_softmax` 在 `±500` 极端输入下相对 `Decimal` 参考值的绝对误差 `< 1e-6`；Welford 方差相对 `statistics.variance` 误差 `< 1e-9`。
- **配置一致性**：每次世代发布、回滚或熔断停机后，`mutex_slot_arbiter`、`report_rate_circuit` 与 `campus_ab_chronicle` 持有的 `active_config_hash` 与 `campus_exp_epoch_db` 严格相等。

## 5. 运行边界与非目标范围

- 当前版本仅使用 Python 3.11 标准库运行单机 SQLite WAL 状态库与本地 HTTP 服务，不包含分布式多机 Raft 共识或 Redis 跨进程 pub/sub 总线。
