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
