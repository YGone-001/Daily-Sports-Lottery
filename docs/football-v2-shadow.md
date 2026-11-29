# Football V2 影子候选（league-environment）契约与边界

> 状态：**EXPERIMENTAL — 不进生产**。生产足球模型仍是 `football-coldstart-1`，
> `config.MODEL_VERSIONS` 不变；生产路径不 import 本模块。

## 1. 动机（来自 V1 数学审计）

V1 审计（本机 `reports/phase6b/football-v1-mathematical-audit/`）确认：

- 平局概率在 113 场队列上只分布在 **0.26–0.30**（std 0.0076）——几乎不携带判别
  信息（draw AUC 0.4411、0/29 平局进入 argmax）；
- 期望进球被结构性压缩：λ_home std ≈ 0.13、λ_away std ≈ 0.11；
- Elo → 攻防评分斜率 0.15/400，且 1165/1168 队样本低于 5 场先验收缩阈值；
- 模型没有联赛进球环境项（base_rate = 1.35 为全局常数）；
- Dixon-Coles rho 只移动平局"水平"（0.24→0.29），AUC 对 rho 完全不敏感——
  调 rho 无法修复排序。

## 2. 候选设计（一件事，可解释，无自由参数）

`models/football_model_v2.py`：

1. **因果联赛环境先验**：对每个联赛维护"场均总进球"先验，只允许
   `settled_at < prediction_generated_at` 的**真实全场比分**进入；Laplace α=1
   向全局先验 2.7（= base_rate×2）收缩。两个常数都是文档化值，**不从队列拟合**。
2. **总量重校**：把 V1 预测时刻已持久化的 λ_home/λ_away **等比**缩放到先验总量
   （缩放因子有界 [0.5, 2.0]，防极端先验）。
3. **复用生产比分矩阵**：`models.poisson_model.score_matrix` + Dixon-Coles rho
   （不改数学）重推胜平负。

**纯模型边界**：不读赔率、不融合市场概率；市场信息属于另一候选家族（未实现）。
**点时特征边界**：攻防评分未持久化，本候选只使用评估行里已有的
λ/联赛/Elo/`settled_at`/比分——绝不从今天的 `team_strength.json` 重建历史输入。

### 2.1 因果完整性契约（强制，fail-closed）

- **时间**：一律解析为带时区 datetime 并归一 UTC 比较，绝不比较 ISO 字符串
  （不同偏移的字符串序 ≠ 时间序）；缺失/畸形/naive 一律拒绝，绝不编造偏移。
- **因果边界**：`settled_at < prediction_generated_at` 严格；恰在截点结算的不入先验。
- **可辩护时序**：被评分行必须 `prediction_generated_at < kickoff_at`；
  贡献者必须 `settled_at > kickoff_at`。
- **贡献者完整性**：物理赛事（北京开赛日 + 两队，顺序无关）至多贡献一次；
  目标自身物理事件（含孪生）绝不进入自己的先验；总进球只来自行自身不可变
  `final_score`（无调用方注入通道）；同物理事件比分冲突 → 全部拒绝（不任选）；
  缺有效比分的行可被评分但不贡献。
- **数值输入**：λ/先验必须有限正数（NaN/inf/≤0/非数值/bool 拒绝，绝不静默截断）；
  输出概率必须归一（0≤p≤1 且和为 1）。

### 2.2 单侧 λ 上限的等比保持局限（显式文档化）

缩放后单侧 λ 触到 [0.05, 6.0] 稳定性边界时，主客**等比关系不再保持**
（另一侧仍按比例缩放）。该局限按原样保留（不改变候选数学、不改 α/先验/
缩放上限），但每次输出显式携带 `ratio_preserved` 布尔与 `scaling_note`
（`RATIO_PRESERVED` / `PER_SIDE_CAP_BOUND_RATIO_ADJUSTED`），调用方与报告
绝不能默认比例未变。

## 3. 修正后的回溯走查结果（113 场，RETROSPECTIVE_WALK_FORWARD_RESEARCH）

> 单次重算政策：因果修正后**恰好重算一次**，不对结果调参。概率口径统一为
> 「按和归一化到 1」（canonical `validate_row` 约定）；指标、配对差与自助区间
> 共用同一合格队列与同一概率集。

| 指标 | V1（`football-coldstart-1`） | V2 shadow |
| --- | ---: | ---: |
| accuracy | 0.5398 | 0.5398 |
| multiclass Brier | 0.6331 | **0.6294** |
| LogLoss | 1.0500 | **1.0436** |
| macro ECE | 0.0677 | 0.0960 |
| draw AUC | 0.4411 | **0.5386** |
| argmax 平局数 | 0 | 2 |

配对差（确定性逐行 V1−V2）：Brier +0.0037、LogLoss +0.0064；配对自助
（canonical `paired_bootstrap`，2000 次）95% CI：Brier **[−0.0008, +0.0089]**、
LogLoss **[−0.0006, +0.0142]**——**均含 0，改进不显著**。

**既有报告差异的裁决**（Phase 6-C Workstream B；Phase 7-A 贡献者契约改为
as-of 语义后**单次复验**：全部指标与下表逐位一致——真实队列 113 独立物理
事件、0 冲突，契约修正未改变合格队列或结果）：

1. **draw AUC 0.4411 vs 0.4475**：存储百分比概率不总满足和=100
   （113 行中 16 行=99、22 行=101）。canonical `validate_row` 按和归一化
   → **0.4411**（权威值）；6-B 走查用裸 `/100` → 0.4475。本文件采用归一化口径。
2. **LogLoss 差 0.0059 vs 0.0064**：6-B 配对自助消费裸 `/100` 概率而展示指标
   用归一化概率。统一口径后**确定性配对差 = 展示指标差（+0.0064）**；
   自助只提供区间（MC 抽样），点差以确定性值为准。
3. **并列处理**：Mann-Whitney AUC、并列计 0.5（文档化）。
4. **配对队列一致性**：指标、基线、配对差、自助全部使用**同一** 113 行合格队列
   （脚本断言四者行数一致）。

泄漏守卫（修正后全部成立）：UTC 归一时间边界、逐联赛先验计数单调、
物理事件去重（本队列 113 Canonical = 113 独立物理事件，0 冲突——已知两对
足球重复 Canonical 各只有一支进入本队列）、自斥、零参数拟合。

## 4. 前瞻影子捕获（`tools.football_shadow_capture`，Phase 7-A 修正后契约）

- `capture`（默认拒绝，需 `--enable` 或环境变量
  `DSL_FOOTBALL_SHADOW_CAPTURE_ENABLED=true`）：对刷新物化的真实 V1 快照
  建立配对影子记录；证据截点 = V1 快照 `generated_at`（V1/V2 共享）。
- **逐目标真实时钟**：批内每个目标独立取钟；候选概率计算前校验；**提交
  工件前再次取钟复核开赛**（批处理中越过开赛 → 拒绝零落盘）；
  `actual_candidate_generated_at` 取真实时钟，**绝不倒填**；时序差异
  `capture_timing_discrepancy` 显式记录（绝不把后算冒充同步预测）。
- **快照身份完整核验**：精确 Canonical ID、精确快照 ID、模型版本、sport、
  竞赛身份、主客方向、快照自带开赛 vs 当前开赛、生成时刻、摘要、完整概率
  类别——任一失配拒绝；Canonical ID 相同不足以证明快照身份。
- **共享贡献者契约**：与走查共用 `validate_contributor_row` /
  `assemble_asof_contributors`（`prediction < kickoff < settled < 截点`；
  as-of 去重/冲突；贡献者评估行 id + 证据摘要留痕）。
- **拒绝门**：开赛未知、任一时钟已过开赛、V1 快照不严格早于开赛或生成于
  未来、λ/概率非法、身份歧义（Canonical 北京比赛日 + 同两队存在第二条
  Canonical 记录，含开赛未知的 500j 孪生）。
- **工件安全**：输出目录解析后进 `data/` 或触及受保护存储名一律拒绝；
  原子独占创建（临时文件 + fsync + `os.link`，崩溃安全）；同 ID 异内容
  拒绝覆盖；已捕获目标重复捕获返回显式 `ALREADY_CAPTURED`（保留原预测与
  原时间戳）；`repository_commit_sha` 与 `candidate_implementation_digest`
  分别记录；生效数学配置（含 Dixon-Coles 设置与 Python 版本）随工件捕获。
- **读取一致性**：捕获前要求刷新标记可读且无活动写者（缺标记/`IN_PROGRESS`
  → 拒绝）；记录 generation 与七库摘要，批后逐字节复核（不一致显式上报）。
- `evaluate`：按既有不可变评估行 + 结算行（**三向 ID 绑定**、主客方向一致、
  重算 `result_fingerprint` 双比对、结算时序、候选概率合法性）绑定 V1 与 V2；
  V1 快照摘要被改写即拒绝；赛果冲突拒绝；配对评估身份稳定
  （`sha256(shadow_prediction_id)`）——同一影子预测只允许一份已接受评估，
  指纹冲突 → `CONFLICTING_RESULT_NO_DUPLICATE_PAIR`；产物分类恒为
  `PAIRED_EXPERIMENTAL_EVALUATION`（绝不进入生产评估行/校准库）。
- 隔离验收（合成夹具 + 注入时钟）覆盖 17 项必需回归（含跨批开赛越过、
  快照身份失配、未来冲突不泄漏、研究/捕获一致性、原子不可变、一致性门）。
  **合成夹具不构成真实前瞻捕获**；真实捕获需
  `reports/phase7a/authorization/prospective-operating-plan.md` B 项授权。

## 5. 结论与晋升

- `FOOTBALL_V2_INCREMENTAL_VALUE = PRELIMINARY`：Brier/LogLoss 点估计略优但
  不显著；draw AUC 由 <0.5 转为 >0.5 值得继续观察；ECE 变差。
- **不晋升**：生产模型不变；前瞻对照必须满足
  `reports/phase6b/prospective-shadow-readiness/promotion-criteria.md` 的事前门。
- 本候选的意义在于**机制验证**：联赛环境先验是可因果化、可解释、零拟合的
  最小增量；若未来前瞻队列成立，它是第一个待测对象。
- 候选数学在完整性修正后**冻结**：后续改动只允许因果/数值契约修复，
  不得为改善历史分数调整 α、全局先验或缩放上限。

## 6. 测试

`tests/test_football_model_v2.py`（24 项）：因果性、UTC 偏移等价与混合时区
无泄漏、畸形/naive 时间拒绝、截点结算排除、赛后代预测拒绝、自斥、物理事件
去重与冲突 fail-closed、比分溯源（无注入通道）、非法数值输入拒绝、极端缩放
与触界比别注记、顺序无关、概率归一化、版本命名空间隔离。
`tests/test_football_shadow_capture.py`（11 项）：默认拒绝、赛前捕获合同字段、
幂等与不可变、赛后拒绝、开赛未知拒绝、身份歧义拒绝、`data/` 内输出拒绝、
完整生命周期（捕获 → 赛果 → 配对评估 → 幂等）、V1 摘要被改写拒绝、
赛果矛盾拒绝、摘要校验。
