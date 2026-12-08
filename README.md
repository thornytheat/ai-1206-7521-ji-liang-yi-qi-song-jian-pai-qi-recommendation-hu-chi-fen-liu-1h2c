> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# lab_calib_ab — 计量仪器送检排期推荐互斥分流与复检失败熔断系统

面向检测机构接单员的计量仪器校准排期推荐 A/B 分流与护栏引擎，基于纯 Python 3.11 标准库实现（零第三方依赖），提供确定性互斥实验分流、样本比例失衡（SRM）与在线方差监控、复检退单率自动熔断及分布外（OOD）回切、离线净收益评测、SQLite WAL 乐观锁实验注册中心、SHA-256 哈希链审计台账及原子 JSON 导出。

## 架构概览

核心代码位于 `src/lab_calib_ab/`，按领域拆分为 9 个职责独立且依赖无环（DAG）的子包：

1. `metro_req_router`：清洗送检单文本（BOM、零宽字符、全角字符），解析 ISO/IEC 17025 计量能力域与不确定度等级，执行 UTC 半开区间 `[start_utc, end_utc)` 实验窗判定与重叠检测，并完成 SHA-256 加盐确定性分桶。
2. `cert_mutex_matrix`：基于显式全序优先级仲裁同一互斥域下的多个实验冲突，结果与输入候选顺序无关，并提供基于 `config_hash` 的仲裁缓存。
3. `calib_srm_probe`：对流量分配比例执行 Pearson 卡方 SRM 校验，同时采用单趟 Welford 在线算法监控复检退单率遥测均值与方差，稳健处理 `1e5` 大基线偏置与零方差队列。
4. `retest_breaker_gate`：在复检退单率越界或遭遇 OOD 仪器风险样本时自动熔断并回切至 `control_baseline`；内置 `±500` 平移稳定 LogSumExp/Softmax、Helmholtz 自由能与 Z-范数双门限拒判，以及 `config_hash` 熔断决策缓存。
5. `metro_uplift_eval`：评估试验策略与对照基线的排期履约提升、Welch Z 统计量、ECE/Brier 校准误差及复检护栏，安全隔离 `EMPTY_COHORT` 与 `ALL_NEGATIVE_BUCKET`。
6. `calib_exp_registry`：基于 SQLite WAL `BEGIN IMMEDIATE` 与 `expected_version` 乐观锁管理实验发版、熔断与回滚；状态变更后刷新 `config_hash` 并同步失效下游四个缓存模块。
7. `metro_ab_ledger`：持久化 SHA-256 哈希链分流与熔断凭证流水，支持链条完整性校验、`config_hash` 摘要缓存与临时文件 `flush + os.fsync + os.replace` 原子 JSON 导出。
8. `calib_guard_eval`：离线开展温度敏感度扫描、SRM 分桶均匀性校准、候选顺序置换不变性验证与 OOD 拒判探针评估。
9. `calib_release_gate`：基于原始遥测出具送检放行判定。按 `(batch_id, sample_id)` 幂等去重重试遥测；维护版本化、不可变的校准基准并持久化到同一 WAL 库；样本不足时经偏移检查后才允许沿用旧基准放行；晚到错样本撤回会污染关联基准并撤回依赖它的旧判定；评估与哈希链台账始终引用同一 `(baseline_version, config_hash)`。

## 快速运行

### 运行全部单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### CLI 子命令

```bash
PYTHONPATH=src python3 -m lab_calib_ab.cli demo
PYTHONPATH=src python3 -m lab_calib_ab.cli degraded
PYTHONPATH=src python3 -m lab_calib_ab.cli assign --order-id ORD-901 --scope "热工校准 0.1级" --clerk CLK-12
PYTHONPATH=src python3 -m lab_calib_ab.cli breaker --retest-rate 0.14 --logits "2.5,-0.5,-1.2"
PYTHONPATH=src python3 -m lab_calib_ab.cli eval --scenario-file sample_data/calib_eval_cohorts.json
PYTHONPATH=src python3 -m lab_calib_ab.cli release --mode ingest --sample-id S1 --batch-id B1 --value 10.02
PYTHONPATH=src python3 -m lab_calib_ab.cli release --mode promote --min-required-samples 8
PYTHONPATH=src python3 -m lab_calib_ab.cli release --mode evaluate --evaluation-id EVAL-1 --observed-value 10.05
PYTHONPATH=src python3 -m lab_calib_ab.cli release --mode retract --sample-id S1
```

`release` 子命令支持 `ingest` / `retract` / `promote` / `evaluate` / `evidence` 五种模式；门限状态落在同一 SQLite WAL 库，CLI 多次独立调用之间共享去重键、基准版本与撤回状态。

### 启动 HTTP JSON 服务

```bash
PYTHONPATH=src python3 -m lab_calib_ab.server --host 0.0.0.0 --port 8000
```

或通过 Docker Compose 在端口 `20021` 启动：

```bash
docker compose up --build
curl -s http://127.0.0.1:20021/healthz
curl -s http://127.0.0.1:20021/routes
```

## 目录结构

- `configs/`：实验策略阈值（`calib_exp_policy.json`）与互斥域种子配置（`metro_layers_seed.json`）。
- `docs/`：系统设计说明（`DESIGN.md`）与数据契约规范（`SPEC.md`）。
- `sample_data/`：包含脏字符送检请求、高偏置复检遥测批与评测队列样本（均为 JSON）。
- `src/lab_calib_ab/`：核心实现包与 SQLite WAL 持久化底座、CLI、HTTP 服务与端到端编排管线。
- `tests/`：覆盖 9 个独立子包（含放行门限内存引擎与 WAL 持久化仓库）及端到端流程的 `unittest` 测试套件。
