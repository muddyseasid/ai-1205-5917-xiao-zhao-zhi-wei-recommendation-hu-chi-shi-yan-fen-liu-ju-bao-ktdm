# 数据字典 · campus_ab_breaker

## 1. 应届生请求与槽位规则契约

| 字段 | 类型 | 约束/格式 | 说明 |
|---|---|---|---|
| `request_id` | `string` | 非空唯一标识 | 单次校招职位推荐会话流水号 |
| `grad_uid` | `string` | NFKC + strip 后非空 | 应届生候选人标识；空白串将被标记为 `EMPTY_GRAD_UID` 拒绝 |
| `layer_id` | `string` | `recall_layer` / `rerank_layer` / `cold_start_boost` / `fake_job_shield` | 正交实验层名称 |
| `degree_level` | `string` | `bachelor` / `master` / `phd` / `associate` / `all` | 学历过滤条件，不区分大小写 |
| `rule_id` | `string` | 非空字符串 | 互斥槽位规则编号 |
| `start_bucket` | `integer` | `0 <= start_bucket < end_bucket` | 半开区间起点（含） |
| `end_bucket` | `integer` | `start_bucket < end_bucket <= total_buckets` | 半开区间终点（不含） |
| `priority_tier` | `integer` | 100..500 | 显式仲裁优先级，数值越大越优先 |
| `is_breaker_shield` | `boolean` | `true` / `false` | 虚假岗位防护盾标记，在同优先级中优先胜出 |

## 2. 虚假岗位举报窗口与止损单字段

| 字段 | 类型 | 约束 | 说明 |
|---|---|---|---|
| `experiment_id` | `string` | 非空 | 被监控的校招实验 ID |
| `impressions` | `integer` | `>= 0` | 窗口期职位曝光总次数 |
| `reports_total` | `integer` | `>= 0` | 应届生提交的虚假岗位举报数 |
| `category_logits` | `object<string, number>` | 有限实数 | 举报子类别对数几率（`fee_fraud`, `ghost_posting`, `salary_bait`, `agency_masquerade`） |
| `ticket_id` | `string` | `tkt_<12hex>` | 止损熔断单唯一编号 |
| `stop_loss_action` | `string` | 枚举 | `SERVE_EXPERIMENT` / `THROTTLE_CANARY_10PCT` / `ROUTE_TO_SHIELD_FALLBACK` / `FREEZE_AND_ROLLBACK_EPOCH` |

## 3. SQLite WAL 持久化表结构

### `campus_exp_epochs`
- `singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1)`
- `active_version INTEGER NOT NULL`
- `active_config_hash TEXT NOT NULL`
- `updated_at TEXT NOT NULL`

### `campus_epoch_history`
- `epoch_version INTEGER PRIMARY KEY`
- `epoch_label TEXT NOT NULL`
- `epoch_salt TEXT NOT NULL`
- `total_buckets INTEGER NOT NULL`
- `config_hash TEXT NOT NULL`
- `layers_json TEXT NOT NULL`
- `breaker_policy_json TEXT NOT NULL`
- `halted_experiments_json TEXT NOT NULL`
- `actor TEXT NOT NULL`
- `reason TEXT NOT NULL`
- `created_at TEXT NOT NULL`

### `campus_effective_views`
- `seq_id INTEGER PRIMARY KEY AUTOINCREMENT`
- `view_id TEXT NOT NULL`
- `epoch_version INTEGER NOT NULL`
- `config_hash TEXT NOT NULL`
- `total_requests INTEGER NOT NULL`
- `routed_count INTEGER NOT NULL`
- `preempted_count INTEGER NOT NULL`
- `rejected_count INTEGER NOT NULL`
- `experiment_counts_json TEXT NOT NULL`
- `decisions_json TEXT NOT NULL`
- `created_at TEXT NOT NULL`

### `campus_breaker_tickets`
- `seq_id INTEGER PRIMARY KEY AUTOINCREMENT`
- `ticket_id TEXT NOT NULL`
- `experiment_id TEXT NOT NULL`
- `previous_state TEXT NOT NULL`
- `new_state TEXT NOT NULL`
- `stop_loss_action TEXT NOT NULL`
- `report_rate REAL NOT NULL`
- `posterior_risk_score REAL NOT NULL`
- `dominant_category TEXT NOT NULL`
- `epoch_version INTEGER NOT NULL`
- `config_hash TEXT NOT NULL`
- `reason_code TEXT NOT NULL`
- `issued_at TEXT NOT NULL`

## 4. 曝光台账漂移复核契约（M8）

### `LedgerExposureRow` 台账实际曝光行
| 字段 | 类型 | 约束 | 说明 |
|---|---|---|---|
| `ledger_row_id` | `string` | 非空 | 台账来源记录唯一标识，进入证据链 |
| `experiment_id` / `control_id` | `string` | 非空 | 复核实验对（实验侧/对照侧） |
| `epoch_version` | `integer` | `>= 1` | 曝光所属世代，用于选取该世代有效配额 |
| `assigned_arm` | `string` | `TREATMENT` / `CONTROL` | 曝光实际分配到的比较臂 |
| `attribution` | `string` | `ROUTED` / `FALLBACK_DIVERTED` | `FALLBACK_DIVERTED` 为举报熔断后改投基线，单独归因 |
| `bucket_id` | `integer \| null` | 可空 | 路由时确定性桶号 |
| `exposure_metric` | `number` | 有限实数 | 进入 Welch Z 检验的曝光指标 |
| `source_ticket_id` | `string \| null` | 可空 | 触发转基线的熔断止损单号 |

### `EpochExpectedQuota` 世代有效配额
| 字段 | 类型 | 说明 |
|---|---|---|
| `epoch_version` | `integer` | 配额生效世代 |
| `treatment_weight` / `control_weight` | `number` | 该世代两比较槽位的发布权重（`weight_share`） |
| `expected_treatment_share` | `number` | 派生只读字段：`treatment_weight/(treatment_weight+control_weight)` |
| `config_hash` | `string` | 世代配置哈希，随证据链持久化 |

### 复核结论枚举
- 严重度 `severity`：`CRITICAL` / `WARNING` / `INSUFFICIENT_SAMPLE` / `HEALTHY` / `UNQUOTED`
- 止损动作 `stop_loss_action`：`ROUTE_TO_SHIELD_FALLBACK`（仅 CRITICAL）/ `HOLD_MONITOR` / `HOLD_WAIT_FOR_LATE_EXPOSURES` / `HOLD_NO_ACTION` / `SERVE_EXPERIMENT`

### `campus_drift_reviews`（SQLite 表）
- `seq_id INTEGER PRIMARY KEY AUTOINCREMENT`
- `review_id TEXT NOT NULL`
- `experiment_id TEXT NOT NULL`、`control_id TEXT NOT NULL`
- `severity` / `status` / `reason_code` / `stop_loss_action TEXT NOT NULL`
- `breaker_trigger_recommended INTEGER NOT NULL`
- `epoch_versions_json TEXT NOT NULL`（触及的全部世代）
- `pooled_chi_square REAL NOT NULL`
- `observed_treatment_total` / `observed_control_total` / `fallback_diverted_total INTEGER NOT NULL`
- `evidence_json TEXT NOT NULL`（逐世代：`config_hash`、预期份额、期望/实际计数、卡方、台账行 ID 与转基线条目）
- `finding_json TEXT NOT NULL`（完整结论快照）
- `reviewed_at TEXT NOT NULL`
- 索引：`idx_drift_reviews_exp_epoch (experiment_id, reviewed_at)`；按世代查询在服务层对 `epoch_versions_json` 做包含匹配。
