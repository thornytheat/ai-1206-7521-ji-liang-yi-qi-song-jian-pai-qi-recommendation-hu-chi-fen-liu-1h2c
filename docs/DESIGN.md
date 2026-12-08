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
  - `calib_release_gate`：基于原始（未平滑）遥测管理校准证据与放行判定，按 `(batch_id, sample_id)` 幂等去重、维护版本化不可变校准基准、在样本不足时经偏移检查后回退旧基准、处理晚到错样本撤回与判定撤回，并把状态持久化到同一 SQLite WAL 库。
- **状态协调与离线探测层**：
  - `calib_exp_registry`：封装 SQLite WAL `BEGIN IMMEDIATE` 乐观锁状态机，管理实验发版、熔断与回滚；变更后刷新 `config_hash` 并通知 `cert_mutex_matrix`、`retest_breaker_gate`、`metro_ab_ledger`、`calib_release_gate` 清除旧缓存。
  - `calib_guard_eval`：整合分流器、仲裁器、SRM 探针、熔断门限与净收益评估器，执行温度敏感度扫描、置换不变性校验与 OOD 拒判基准测试。

### 2.1 送检熔断放行门限的裁定模型

`calib_release_gate` 把"能不能放行"收敛为对校准证据充分性的显式裁定：

1. **样本不足时的双分支裁定**：当前非 legacy 的 ACTIVE 基准样本数达到 `min_calibration_samples` 才是充分新依据；否则进入旧基准回退分支。回退分支先用待确认样本对旧基准计算 z 值，只要存在 `|z| > shift_suspicion_sigma` 的观测即判 `HOLD/PENDING_SHIFT_SUSPECTED`，避免沿用旧基准放过刚发生的偏移；无偏移时才以 `LEGACY_BASELINE_FALLBACK` 放行，从而无需等齐新样本即可维持正常送检。
2. **晚到撤回的级联失效**：撤回把吸收该样本的基准标记为 `TAINTED` 并复制为新版本状态对象（基准本身不可变），同时撤回所有引用该基准的判定；后续评估直接 `REJECTED/CALIBRATION_BASELINE_TAINTED`，历史判定经 `check_releasable` 复查也不能再放行。
3. **同版引用与并发换版**：所有状态迁移在单把 `RLock` 下串行，基准一旦创建即不可变；评估在锁内完成判定并紧接着写台账，两者引用同一 `(baseline_version, config_hash)`。注册中心换版刷新 `config_hash` 后通过既有 `invalidate_cache` 广播链同步到放行门限，内存态与 WAL 持久态均以该哈希标注依据版本。
4. **持久化与重建**：`ReleaseGateStateRepository` 将样本、基准、判定分别落到 `calib_release_samples`、`calib_release_baselines`、`calib_release_verdicts` 三张 WAL 表；进程启动时 `hydrate` 全量重建内存门限，保证跨进程 CLI 调用与服务重启后去重键、撤回状态和判定撤回结论仍然有效。

## 3. 容错与降级策略

- **存储路径不可写降级**：当配置的 SQLite 路径父目录被普通文件阻塞或无法创建时，`calib_wal_db` 自动切换至系统临时目录下的隔离兜底库，并在返回元信息中标注 `degraded=True` 与降级原因。
- **极端数值稳定性**：logits 在温度缩放后先减最大值再指数化；Welford 累加器使用在线增量 `delta` 与非负 `M2`，并在 `sqrt(variance + eps)` 内部加入平滑项。
- **乐观并发冲突控制**：注册中心写事务采用 `BEGIN IMMEDIATE` 显式校验 `expected_version`，版本号不匹配立即回滚并抛出 `VersionConflictError`（HTTP 接口映射为 `409 Conflict`）。
