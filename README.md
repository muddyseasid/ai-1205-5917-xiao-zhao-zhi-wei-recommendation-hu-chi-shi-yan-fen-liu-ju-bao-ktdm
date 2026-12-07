> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# campus_ab_breaker · 校招职位推荐互斥实验分流与举报超标熔断引擎

面向应届生校招职位推荐在线实验与虚假岗位举报护栏的零外部依赖（Python 3.11 标准库）工程引擎。系统通过确定性哈希分桶、最大余额配额切分、显式优先级互斥仲裁、Welford 在线曝光漂移检验、数值稳定后验举报熔断、SQLite WAL 乐观锁世代库及原子台账导出，确保实验零污染分流与举报超标自动止损。

## 架构与七大独立子包

| 模块 | 子包路径 | 职责摘要 |
|---|---|---|
| M1 分桶路由 | `src/campus_ab_breaker/grad_bucket_assigner/` | 应届生会话确定性 SHA-256 分桶与单条/批分流一致保障 |
| M2 互斥仲裁 | `src/campus_ab_breaker/mutex_slot_arbiter/` | 互斥槽位零重叠裁决、显式优先级仲裁与 `config_hash` 绑定 |
| M3 曝光漂移监控 | `src/campus_ab_breaker/exposure_drift_monitor/` | Welford 在线均值方差 Z 检验、SRM 卡方检测与空曝光桶保护 |
| M4 举报熔断器 | `src/campus_ab_breaker/report_rate_circuit/` | 稳定 LogSumExp/Softmax 风险后验打分、状态机止损熔断与世代同步 |
| M5 配额余额守卫 | `src/campus_ab_breaker/quota_remainder_guard/` | `Decimal` 最大余额法切分互斥槽位与总配额精确守恒 |
| M6 实验世代状态库 | `src/campus_ab_breaker/campus_exp_epoch_db/` | SQLite WAL `BEGIN IMMEDIATE` 乐观锁更新、回滚与 `config_hash` 广播 |
| M7 生效台账 | `src/campus_ab_breaker/campus_ab_chronicle/` | 互斥生效视图、举报熔断止损单持久化台账与原子 JSON 导出 |

## 快速运行（Python 3.11 纯标准库）

### 1. 运行完整单元测试（48+ 测试）

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. CLI 子命令

```bash
# 运行完整演示（加载配置、初始化世代库、执行互斥分流、漂移校验、触发熔断并导出台账）
PYTHONPATH=src python3 -m campus_ab_breaker.cli demo

# 运行退化与脏数据边界测试流程
PYTHONPATH=src python3 -m campus_ab_breaker.cli degraded

# 对指定应届生会话文件执行互斥分流
PYTHONPATH=src python3 -m campus_ab_breaker.cli route-mutex --requests sample_data/grad_session_requests.json

# 评估虚假岗位举报信号并触发止损熔断单
PYTHONPATH=src python3 -m campus_ab_breaker.cli trip-breaker --experiment-id exp_cold_boost_v2 --reports 28 --impressions 500
```

### 3. 启动 HTTP 服务与健康检查

```bash
PYTHONPATH=src python3 -m campus_ab_breaker.server --host 127.0.0.1 --port 18717
```

主要接口：
- `GET /healthz`
- `GET /routes`
- `POST /api/v1/campus-ab/route`
- `POST /api/v1/campus-ab/guardrail/trip`
- `POST /api/v1/campus-ab/epoch/publish`
- `GET /api/v1/campus-ab/chronicle/recent`

### 4. 容器构建与启动

```bash
docker compose up --build -d
curl -s http://127.0.0.1:18717/healthz
```
