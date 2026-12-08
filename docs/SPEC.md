# 数据契约与接口规范

## 1. 核心数据模型

### 1.1 `IntakeOrder`（送检排期推荐请求）

| 字段 | 类型 | 说明 |
|---|---|---|
| `order_id` | `str` | 送检单唯一标识 |
| `clerk_id` | `str` | 接单员编号 |
| `instrument_tag` | `str` | 仪器资产编码 |
| `raw_scope_text` | `str` | 原始计量能力描述（含可能存在的脏字符） |
| `requested_at` | `str` | ISO-8601 请求时间戳（支持 `Z`、时区偏移或无时区 UTC） |
| `urgency_tier` | `str` | 紧急度档位：`NORMAL` / `EXPEDITED` / `EMERGENCY` |
| `telemetry_features` | `list[float]` | 仪器历史 drift/复杂度遥测特征向量 |

### 1.2 `ExperimentSlot`（实验飞行窗与互斥配置）

| 字段 | 类型 | 说明 |
|---|---|---|
| `exp_code` | `str` | 实验唯一编码 |
| `layer_id` | `str` | 所属正交层 |
| `mutex_domain` | `str` | 互斥域标识 |
| `priority_rank` | `int` | 优先级排名（数值越小优先级越高） |
| `traffic_weight` | `float` | 流量分配权重 `(0, 1]` |
| `start_utc` | `str` | 生效开始时间（含端点 `[start_utc`） |
| `end_utc` | `str` | 生效结束时间（不含端点 `end_utc)`） |
| `bucket_range` | `tuple[int, int]` | 万分比桶区间 `[low_bps, high_bps)` |

### 1.3 `BreakerAssessment`（复检熔断与 OOD 判定输入/输出）

- 输入：
  - `exp_code`: `str`
  - `observed_retest_rate`: `float`（当前滑动窗口复检退单率）
  - `logits`: `list[float]`（排序候选风险 logits，可覆盖 `[-500, +500]` 范围）
  - `feature_z_values`: `list[float]`（标准化遥测特征向量）
  - `temperature`: `float`（默认 `1.0`，`> 0`）
- 输出：
  - `tripped`: `bool`（是否触发熔断回切）
  - `active_arm`: `str`（正常为实验组，熔断/拒判时强制回切 `control_baseline`）
  - `free_energy`: `float`（Helmholtz 自由能 `-T * LogSumExp(logits / T)`）
  - `z_norm`: `float`（遥测 L2 Z-范数）
  - `trigger_reasons`: `list[str]`

## 2. 数值与协议不变量

1. **半开区间约束**：UTC 整数秒 `t` 满足 `start_epoch <= t < end_epoch` 才处于窗口内；同互斥域两实验 `i != j` 满足 `max(s_i, s_j) < min(e_i, e_j)` 即判定窗口重叠。
2. **数值误差上界**：`shifted_logsumexp(logits, T)` 相对 50 位高精度 `Decimal` 参考值绝对/相对误差 `< 1e-6`。
3. **安全状态码**：离线评测模块遇到空队列返回 `status_code = "EMPTY_COHORT"`，遇到全员复检失败分桶返回 `status_code = "ALL_NEGATIVE_BUCKET"`，不抛出除零异常。
4. **哈希链约束**：台账第 `k` 条记录满足 `entry_digest = sha256(canonical_payload + "|" + prev_digest)`，且 `records[k].prev_digest == records[k-1].entry_digest`。
5. **原子导出约束**：JSON 导出先在目标目录写入临时文件并执行 `flush()` + `os.fsync()`，再经 `os.replace()` 原子替换目标文件，完成后目录内不残留临时文件。

## 3. HTTP JSON API 端点

- `GET /healthz`：服务健康检查与数据库状态摘要。
- `GET /routes`：列出所有已注册 HTTP 路由。
- `POST /api/v1/router/assign`：清洗送检单、解析 ISO-17025 域并执行互斥分桶。
- `POST /api/v1/mutex/arbitrate`：顺序无关互斥域优先级仲裁。
- `POST /api/v1/srm/probe`：SRM 卡方检验与 Welford 遥测统计。
- `POST /api/v1/breaker/assess`：复检熔断与 Helmholtz OOD 判定。
- `POST /api/v1/uplift/evaluate`：试验组 vs 对照组净提升与护栏评测。
- `GET /api/v1/registry/state`：查询当前实验注册表与 `config_hash`。
- `POST /api/v1/registry/transition`：WAL 乐观锁推进实验状态并失效下游缓存。
- `GET /api/v1/ledger/entries`：分页查询与校验 SHA-256 哈希链台账。
- `POST /api/v1/ledger/export`：原子导出哈希链台账 JSON。
- `POST /api/v1/guard/probe`：运行离线敏感度、SRM 校准与 OOD 探针。
- `POST /api/v1/pipeline/dispatch`：执行端到端接单分流、熔断校验与台账落盘。
