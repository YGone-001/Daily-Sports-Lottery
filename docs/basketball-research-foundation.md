# 篮球研究基础设施（`research/`）

本文件说明篮球历史研究的**长期契约**与使用方式。它只描述稳定设计与接口，
不承载任何阶段报告、不复制真实比赛数据。

---

## 一、定位与边界

`research/` 是离线研究包，与生产运行期（`utils/`、`models/`、`tools/`、`app.py`）
严格分离。

| 允许 | 禁止 |
| --- | --- |
| 读取已认证数据集与认证文件 | 写入 `data/*.json` 任何受保护存储 |
| 生成研究特征、切分清单、评价结果 | 创建生产预测快照 / 结算 / 评估行 |
| 只读访问历史赔率存储做映射审计 | 训练或晋升生产模型 |
| 写入 `reports/` 下的研究目录 | 发起任何体育数据源网络请求 |
| 复用既有球队映射与评估内核 | 新建等价的 Elo 引擎 / 球队映射 / 指标公式 |

研究产物**不得**被描述为真实生产预测成绩，也**不得**用于模型晋升。

---

## 二、模块地图

```text
research/
├── __init__.py            版本常量 + 确定性摘要 + 文件摘要
├── errors.py              ResearchError(reason, detail) —— 一律 fail closed
├── certified_dataset.py   数据集 + 认证载入、绑定校验、规范化研究记录
├── availability.py        时间点可用性契约（唯一时间语义裁决处）
├── team_state.py          按结果可用时间推进的球队状态机
├── features.py            赛前特征数据集（特征/标签分离）
├── splits.py              时间切分清单
├── metrics.py             评价指标接口（复用既有核心）
├── market_readiness.py    历史赔率映射可用性审计（只读）
└── cli.py                 唯一命令行入口
```

---

## 三、认证数据集适配器

### 3.1 绑定规则

认证产物内嵌了认证时使用的数据集，但**没有**记录数据集文件的 SHA-256。
因此绑定关系不能按目录约定推定，必须重算：

```text
games_digest(dataset.json["games"])  ==  games_digest(certification["dataset"]["games"])
```

其中 `games_digest` 是「逐场规范化内容摘要，再按 `provider_game_id` 排序后的列表摘要」。
文件 SHA-256 另外单独记录，用于证据追溯。

### 3.2 拒绝清单（全部 fail closed）

| 原因码 | 含义 |
| --- | --- |
| `dataset_path_not_found` | 数据集文件不存在 |
| `dataset_sha256_mismatch` | 与调用方声明的哈希不一致 |
| `certification_not_verified` | 认证结论不是 `VERIFIED` |
| `certification_window_incomplete` | `window_complete != true` |
| `certification_has_reasons` | 认证带有未解决原因 |
| `certification_plan_digest_missing` | 认证未绑定计划摘要 |
| `certification_dataset_binding_failed` | 数据集与认证载荷内容不一致 |
| `dataset_not_regular_season_only` | 数据集不是常规赛口径 |
| `dataset_claims_production_write` | 数据集声称写入了生产存储 |
| `dataset_regular_season_count_mismatch` | 声明场次与实际不符 |
| `dataset_reports_conflicts` | 数据集自带冲突记录 |
| `research_dataset_invalid` | 逐场校验失败（见下） |
| `duplicate_provider_game_id_across_datasets` | 跨数据集赛事 ID 冲突 |

逐场校验覆盖：赛季、竞赛类型、常规赛资格、完赛状态、球队编码、主客方向、
比分合法性、开赛时刻、截止时刻、证据字段完整性。

> 注意：认证数据集字段 `nba_home_team_id` 实际存的是 **BALLDONTLIE 球队 ID**
> （`utils.nba_history.parse_historical_games` 写入 `raw["home_team"]["id"]`）。
> 研究层按 balldontlie 映射校验，并在记录上标注
> `provider_team_id_namespace = "balldontlie"`，不按字段名误用 NBA 官方 ID。

---

## 四、时间点可用性契约

### 4.1 七个时间概念

| 概念 | 来源 | 说明 |
| --- | --- | --- |
| `scheduled_start_at` | 提供方 `datetime` | 计划开赛，带明确 UTC 偏移 |
| `actual_start_at` | — | 本数据源**不提供**，恒为 `None` |
| `actual_end_at` | — | 本数据源**不提供**，恒为 `None` |
| `source_observed_at` | 页级接收时刻 | 本应用实际观测到该记录的时间（真实证据） |
| `result_available_at` | 由策略推导 | 该结果在本契约下允许被使用的最早时刻 |
| `feature_as_of` | 目标比赛开赛时刻 | 生成赛前特征的截止时间 |
| `research_generated_at` | 挂钟 | 执行离线研究的时间，**不进入**确定性摘要 |

### 4.2 两种模式

```python
from research.availability import AvailabilityPolicy, MODE_STRICT, MODE_RETROSPECTIVE

strict = AvailabilityPolicy(mode=MODE_STRICT)
retro  = AvailabilityPolicy(mode=MODE_RETROSPECTIVE)                       # 默认：封闭比赛日
retro_delay = AvailabilityPolicy(mode=MODE_RETROSPECTIVE,
                                 closed_day_block=False, safety_delay_minutes=120)
```

| 模式 | `result_available_at` | 证据质量 |
| --- | --- | --- |
| `STRICT_OBSERVED_AS_OF` | `max(source_observed_at, assumed_end)`，缺观测即不可用 | `REAL_OBSERVATION_TIMESTAMP` |
| `RETROSPECTIVE_CONSERVATIVE_REPLAY` | 假定结束所在北京日的次日 00:00 | `ASSUMED_DURATION_NO_ACTUAL_END` |

判定一律 `result_available_at < feature_as_of`（严格小于）。

### 4.3 关于严格模式的真实结论

两个认证数据集都是**事后批量采集**：同一批页面的接收时刻远晚于其中所有比赛的开赛时刻。
因此在严格模式下，这些历史结果对任何历史目标比赛都不可用，历史样本为 0。

这是数据的真实属性，不是实现缺陷，也**不得**因此静默切换到回溯模式。

---

## 五、球队状态机

### 5.1 推进顺序

```text
for target in targets (按 feature_as_of 升序):
    while events[ptr].result_available_at < target.feature_as_of:
        apply(events[ptr]); ptr += 1
    snapshot(home), snapshot(away)
```

- 事件按 `(result_available_at, kickoff, provider_game_id)` 确定性排序；
- 输入顺序不影响结果；同一 ID 只应用一次；
- 目标比赛自身结果恒不参与其特征。

### 5.2 Elo 与既有实现的关系

Elo 参数（`prior_elo` / `k_factor` / `home_advantage_elo` / `elo_scale` /
`season_shrinkage`）与更新公式全部取自 `utils.nba_team_strength`。
`tests/test_research_team_state.py::test_elo_matches_existing_strength_engine`
固定了「在同一 `as_of` 上，状态机的 Elo 必须等于 `compute_team_strength`」这一等价性。

### 5.3 赛季过渡

| 策略 | Elo | 滚动窗口 | 生涯累计 |
| --- | --- | --- | --- |
| `SHRINK_ELO_RESET_ROLLING_WINDOWS`（默认） | 向先验收缩 | 跨季清空 | 保留 |
| `SHRINK_ELO_CARRY_ROLLING_WINDOWS` | 向先验收缩 | 跨季沿用 | 保留 |

默认策略在**目标赛季与球队已应用赛季不同**时即视为滚动窗口为空，
避免开季前几场拿上赛季（甚至季后赛）的「最近 10 场」当状态。
特征行以 `home_rolling_reset_for_new_season` / `away_rolling_reset_for_new_season` 显式标注。

### 5.4 休息语义

- `days_since_last_assumed_end` —— 基于**假定结束时刻**，不是真实终场；
  记录级 `rest_basis = "ASSUMED_END_NOT_ACTUAL_END"`。
- `hours_since_previous_scheduled_start` —— 基于**计划开赛时刻**，与休息时长不是一回事。
- `back_to_back` —— `days_since_last_assumed_end <= 1`。

---

## 六、特征数据集

### 6.1 行结构

```json
{
  "game":       { "provider_game_id": "...", "season": 2026, "...": "..." },
  "temporal":   { "scheduled_start_utc": "...", "feature_as_of": "...",
                  "result_available_at": "...", "availability_basis": "...",
                  "evidence_quality": "...", "retrospective_only": true,
                  "actual_start_utc": null, "actual_end_utc": null },
  "features":   { "<feature_name>": "..." },
  "labels":     { "home_win": 1, "home_score": 110, "away_score": 100,
                  "home_margin": 10, "total_score": 210 },
  "quality":    { "disposition": "INCLUDED", "cold_start": false,
                  "missing_feature_names": [], "data_quality_flags": [] },
  "provenance": { "dataset_digest": "...", "certification_digest": "...",
                  "feature_policy_version": "...", "state_policy_version": "..." }
}
```

### 6.2 处置枚举

`INCLUDED` / `COLD_START_INCLUDED` / `EXCLUDED_WITH_REASON` /
`BLOCKED_BY_AVAILABILITY` / `INVALID_INPUT`。

### 6.3 不可用特征（明确不提供）

`offensive rating`、`defensive rating`、`pace`、球员贡献、阵容、伤病、possessions。
缺少 possessions 与 box score 时，场均净胜分**不是**效率指标，不得改名冒用。

### 6.4 冷启动

无历史样本时 Elo 取 documented 先验并标记 `*_elo_is_prior_default = 1`；
滚动窗口无样本时输出 `null` 而非 `0.0`；`feature_missing_count` /
`feature_missing_ratio` 与 `feature_missingness` 汇总随产物输出。

---

## 七、时间切分

```python
from research.splits import SplitPolicy, build_split_manifest
manifest = build_split_manifest(rows, policy=SplitPolicy(dev_fraction=0.70,
                                                         embargo_days=7, warmup_games=100))
```

- 历史赛季按时间切成 `DEVELOPMENT` / `EMBARGO_EXCLUDED` / `VALIDATION`；
  最新赛季为 `TEMPORAL_EVALUATION`。
- 隔离带内比赛不进入任何窗口，避免跨边界的结果可用性污染。
- 2026–27 窗口已用于一次无调参重放，清单标注
  `PREVIOUSLY_INSPECTED_TEMPORAL_EVALUATION_WINDOW`，
  `untouched_holdout_available = false`。
- 清单显式声明 `random_shuffle=false`、`global_standardisation_before_split=false`、
  `test_window_used_for_tuning=false`、`feature_selection_from_test_labels=false`。

---

## 八、评价接口

```python
from research.metrics import evaluate_predictions
result = evaluate_predictions([{"p_home": 0.62, "y": 1}, ...])
```

复用 `utils.nba_model_evaluation.evaluate_rows` 的方向命中率 / Brier / LogLoss /
市场对照；本层只补校准曲线与分差误差。没有分差预测时 `margin_errors.available = false`，
不伪造 MAE/RMSE。样本量低于阈值时给出 `statistical_limitation` 提示。

---

## 九、命令行

```bash
# 只校验绑定关系
python -m research.cli verify \
  --dataset  <dataset.json> --certification <certification.json>

# 生成研究数据集（可重复 --dataset/--certification 配对）
python -m research.cli build \
  --dataset <d2025.json> --certification <c2025.json> \
  --dataset <d2026.json> --certification <c2026.json> \
  --out reports/<local-dir> --repeat 2 --shuffle-seed 20261201

# 从已有特征文件重建切分清单 / 审计赔率映射
python -m research.cli splits --features reports/<local-dir>/features.json
python -m research.cli market --features reports/<local-dir>/features.json \
  --odds-store data/odds_snapshots.json
```

- `--out` 必须落在 `--out-root`（默认 `<repo>/reports`）之内；指向 `data/` 一律拒绝。
- `--repeat N` 连续执行 N 次并比较内容摘要；`--shuffle-seed` 打乱输入顺序后比对，
  证明产物与输入顺序无关。
- CLI 默认零网络：`research/` 不导入任何 HTTP 客户端。

---

## 十、测试

| 文件 | 覆盖 |
| --- | --- |
| `tests/test_research_certified_dataset.py` | 输入契约、绑定、逐场拒绝清单 |
| `tests/test_research_availability.py` | 两种模式、边界、封闭日、时区 |
| `tests/test_research_team_state.py` | Elo 等价性、滚动窗口、赛季过渡、休息语义 |
| `tests/test_research_features.py` | 特征/标签隔离、自泄漏、未来泄漏、前缀不变性、打乱确定性 |
| `tests/test_research_splits_isolation.py` | 切分约束、指标接口、输出路径守卫、零网络、七库不变 |
| `tests/test_nba_certification_semantics.py` | IST 空分区语义、分区状态、截止后计数口径 |

测试只用合成夹具，不依赖本机 `reports/` 真实证据，Windows 与 Ubuntu 均可运行。

---

## 十一、Walk-Forward 回测与候选模型

```bash
python -m research.cli backtest \
  --features reports/<dir>/features.json \
  --split-manifest reports/<dir>/split-manifest.json \
  --research-games reports/<dir>/research-games.json \
  --out reports/<backtest-dir> --repeat 2
```

### 11.1 协议

1. 复现冻结切分并逐窗口核对 `provider_game_ids_digest`（不符即拒绝）。
2. development 内按**北京日历月**建立 expanding-window folds；
   fold 数量由真实日期分布决定（训练/验证都需达到最小规模），不预设固定值。
3. 训练样本准入条件是 `result_available_at < training_cutoff`。
4. validation 只做一次预先声明的候选比较；模型参数在此之后冻结。
5. 2026–27 的 296 场不参与训练、筛选或选择。

### 11.2 候选模型

| model_id | 任务 | 训练 | 说明 |
| --- | --- | --- | --- |
| `constant_half` | 主胜概率 | 无 | 无信息参考；0.5 无方向 |
| `historical_home_rate` | 主胜概率 | 训练窗主胜率 | 只用当前训练窗口 |
| `elo_probability` | 主胜概率 | 无 | 文档化 Elo 映射（+50 Elo / 400 logistic） |
| `production_margin_1` | 主胜概率 + 分差 | 无 | 只读调用 `basketball-margin-1`，整数百分比 |
| `logistic_elo_form` | 主胜概率 | L2 logistic（IRLS） | 纯 Python，训练集标准化 |
| `ridge_margin` | 主队净胜分 | L2 线性回归 | 纯 Python，正规方程 |

`logistic_elo_form` / `ridge_margin` 不引入任何新依赖：线性代数在
`research/models.py` 内以高斯消元实现，规模 ≤ 16×16。

### 11.3 生产模型的审计结论

`models/basketball_model.py::predict_basketball` 是**纯确定性函数**：
不训练、不拟合、不依赖赔率即可给出胜负概率。

- 概率：`p_home = 1 - Φ(0, margin, 11.5·√2)`，`margin = elo_diff/200·10 + 2.5`；
- 输出 `model_probabilities` 为**整数百分比**（分辨率 0.01，可能恰为 0/100）；
- 分差输出为 `basketball.spread`（主队视角，负值表示主队让分）；
- 与研究层 `elo_probability` 共享 Elo 输入但**概率映射不同**，是两个模型。

### 11.4 评价与不确定性

- 指标复用 `research.metrics.evaluate_predictions`（委托 `utils.nba_model_evaluation`）。
- 先报覆盖率，再在共同 cohort 上比较。
- 自助法以北京比赛日为分块单位，输出 accuracy / Brier / LogLoss 的 95% 区间，
  以及各模型相对参照模型的**配对**差值区间。
- 分组分析只对单一模型进行，避免多模型混桶重复计数。

### 11.5 窗口可比性

验证窗口若与 development 在平均实力差距、主胜率或历史样本量上差异明显，
必须在报告中先说明，再讨论命中率。`window_comparability.difficulty_comparable`
为 `false` 时，验证窗口的命中率不得作为模型的普遍表现。

### 11.6 产物

`backtest-manifest.json`、`model-registry.json`、`fold-manifests.json`、
`training-manifests.json`、`predictions.json`、`evaluation.json`、
`uncertainty.json`、`availability-sensitivity.json`、`market-comparison.json`、
`reproducibility.json`。全部写入 `reports/`，不进入 Git。

---

## 十二、概率校准研究

```bash
python -m research.cli calibrate \
  --features reports/<dir>/features.json \
  --split-manifest reports/<dir>/split-manifest.json \
  --research-games reports/<dir>/research-games.json \
  --out reports/<calibration-dir> --repeat 2
```

### 12.1 OOF 数据从哪来

校准只能在**时间隔离的 out-of-sample 概率**上做。

| 模型类型 | OOF 来源 | 标记 |
| --- | --- | --- |
| 有拟合参数（logistic / ridge） | 用先前时间块训练、只预测后续块 | `TRAINED_ON_PRIOR_BLOCKS_ONLY` |
| 无参数（Elo 概率、生产模型概率） | 预测是特征的确定性函数，从未见过标签 | `PARAMETER_FREE_MODEL_NO_LABEL_EXPOSURE` |

development（861 场）按月切块：首月是 warm-up（无历史 OOF），其余月份产出 OOF，
每个 OOF 块都记录 `training_cutoff` 与 `training_game_ids_digest`。

### 12.2 校准训练契约

对目标窗口 T，校准器只能使用 `result_available_at < T` 的 OOF 预测。
首个 OOF 月份没有历史 → `INSUFFICIENT_CALIBRATION_HISTORY`，退回 identity，
**不**使用 in-sample 数据。

### 12.3 四种方法

| 方法 | 形式 | 参数 |
| --- | --- | --- |
| `identity` | 不校准 | — |
| `platt` | `sigmoid(a·logit(p) + b)` | 牛顿法拟合 a、b |
| `temperature` | `sigmoid(logit(p)/T)` | log T 上三分搜索 |
| `isotonic` | 单调阶梯（PAVA） | 需 ≥200 行、≥10 个不同预测值、两类标签 |

概率在 logit 之前夹到 `[1e-6, 1-1e-6]`，裁剪次数计数并报告；输出始终在 `[0,1]`。

### 12.4 方法选择规则（预先声明）

1. pooled Brier **与** LogLoss 都必须优于 identity；
2. 且改善必须在多数校准窗口内成立；
3. 满足条件者取 pooled Brier 最低，并列取复杂度更低（temperature < platt < isotonic）；
4. 无人满足 → 保留 identity。

**ECE 单独改善不足以入选**：只降 ECE 却抬高 Brier/LogLoss 视为没有改善。

### 12.5 诊断指标

- 可靠性分箱：等宽 10 箱 + 等频 5 箱，每箱含样本数、预测均值、实际胜率、
  Wilson 95% 区间与 `reliable` 标记（≥30 行）。
- ECE：等宽与等频各一个，附完整分箱明细。
- Calibration Slope / Intercept：拟合 `y ~ sigmoid(slope·logit(p) + intercept)`，理想 (1, 0)。
- Brier 分解：Reliability / Resolution / Uncertainty；`use_distinct_values=True` 时恒等式精确，
  等宽分箱时只近似，残差如实输出。
- AUC：秩统计，并列按 0.5。

### 12.6 隔离

- 317 场 validation：不参与训练、不参与方法选择；校准器冻结后只做一次
  `PREVIOUSLY_INSPECTED_VALIDATION_DIAGNOSTIC` 描述性诊断。
- 296 场 temporal evaluation：不参与训练、选择或排名。
- 校准器只属于 research 层，**不得**接入生产预测链路。

---

## 十三、前瞻影子预测与不可变账本

### 13.1 一句话契约

**先预测、先冻结、后比赛、再记录结果、最后评价。**

历史回测（Phase 8-B/8-C）只能回答"过去发生了什么"，不能证明模型在真实赛前可用信息下
能否稳定工作。前瞻影子评价用**当次真实赛前数据**生成预测、冻结、等比赛结束后再评价。

### 13.2 模块分工

| 模块 | 职责 | 是否联网 |
| --- | --- | --- |
| `research/shadow.py` | 采集策略、模型冻结、账本、结果追加、评价 | **否** |
| `tools/nba_shadow_live.py` | 只读赛程与单场比分获取 | 是（默认关闭） |
| `research/cli.py` | `shadow-*` 子命令 | 通过上面的工具层 |

`research/` 不导入任何 HTTP 客户端，这条不变量由测试守护。

### 13.3 采集策略（冻结）

```text
capture_policy_id = pregame-t90-w15-lead30
window = [scheduled_start - 105min, scheduled_start - 30min]
batch_cadence = 15min
timezone = Asia/Shanghai
```

| 情形 | 状态 | 是否写预测 |
| --- | --- | --- |
| 窗口内 | `VALID_PREGAME_CAPTURE` | 是 |
| 早于窗口 | `OUTSIDE_CAPTURE_WINDOW_EARLY` | 否 |
| 进入 30 分钟缓冲或在开赛后 | `BLOCKED_TEMPORAL_INTEGRITY` | 否 |
| 提供方报延期/取消 | `POSTPONED` / `CANCELLED` | 否 |
| 无开赛时间 | `NOT_SCHEDULED` | 否 |

错过窗口只记录，**永不回填**。

### 13.4 账本

```text
var/research-shadow/shadow.sqlite3     # 与 data/ 和 reports/ 都分离
├── predictions      append-only，唯一键 (game_id, model_id, model_version, policy_id)
├── outcomes         append-only，按 result_version 递增
├── capture_attempts 每次尝试（含阻断与漏采）
└── ledger_events    冲突、结果修订等审计事件
```

`predictions` 与 `outcomes` 都带 `BEFORE UPDATE/DELETE` 触发器，直接 `RAISE(ABORT)`。

### 13.5 每条预测记录的关键字段

`capture_id`、`game_id`、`provider_game_id`、`season`、`home/away_team_id`、
`home_code/away_code`、`scheduled_start_at`、`capture_window_start`、
`prediction_cutoff_at`、`captured_at`、`prediction_generated_at`、
`model_id/model_version/model_code_sha/model_config_digest`、
`feature_schema_version/feature_digest/input_snapshot_digest/source_provenance_digest`、
`capture_policy_id/capture_policy_digest`、`elo_home/elo_away/elo_difference`、
`raw_home_win_probability`、`raw_away_win_probability`、`predicted_winner`、
`predicted_margin`、`production_probability_percent`（生产模型原始整数百分比）、
`calibration_method`（固定 `identity`）、`prediction_status`、`payload_json`。

### 13.6 命令行

```bash
python -m research.cli shadow-status   [--ledger PATH]
python -m research.cli shadow-audit    [--out reports/<dir>/audit.json]
python -m research.cli shadow-capture  --observations obs.json --features games.json \
                                       --captured-at 2026-12-05T22:25:00+08:00 [--dry-run]
python -m research.cli shadow-reconcile --results results.json --retrieved-at ...
python -m research.cli shadow-evaluate  [--out reports/<dir>/eval.json]
python -m research.cli shadow-export    --out reports/<dir>/export.json
```

真实采集需**同时**设置 `DSL_SHADOW_LIVE_CAPTURE=1` 并传 `--live --authorize-live-capture`，
否则返回 `DISABLED_NOT_AUTHORIZED` 且零网络请求。

### 13.7 评价门槛（冻结）

| 级别 | 条件 |
| --- | --- |
| 初步正式评价 | ≥300 场、≥40 个比赛日 |
| 更强时间稳定性 | ≥500 场、≥60 个比赛日、≥3 个时间窗口 |

未达标 → `INSUFFICIENT_PROSPECTIVE_EVIDENCE`。达标也不等于可晋升。

---

## 十四、自动化运营层

第十三节定义的是「一次采集」的契约；本节定义「无人值守地反复执行」需要额外满足的条件。

### 14.1 职责分层

| 层 | 模块 | 是否联网 | 可变状态 |
| --- | --- | --- | --- |
| 编排 | `research/ops.py` | 否 | `ops.sqlite3` |
| 网络 | `tools/nba_shadow_ops.py` | 是（默认关闭） | 无 |
| 调度 | `tools/nba_shadow_scheduler.py` | 否（只生成/执行 `schtasks`） | 无 |

`research/` 仍然不导入 HTTP 客户端；运营周期通过 `network.fetch(dates=..., authorize=...)`
端口拿数据，测试用假端口替换。

### 14.2 一次周期 = 一次请求 + 一次结果复用

赛程发现窗口取「北京昨天 → 未来 3 天」，**一次请求**同时满足两个目的：

1. 发现新赛程 / 改期 / 延期；
2. 吸收最近完赛结果（同一份载荷里已带比分）。

只有当缺口早于发现窗口时才追加按数据源比赛日的结果请求，每周期最多 2 次。

### 14.3 数据源日期语义

`dates[]` 按**美国东部比赛日**过滤，不是 UTC 日，也不是北京日。
落库用数据源自己的 `source_date`；缺失时才按 UTC-5 反推。
不带日期过滤的 `/v1/games` 会返回数百条 `datetime` 为 null 的旧赛事，必须拒绝。

### 14.4 增量历史与球队实力

```text
history_games
├── CERTIFIED_SEED   来自已认证研究数据集（1526 场），result_retrieved_at = 导入时刻
└── BALLDONTLIE_LIVE 运营期新完赛的真实结果，result_retrieved_at = 首次取得时刻
```

- 球队实力只消费 `result_retrieved_at < 预测截止` 的比赛（PIT 门禁）。
- 覆盖**全部**合法常规赛结果，不只覆盖「有影子预测」的比赛——否则漏采会让后续实力失真。
- 季后赛按 `postseason` 排除；字段缺失且比赛在 5–9 月时保守排除。
- 认证种子与线上结果冲突时**不覆盖**，写 `history_conflicts` 交人工裁决。

### 14.5 漏采三类归因

见 `docs/basketball-shadow-operations.md` 第 6 节。核心结论：
`capture_attempts` 计数器会在「整段窗口没跑过周期」时保持 0，
因此漏采必须由「赛程生命周期 × 预测记录 × 运行记录」独立推导。

### 14.6 授权分级

| 级别 | 内容 | 本阶段状态 |
| --- | --- | --- |
| G1 | 离线开发、测试、模拟运行 | 已完成 |
| G2 | 有界真实请求（赛程 + 结果 + 赛前预测） | 已执行 |
| G3 | 注册并启用长期系统任务 | **未授权**，仅完成计划生成与离线验证 |

`shadow-scheduler-install` 未带 `--authorize-scheduler-install` 时只返回计划。
