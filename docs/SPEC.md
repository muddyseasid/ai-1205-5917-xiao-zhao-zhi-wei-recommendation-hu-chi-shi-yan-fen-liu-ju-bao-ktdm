# 技术规格契约 · campus_ab_breaker

## 1. 模块依赖有向无环图（DAG）

```text
core/campus_wal_db.py
  ├── grad_bucket_assigner (M1)
  ├── quota_remainder_guard (M5)
  ├── exposure_drift_monitor (M3)
  └── campus_exp_epoch_db (M6)
        ├── mutex_slot_arbiter (M2) ──> grad_bucket_assigner (M1)
        ├── report_rate_circuit (M4)
        └── campus_ab_chronicle (M7) ──> M2, M3, M4, M5, M6
```

- 所有跨模块引用严格限定于各子包的 `__init__.py`、`contracts.py` 或 `service.py`。
- 禁止穿透导入兄弟子包的算法内部文件（`bucket_hasher.py`、`slot_arbiter.py`、`drift_ztest.py`、`report_breaker.py`、`slot_quota_guard.py`、`epoch_wal_store.py`、`chronicle_ledger.py`）。

## 2. 核心数学与数值规格

### 2.1 确定性分桶（M1）
- 对 `grad_uid` 与 `layer_id` 先执行 `unicodedata.normalize("NFKC", s).strip()`。
- 构造规范输入字节串 `"{epoch_salt}|{layer_id}|{normalized_uid}"`（UTF-8）。
- 取 `SHA-256` 前 8 字节大端无符号整数 `u64`，映射至半开区间 `[0, total_buckets)`：`bucket_id = u64 % total_buckets`。

### 2.2 最大余额法与配额守恒（M5）
- 给定权重量 `{w_i >= 0}`（总和 `W > 0`）与总桶数 `B > 0`：
  - `exact_i = (w_i * B) / W`（`Decimal` 精确算术）
  - `floor_i = floor(exact_i)`，余数 `rem_i = exact_i - floor_i`
  - 剩余桶 `R = B - sum(floor_i)` 按 `(-rem_i, -w_i, slot_id)` 确定性分配给前 `R` 个槽位各 `+1` 桶。
  - 严格断言 `sum(bucket_count_i) == B` 且各槽位构成连续半开区间 `[start_i, end_i)`。

### 2.3 Welford 在线方差与 Welch Z 检验（M3）
- 单趟递推：`delta = x_n - mean_{n-1}`，`mean_n = mean_{n-1} + delta / n`，`M2_n = M2_{n-1} + delta * (x_n - mean_n)`。
- 样本方差：`s^2 = max(0, M2_n / (n - 1))`（`n > 1`）。
- 标准误：`SE = sqrt(s_t^2 / n_t + s_c^2 / n_c + variance_epsilon)`。
- 空桶与样本不足保护：`n_t == 0` 或 `n_c == 0` 返回 `EMPTY_BUCKET`；`min(n_t, n_c) < min_samples` 返回 `INSUFFICIENT_SAMPLE`；双常流等均值返回 `ZERO_VARIANCE`。

### 2.4 数值稳定 LogSumExp / Softmax 与熔断状态机（M4）
- `m = max(logits)`，`LogSumExp(x) = m + log(sum_i exp(x_i - m))`，`Softmax_i(x) = exp(x_i - LogSumExp(x))`。
- 后验风险：`risk = sigmoid((report_rate / threshold) * sum_k(p_k * w_k) - 1.25)`。
- 状态转换：
  - `CLOSED -> OPEN`：`impressions >= min_impressions_for_trip` 且 `(report_rate >= open_report_rate_threshold or risk >= posterior_risk_threshold)`。
  - `OPEN -> HALF_OPEN`：`elapsed_cooldown_seconds >= cooldown_seconds`。
  - `HALF_OPEN -> CLOSED`：探针样本达标且未越限；`HALF_OPEN -> LOCKED_ROLLBACK`：探针再次越限。

## 3. 容限与错误码契约

| 错误类 | HTTP 状态码 | `error_code` | 触发条件 |
|---|---:|---|---|
| `InvalidTrafficSpecError` | 400 | `INVALID_TRAFFIC_SPEC` | 桶数非正、区间越界、权重为负、非法状态或非有限 Logit |
| `EpochConflictError` | 409 | `EPOCH_VERSION_CONFLICT` | `expected_version` 与数据库当前版本不一致 |
| `StaleConfigHashError` | 409 | `STALE_CONFIG_HASH` | 请求携带的 `expected_config_hash` 与当前世代哈希不匹配 |
| `CircuitBrokenError` | 400 | `CIRCUIT_BREAKER_OPEN` | 显式拦截已熔断实验的强制投放请求 |
