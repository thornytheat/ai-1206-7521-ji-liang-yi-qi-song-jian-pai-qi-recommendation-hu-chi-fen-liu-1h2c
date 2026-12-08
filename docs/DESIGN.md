# 系统设计说明 — 计量仪器送检排期推荐互斥分流与复检熔断引擎

## 1. 业务背景与总体目标

检测机构接单员在受理企业送检的计量仪器（压力表、热电偶、精密天平、三坐标测头、标准扭矩扳手等）时，需要从排期推荐引擎获取最优实验室工位与校准班次推荐。当多个排期排序模型与约束策略并行灰度时，系统必须确保：

1. **零污染互斥分流**：同一互斥实验域内至多激活一个实验方案，分流归属与候选提交顺序无关；不同正交层之间通过独立盐值哈希实现流量正交。
2. **严格时间窗隔离**：所有实验生效期统一换算为 UTC 整数秒，采用半开区间 `[start_utc, end_utc)` 判定在窗状态，并拦截同互斥域内的重叠飞行窗。
3. **复检失配自动熔断**：持续监控复检退单率与置信度分布，一旦突破护栏阈值或检测到分布外（OOD）稀缺仪器特征，自动熔断并回切至 `control_baseline`。
4. **状态一致性与可审计凭证**：实验状态变更采用 SQLite WAL `BEGIN IMMEDIATE` 乐观锁推进，同步刷新 `config_hash` 并失效下游缓存；所有分流与熔断记录以 SHA-256 哈希链形式写入台账并支持原子导出。

## 2. 分层与无环依赖架构

`src/lab_calib_ab/` 采用严格单向无环依赖拓扑（DAG），跨子包交互仅允许经过 `contracts.py`、`service.py` 与 `__init__.py` 公开门面：

- **基础与接入解析层**：
  - `metro_req_router`：负责送检请求清洗、ISO/IEC 17025 能力域与不确定度等级解析、UTC 半开窗口判定与重叠检测、SHA-256 加盐分桶。
  - `calib_srm_probe`：负责流量比例卡方 SRM 检验与单趟 Welford 在线均值/方差监控（抵御大基线偏置相消与零方差除零）。
  - `metro_uplift_eval`：负责试验组与对照组净提升计算、Welch Z 检验、ECE/Brier 校准评估以及空队列/全负例安全防护。
- **仲裁、熔断与审计层**：
  - `cert_mutex_matrix`：基于 `(priority_rank, -traffic_weight, exp_code)` 全序键完成输入序无关的互斥域仲裁，并维护 `config_hash` 级联缓存。
  - `retest_breaker_gate`：提供 `±500` 平移稳定 LogSumExp/Softmax、Helmholtz 自由能 + 遥测 Z-范数 OOD 拒判、复检超限自动回切及 `config_hash` 决策缓存。
  - `metro_ab_ledger`：基于 `calib_wal_db` 写入 SHA-256 哈希链凭证，提供 `config_hash` 摘要缓存与临时文件 `flush + os.fsync + os.replace` 原子 JSON 导出。
- **状态协调与离线探测层**：
  - `calib_exp_registry`：封装 SQLite WAL `BEGIN IMMEDIATE` 乐观锁状态机，管理实验发版、熔断与回滚；变更后刷新 `config_hash` 并通知 `cert_mutex_matrix`、`retest_breaker_gate`、`metro_ab_ledger` 清除旧缓存。
  - `calib_guard_eval`：整合分流器、仲裁器、SRM 探针、熔断门限与净收益评估器，执行温度敏感度扫描、置换不变性校验与 OOD 拒判基准测试。

## 3. 容错与降级策略

- **存储路径不可写降级**：当配置的 SQLite 路径父目录被普通文件阻塞或无法创建时，`calib_wal_db` 自动切换至系统临时目录下的隔离兜底库，并在返回元信息中标注 `degraded=True` 与降级原因。
- **极端数值稳定性**：logits 在温度缩放后先减最大值再指数化；Welford 累加器使用在线增量 `delta` 与非负 `M2`，并在 `sqrt(variance + eps)` 内部加入平滑项。
- **乐观并发冲突控制**：注册中心写事务采用 `BEGIN IMMEDIATE` 显式校验 `expected_version`，版本号不匹配立即回滚并抛出 `VersionConflictError`（HTTP 接口映射为 `409 Conflict`）。
