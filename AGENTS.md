# 智能体协作规范 (AGENTS.md)

本文件规定在本仓库中工作的 AI 智能体**必须遵守**的硬性约束。
分工：`README.md` 说明项目怎么用，本文件说明**怎么改**。

> 优先级：本文件 > 智能体默认习惯。用户当次明确指令 > 本文件。

---

## 一、提交规范

### 1.1 提交信息有且只有一句话

- 使用 `git commit -m "<单行>"`，提交信息**只有一行**。
- **不写** body：不写分段说明、变更清单、要点列表、动机段落、测试统计、验收矩阵。
- 变更细节写在**给用户的回复**或 `docs/` 文档中，不要塞进 commit message。
- 用户直接给出提交信息原文时，**逐字照用**，不自行扩写、不加前缀或后缀。
- 推荐格式：`<type>(<scope>): <一句话说明>`，小写祈使句，结尾不加句号。

```text
✅ fix(tools): drop machine-specific path assumptions from staging path guard
✅ feat(staging): support manifest-bound canonical snapshot adaptation
❌ fix(tools): harden path guard

   Phase 1-A correction only. No change to the Canonical identity model, ...
   * The hardcoded roots are renamed LEGACY_* ...
   * Containment is now tri-state ...
```

### 1.2 提交信息禁止出现阶段 / 分期字眼

提交信息中**不得**出现任何与「阶段、分期、批次」相关的字样，包括但不限于：

| 禁止形式 | 示例 |
| --- | --- |
| `phase` + 任意标识 | `phase1`、`phase1a`、`phase_2`、`phase 2` |
| `Phase` / `PHASE` 等大小写变体 | `Phase1`、`Phase 2`、`PHASE1`、`PhAsE1` |
| `stage` 系列 | `Stage1`、`Stage 2`、`stage1`、`STAGE2` |
| `P` / `p` + 数字系列 | `P0`、`P1`、`P2`、`P2-1`、`p1` |
| 中文分期词 | `第一阶段`、`阶段一`、`第二期`、`第一批` |
| 以上形式的任意分隔符组合 | `Phase 1-A`、`Phase-1A`、`phase.1`、`stage_2`、`P2/1` |

判定规则：**大小写不敏感**；分隔符空格、`-`、`_`、`.`、`/`、`:` 一律等价。等价正则（可直接使用）：

```regex
(?i)(?:^|[^A-Za-z0-9])(?:phase|stage)[A-Za-z0-9]*(?:$|[^A-Za-z0-9])|(?:^|[^A-Za-z0-9])p[0-9]+(?:$|[^A-Za-z0-9])|第[0-9一二三四五六七八九十百]+(?:阶段|期|批次|批|轮|步)|阶段|分期|批次
```

自检命令（命中即违规，输出为空表示通过）：

```bash
git log --format=%s | grep -nEi '(^|[^A-Za-z0-9])(phase|stage)[A-Za-z0-9]*([^A-Za-z0-9]|$)|(^|[^A-Za-z0-9])p[0-9]+([^A-Za-z0-9]|$)|第[0-9一二三四五六七八九十百]+(阶段|期|批次|批|轮|步)|阶段|分期|批次'
```

- 规则同时作用于标题行与正文；由于 1.1 已禁止正文，等价于**提交信息中完全不得出现**。
- 该判定**从严执行**，以下两类**故意**从宽命中，属于预期行为而非误报，请改写措辞：
  - 裸词 `stage` / `phase` 也命中（`fix: rewrite graph stage machine`
    → 改写为 `fix: rewrite graph state machine`）。
  - `P` + 数字一律视为分期字眼，即使本意是 `p95`、`p99` 之类的技术缩写，
    也应改写（例如 `95th percentile`）。
- 需要表达「这是第 N 批改造」时，改用**功能性描述**：

```text
✅ fix(tools): harden protected-path portability
❌ fix(tools): Phase 1-A portability hardening
```

### 1.3 其他提交约束

- 作者与提交者：`YGone <56142733+YGone-001@users.noreply.github.com>`。
  提交前核对 `git config --local --get user.email`。
- 开发分支为 `develop`；`main` 保留，**不要**自动合并。
- 默认**前向提交**，不改写历史（不 amend / rebase / squash / force-push）；
  仅当用户明确要求时，才允许 `reset --soft` 重写后重新提交。
- 推送后确认 `origin/develop` 等于本地 HEAD。

---

## 二、内容规范

- 说明性、解释性内容写在**给用户的回复**或 `docs/` 文档中，**不写进提交信息**。
- 文档风格与 `README.md` 对齐：中文正文、`##` 分章、表格做对照、`**粗体**` 强调硬约束、
  `>` 引用块放提示、代码块标注语言。
- 不得修改 `data/*.json` 中的生产数据，不得执行生产修复 `apply` / `recover`。
- 六个非 Canonical 存储必须**字节不变**：`team_strength.json`、`calibrated.json`、
  `prediction_snapshots.json`、`odds_snapshots.json`、`settlements.json`、`evaluation_rows.json`。

---

## 三、项目约束（红线）

- `data/daily_matches.json` 的 Canonical 集合**必须 id 唯一**，
  不得放宽 `utils/scraper.py` 的 fail-closed 守卫。
- 不得削弱 `tools/staging_canonical_repair.py` 的受保护路径限制，
  不得新增 `--allow-production` 之类旁路开关。
- 生产修复必须经 Ed25519 签名授权；不得在仓库或应用工作区内生成、保存生产签名私钥。
- 不得改动足球 / 篮球模型数学、Temporal Evaluation 公式与 Canonical 身份判定语义。

---

## 四、身份语义与冲突口径

### 4.1 稳定性作用域 ≠ 唯一源事件身份

| 概念 | 取值 | 语义 |
| --- | --- | --- |
| 稳定性作用域（`SourceIdentityScope` / `stability_scope`） | adapter × sport × event_date × provider_namespace × raw_identifier_type | 一个源**域**；同一天、同命名空间下的**多场不同比赛共享它** |
| 源事件身份键（`strong_number_identity_key`） | adapter × sport × event_date × `derived_source_id` | 标识**具体的那一个源事件**声明 |

> 冲突结论必须绑定到「**源事件身份**」，不能绑定到「域」。
> 同一域内的独立比赛各自拥有不同编号，**不构成**身份互斥。

### 4.2 强编号冲突必须按源事件身份判定

`utils/source_identity.detect_strong_number_conflict` 的分组契约：

- 分组键**必须**是 `strong_number_identity_key()`（含 `derived_source_id`）；
- **不得**退回 `stability_scope.as_key()`：它描述域，会把独立比赛误判为互斥（真实数据上
  曾产生 100% 假告警）；
- **不得**把 `raw_identifier_type` 纳入分组：它取决于「id 尾段是否恰等于竞彩编号」这一观测
  形态，纳入后会**漏检**同一源 ID 的真实矛盾；
- **不得**只按 `competition_number_normalized` 分组：目标是「一个源身份是否自相矛盾」，
  不是「哪些比赛共用编号」；
- 缺少 `derived_source_id` 时返回 `None`，**绝不**为缺失的源身份补全或升级证据。

### 4.3 真实的身份矛盾必须 fail closed

- 同一条派生源 ID 在同一作用域内声明两个及以上互斥强编号 → `STRONG_NUMBER_CONFLICT`，
  严重度保持 `REJECT`。
- **不得**为了让告警消失而把 `REJECT` 降级为 `AMBIGUOUS`，也不得整体屏蔽该类别。
- 跨运动共享命名空间、行位置复用、Canonical 归属冲突三类检测**彼此独立**，
  修正强编号分组时不得改变它们的语义。

### 4.4 真实数据只读，结论不得外推

- 不得自动合并重复 Canonical 归属、不得自动批准歧义对、不得改写 `calibrated.json`、
  不得修改结算/评估引用、不得引入自动队名别名策略。
- 无独立人工复核标签时，**不得**声称精度 / 召回提升。
- 真实数据结论只在**本机真实数据**上成立；CI 无该私有数据集时，只能报告合成测试结果，
  不得用合成结果冒充真实数据验收。

### 4.5 候选证据 ≠ 人工评审结论

- 重复候选的分类（`HIGH_EVIDENCE_DUPLICATE_CANDIDATE` / `AMBIGUOUS_NAME_CANDIDATE` /
  `INSUFFICIENT_SOURCE_IDENTITY` / `NEGATIVE_CONTROL_CANDIDATE`）是**诊断标签**，
  永远不是裁决。未记录人工决定时，状态保持 `UNREVIEWED`。
- 评审记录的 `label_provenance` **必须**是 `HUMAN_REVIEWED`；`AUTOMATED` /
  `MODEL_GENERATED` / `DERIVED` / `PROXY` 一律拒绝（`AUTOMATED_LABEL_REJECTED`）。
- 评审记录必须绑定 `dataset_fingerprint` + `candidate_fingerprint` + `canonical_ids`；
  任一不匹配即拒绝（`DATASET_FINGERPRINT_MISMATCH` / `STALE_CANDIDATE_FINGERPRINT` /
  `CANONICAL_IDS_MISMATCH`），不得重新解释。
- 同一候选的**矛盾决定**必须拒绝（`CONFLICTING_LABEL`），不得按"最新一条"取胜。
- 评审文件不得携带生产授权或变更语义字段（`approved` / `signature` / `apply` /
  `merge` / `delete` / `surviving_canonical_id` 等），命中即拒。
- 自述的 reviewer 只是**审计元数据**，**不**等同 Ed25519 所有者批准，
  **不**替代既有签名治理。

### 4.6 Canonical 归并对账只允许预览

- `tools/real_sports_duplicate_review.preview` 只做**影响分析**：不得选择存活 Canonical ID
  （禁止按字典序、源层级或"缺编号"来选），不得删除较弱记录、不得生成可执行修复清单。
- 预览输出必须显式声明 `executable=false`、`apply_available=false`、
  `production_write_authorization=false`、`surviving_canonical_id=null`。
- 缺少强编号的身份**不得**单独确立 Canonical 归属；派生 provider 后缀不得升级为已验证身份；
  截断队名不得单独作为同一赛事证据。
- 历史 `snapshot_id` / `settlement_id` / `evaluation_id` **不可变**：
  对未来归并的影响只做说明，绝不重写既有快照、结算或评估标识符。

### 4.7 篮球赛程、在售市场与盘口合并

- **NBA 赛程 ≠ 竞彩在售**：一场比赛可以已排期但没有被竞彩篮球市场收录。
  没有可用盘口的赛事**不得**被升级进 `market_tracked` 集合，也**不得**凭空补赔率。
- **市场准入契约**（`utils.scraper._admit_market_candidates`）：
  已跟踪事件即使本轮无盘口也保持生命周期连续；**首次出现**的新候选必须满足
  `has_usable_market_odds()` 才准入，并打上 `market_tracked = true`。
  不得为"让比赛显示出来"而放宽该判定。
- **盘口合并优先级**（`utils.scraper._attach_odds`）：同一事件的所有玩法行
  （篮球 `sf` 胜负 + `dxf` 大小分；足球 `spf` + `nspf`）都要被消费；
  合并口径是**已有值优先、只补缺失键**，绝不覆盖既有有效价格。
  不得因为"已有任意盘口"就跳过独立匹配到的另一类市场。
- **源诊断契约**（`utils.fetcher_500`）：`live_basketball` / `jclq_sf` / `jclq_dxf`
  必须分别报告 `status`（`unavailable` / `empty` / `ok`）、`rows`、`nba_rows`、
  `valid_market_rows`、`parser_errors`、`last_success_at`、`last_nba_success_at`。
  `refresh()` 的单一成功标志**不**构成数据可用性证据；命中缓存**不得**刷新
  `checked_at`，避免把旧结果伪装成刚成功。
- **运动感知日期**：`/api/dates` 提供 `dates_by_sport`；前端选择「篮球」后**不得**
  停留在该运动没有比赛的日期上，否则会把"当日无篮球"误报成"没有比赛"。
  已存储但当前日期不可见（`STORED_BUT_NOT_DISPLAYED`）必须与"数据缺失"区分开。
- **红线不变**：`same_event()` 语义、Canonical ID 唯一、Phase 2-T 强编号作用域、
  缺编号 fail-closed、归属冲突拒绝、历史快照与结算不可改写、生产映射未启用。

### 4.8 运营验收：部署版本、只读口径与真实刷新授权

- **部署版本 ≠ 提交版本**：CI 通过**不**证明运行实例已使用修复代码。
  运营验收必须独立确认：后端加载的模块路径与函数签名、前端 `dist` 产物哈希
  与 `index.html` 引用的 bundle；不得仅凭仓库 HEAD 宣称部署生效。
- **只读运营验收**：默认模式是 `READ_ONLY`。验收只允许 GET 读取端点
  （`/api/dates`、`/api/matches`、`/api/status`）与纯函数调用；
  不得为了"让数据对上"而调用 `scraper.refresh()`。
- **覆盖重叠必须用身份判定**：`live_basketball` / `jclq_sf` / `jclq_dxf` 与已存储记录的重叠
  只能按 `same_event()` 的源事件身份计算；**不得**用联赛名计数、队名相似或"同一天"推断重叠。
  竞彩编号存在两种书写形态（展示式 `周六308` 与编码式 `6308`），**不得**在未获治理批准时
  自行改写编号或规范化规则。
- **赔率有效性与合并**：合并时「已有有效值优先」；**已有非法值**（`0`、`1.0`、`NaN`、`inf`、
  非数值字符串、非法盘口线）**不得**被当作有效市场覆盖，可被独立验证过的有效值替换。
  新值本身非法时不得写入；不得为了"统一格式"覆盖有效价格，也不得凭空补齐赔率。
- **历史状态三分**：`STORED_STATUS`（落盘事实）、`DERIVED_DISPLAY_STATUS`（按时间推导）、
  `SOURCE_CONFIRMED_FINAL_STATUS`（源给出赛果）必须区分。
  派生状态**不得**产生结算、**不得**改写落盘事实；结算只接受带真实赛果的完赛记录。
- **真实刷新需显式授权**：未获操作者明确批准时，不得对真实数据执行刷新；
  未执行的验收项必须记为 `NOT_EXECUTED_AUTHORIZATION_REQUIRED`，
  **不得**把"没有批准"写成"验证通过"。
- **读取端点按设计的物化**：`/api/matches` 会物化赛前预测快照、球队库会按需加载；
  这两项属于既有设计，但 Canonical / 赔率历史 / 结算 / 评估存储**绝不**由读取路径改写。

---

### 4.9 跨源身份差异：候选证据 ≠ Canonical 身份

- **Canonical 身份 vs 候选证据**：`same_event()` 仍是唯一的运行时判等方式；
  `utils/basketball_identity_evidence` 只产出**候选级**证据（`CANDIDATE_SAME_EVENT` /
  `CANDIDATE_DIFFERENT_EVENT` / `AMBIGUOUS` / `INSUFFICIENT_EVIDENCE` /
  `CONTRADICTORY_EVIDENCE`），且 `authoritative` / `is_approval` /
  `authorizes_odds_merge` / `authorizes_event_admission` **恒为 False**。
  候选结论**不得**被当作 Canonical 归属决定。
- **编号书写形态只是假设**：展示式 `周六308` 与编码式 `6308` 的对应关系来自
  **观测一致性**，不是 provider 契约。解释函数必须同时给出方法、支持证据、矛盾证据与
  置信分类；证据不足时返回非权威结果。**不得**对四位数字统一剥离首位数字，
  也**不得**在运行时路径改写 `normalize_competition_number()`。
- **原始编号必须保留**：任何解释都要保留 provider 实际写下的原始字符串，
  禁止用解释结果覆盖 `jczq_no` / `matchnum` / `round` 或 Canonical ID 中的编号段。
- **主客方向未决**：两源主客顺序相反时只报告 `REVERSED_HOME_AWAY`，
  **不得**自动交换主客队、**不得**交换 `home_win` / `away_win`、**不得**跨未决方向
  合并大小分与胜负盘。反向本身**不构成**同一事件的证据。
- **禁止自动归并**：候选可以计数、可以排队、可以预览，但**不得**自动选择存活
  Canonical ID、**不得**删除较弱记录、**不得**生成可执行修复清单。
- **既有评审工作流兼容**：差异候选人沿用既有 `candidate_id` / `candidate_fingerprint` /
  `dataset_fingerprint` / `canonical_ids` 绑定与 `label_provenance = HUMAN_REVIEWED` 校验；
  自动化诊断**不得**写入人工决定，评审文件里**不得**出现生产授权或变更语义字段。
- **历史引用不可改写**：`prediction_snapshots` / `odds_snapshots` / `settlements` /
  `evaluation_rows` 的既有标识符只做**只读计数**，任何预览都不得改写它们指向的
  Canonical ID。
- **真实数据验收边界**：无人工复核标签时，候选数与分类数是**诊断统计**，
  不得称为"已确认重复"；本机真实数据结论不得外推到 CI 或其它环境。
  真实数据缺失时只报 `NOT_AVAILABLE`，不得编造候选数量。
- **本机报告**：审计产物写入 `reports/`（本机 Git 元数据排除）或仓库外的临时目录，
  **不得**写入 `data/`、不得提交、不得推送。
- **CI 顺序不变**：本地回归 → 前向单行提交 → 推送 → 定位**最终 SHA** 的 workflow →
  等待终态 → 核对四个 job → 才写最终报告。

---

### 4.10 NBA 复核工作台：离线、可复核、不可执行

- **工作台用法**：`tools/nba_human_review_workbench` 提供 `prepare` / `show` / `validate` /
  `summary`。`prepare` 产出优先队列、每候选 15 问卷宗、空白评审模板、独立主客证据模板与
  使用说明；全部产物写入 `reports/` 或仓库外的操作者目录，**不得**写入 `data/`。
- **候选优先级不是批准等级**：`P0`（编号/队名矛盾）→ `P1`（精确反向 + 编号对应）→
  `P2`（队名变体/音译）→ `P3`（其他），只决定复核顺序，**不得**被读作置信度，更不得
  自动转成任何决定。
- **独立主客证据**：操作者以外部队列/技术统计/文档补录证据，条目必须带
  `reference_identifier` / `publisher` / `source_reference` / `retrieved_at` /
  `actual_event_date` / `away_team` / `home_team` / `checked_by` / `verification_status`。
  只有 `SOURCE_REFERENCE_REVIEWED` 且日期与队对匹配的条目才能支持方向；URL 的存在
  **不是**内容已核验的证明；工作台**不**联网抓取；自动化/模型字段一律拒绝。
- **人工决定 provenance**：评审记录沿用既有 schema，`label_provenance` 必须是
  `HUMAN_REVIEWED`；`AUTOMATED` / `MODEL_GENERATED` / `DERIVED` / `PROXY` 一律拒绝。
  同一候选的矛盾决定**不得**按"最新一条"取胜。人工决定是**复核证据**，
  **不是**签名治理授权。
- **评审文件校验**：`validate` 复用既有校验器，拒绝未知候选、过期数据集/候选指纹、
  Canonical ID 不一致、缺失绑定与携带 `approved` / `signature` / `merge` /
  `surviving_canonical_id` 等生产语义字段的记录。
- **去重历史引用**：逐对计数会重复统计同一历史记录；受影响记录数必须以**去重**计数为准，
  且 `prediction_snapshots` / `odds_snapshots` / `settlements` / `evaluation_rows`
  的既有标识符**不可改写**。
- **候选权威标志不变式**：`CrossSourceCandidateEvidence` 与
  `LotteryNumberInterpretation` 的 `authoritative` / `authorizes_odds_merge` /
  `authorizes_event_admission` 是 `init=False` 常量字段，构造与
  `dataclasses.replace()` 都**不能**把它们置为 `True`，序列化恒为 `false`。
- **禁止自动归并、禁止交换赔率**：工作台不选存活 Canonical ID、不删除记录、不生成修复
  清单、不交换主客队与 `home_win`/`away_win`。
- **保护数据完整**：七个受保护存储在每次运行前后必须字节不变。
- **CI 先于最终报告**、**`reports/` 本地排除**：与本文件其余章节一致，不得例外。

---

### 4.11 源侧匹配 vs 跨源同一性（工作台校正）

- **匹配必须按 provider 侧分别进行**：外部记录只与**某一侧**队对一致时状态为
  `SOURCE_SIDE_MATCHED`，**不得**直接升级为 `ORIENTATION_INDEPENDENTLY_SUPPORTED`。
  旧实现把外部两队与两源四名并集比较，会把合法的单侧记录误判为 mismatch；该缺陷已修正。
- **跨源同一性必须显式**：`cross_source_identity` 默认
  `CROSS_SOURCE_IDENTITY_UNVERIFIED`；只有覆盖**全部 provider 侧**、无未决矛盾、
  主队声明一致、fixture 标识不冲突时才变为已核验。
- **别名只能由人工证明**：队名拼写差异需操作者另填
  `team_name_correspondence`（`provider_team` / `source_team` /
  `verification_status`），`SOURCE_REFERENCE_SUPPLIED` 状态**不构成**等价证据，
  任何从拼写推断别名的自动化都不得新增。
- **矛盾引用阻断结论**：`contradictory_references` 非空、多个已核验条目主队不一致、
  或 fixture 标识互相竞争时，状态必须是 `ORIENTATION_CONTRADICTED`，
  不得为了得到正向结论而丢弃冲突来源。
- **证据状态只能由人工升级**：模板默认 `SOURCE_REFERENCE_SUPPLIED` 且 `checked_by`
  为空；只有人工真正打开并阅读来源后才能改为 `SOURCE_REFERENCE_REVIEWED`。
  模板不得预填虚构 reviewer。
- **校验退出语义**：`SUCCESS = 0`、`REVIEW_REJECTED = 4`、`EVIDENCE_REJECTED = 5`、
  `MULTIPLE_REJECTIONS = 6`；证据被拒**不得**返回成功。输出必须分别暴露
  `review_rejected_count` / `evidence_rejected_count` / `total_rejected_count`。
- **首批证据试点**：`pilot` 子命令只在离线生成证据包；未联网时一律记
  `EXTERNAL_EVIDENCE_NOT_RETRIEVED`，**不得**编造 URL、fixture 标识或人工复核。
- 其余约束（禁止自动归并、禁止交换主客与赔率、历史标识符不可改写、七存储完整、
  `reports/` 本地排除、CI 先于最终报告）与 §4.9 / §4.10 一致，不得放宽。

---

### 4.12 真实 NBA 外部证据获取与人工评审准入

- **源发现 vs 人工评审**：网络检索与外部数据源获取仅产出参考证据，**绝不自动产生** `HUMAN_REVIEWED` 溯源；自动化下载与解析外部数据不构成人工核验，不得据此自动将状态升级为已核验。
- **独立 NBA 赛事实别码**：外部赛事实别码（如 NBA 官方 `0022600153` 或独立技术统计归档 `202610260DEN`）作为独立主客观佐证留存，**不得**用于改写既有 Canonical ID，亦**不得**直接触发 Canonical 合并。
- **原始时间戳与时区完整性**：外部事实证据必须完整保留原始比赛日期、本地开球时间与时区（如北美中部夏令时 CDT、山地夏令时 MDT、东部夏令时 EDT），并显式记录 UTC 与北京时间转换（UTC+8）。不得用转换后的日期覆盖源记录的原始时间字段。
- **`SOURCE_REFERENCE_SUPPLIED` 语义**：未核验的外部参考记录初始状态必须为 `SOURCE_REFERENCE_SUPPLIED`；该状态下 `checked_by` **允许留空**，记录保持未决，**不得**支持主客方向核验，**不得**建立跨源同一性，**不得**授权任何修复或归并。
- **`SOURCE_REFERENCE_REVIEWED` 硬性准入**：只有真实操作者阅读并核验外部事实源后，方可将状态置为 `SOURCE_REFERENCE_REVIEWED`；此时 `checked_by` **必填且必须归属于真实操作者**（严禁填入 `model`/`bot`/`auto`/`automated` 等虚构标识），同时必须包含非空独立源引用（URL/文档）、检索时间戳与事实摘录。
- **证据矛盾与主客反向阻断**：两源主客相反时（如 `500lq` 客队在前与 `500j` 主队在前），必须独立比对真实场地与官方主队，未决前**严禁自动交换主客或赔率**；若外部证据存在冲突引用或相互竞争的赛事实别码，状态必须保持 `ORIENTATION_CONTRADICTED`。
- **评审决定权限边界**：人工操作者录入的决定仅作为**复核证据**（Review Evidence），**绝不**等同生产修复授权，**绝不**替代 Ed25519 签名治理；未获操作者参与时保持 `UNREVIEWED` 并报告 `OPERATOR_REVIEW_REQUIRED`，严禁伪造人工决定。
- **工件本机隔离与七存储保护**：所有外部事实证据、对比矩阵与操作者卷宗仅保存在 Git 排除的本地 `reports/` 目录；七个受保护存储（`daily_matches.json` 等）在运行前后必须**字节不变**。
- **四类标识符必须分开陈述**：`NBA_OFFICIAL_GAME_ID`（如 `0022600153`，属于 NBA.com）、`THIRD_PARTY_ARCHIVE_ID`（如 Basketball-Reference 的 `202610260DEN`）、`LOTTERY_SOURCE_MATCH_NUMBER`（如 `6316` / `周六316`）与 `PROJECT_CANONICAL_ID`（如 `500j-…` / `500lq-…`）**不得**混用字段或互相代称；**严禁**把第三方归档 ID 写成 `official_fixture_id`，**严禁**编造 `00226-DEN-GSW` 这类无来源支持的「近似官方」编号。
- **数据集指纹变化即使既有候选失效**：`dataset_fingerprint` 一旦变化（真实同步、修复、剔除等），此前记录的 `candidate_id` 与 `candidate_fingerprint` 全部视为 `STALE_CANDIDATE_FINGERPRINT`；**不得**沿用旧指纹出具评审记录。证据可按**同一对 Canonical ID** 重新绑定，但必须在记录中保留原证据编号、原始标识符与重新绑定依据。
- **未打开原始来源不得升级证据**：操作者只以其它渠道（如虎扑、赛程聚合页）对照时间时，外部证据保持 `SOURCE_REFERENCE_SUPPLIED`、`checked_by` 留空；人工**决定**（`HUMAN_REVIEWED`）可与未核验证据并存，但**不得**据此声明来源已核验或建立跨源同一性。
- **评审记录必须绑定当前身份**：每条记录都必须携带当前 `dataset_fingerprint`、`candidate_fingerprint`、`canonical_ids`、真实 `reviewer`、`decided_at` 与 `evidence_reference`；矛盾评估写入 `notes`。记录中**不得**出现 `approved` / `signature` / `merge` / `surviving_canonical_id` 等生产语义字段。

### 4.13 彩票编号比赛日语义与提供方显示顺序

#### 4.13.1 七个互不等价的时间概念

| 概念 | 语义 | 本仓库取值 / 状态 |
| --- | --- | --- |
| `LOTTERY_MATCH_LIST_GROUP_DATE` | 编号所属的**上市分组日**（第三方赛程页的分组表头） | 由编号星期 token 间接体现 |
| `LOTTERY_MATCH_LIST_GROUP_WINDOW` | 该分组的**展示窗口**（北京时间 11:30 至次日 11:30） | 第三方分组约定，**非**官方契约 |
| `LOTTERY_NUMBER_WEEKDAY` | 编号中的星期 token（展示式 `周六`，编码式首位 `6`） | provider 原始写法，**不可改写** |
| `OFFICIAL_TICKET_SALES_HOURS` | 官方售票时段 | 已核验，见 §4.13.2 |
| `ACTUAL_MATCH_KICKOFF` | 真实开赛时刻（北京时间） | 源记录 `time` / `kickoff_at` |
| `NBA_US_LOCAL_GAME_DATE` | NBA 官方赛程的**当地**比赛日 | 官方页面标注的比赛日期 |
| `NBA_BEIJING_GAME_DATE` | 同一场比赛的**北京**日期（通常为当地日 +1） | 必须显式换算，不得与上者混用 |

> 这七者**不得**互相代称。编号星期既不是开赛日，也不是美方当地日期，更不是售票时段。

#### 4.13.2 上市分组窗口 ≠ 官方售票时段

官方参考：<https://m.sporttery.cn/bzzx/20210207/3143831.html?gid=1>（竞彩网「竞彩销售时间」）。

| 星期 | 开售 | 停售 |
| --- | --- | --- |
| 周一至周五 | 11:00 | 22:00 |
| 周六、周日 | 11:00 | 23:00 |

- 竞彩足球与竞彩篮球**时段相同**；页面明确提示「根据需要进行或有略微调整，具体请留意竞彩网公告」。
- 第三方赛程页把「11:30 至次日 11:30」这一区间呈现为**比赛列表分组**；它**不是**官方售票时段，
  **不得**表述为官方售票契约或官方赛制契约。
- 两类边界**不可互相反推**：本机观测到的分组边界严格晚于 11:00（11:00 北京开赛仍归前一日分组），
  而官方开售恰为 11:00，因此「分组窗口 = 售票时段」在实践中直接不成立。

#### 4.13.3 本机真实数据可复现的观测

对展示式编号（`周Xnnn`）逐条比对「token 星期 − 北京日期星期」（mod 7）。
下表实测于 `dataset_fingerprint = f030be64…0d7`（311 条赛事、40 条展示式编号）：

| 差值 | 条数 | 北京开赛时刻范围 |
| --- | --- | --- |
| `6`（token = 前一日） | 29 | 00:00 – 11:30 |
| `0`（token = 当日） | 11 | 14:00 – 23:00 |
| 其他 | 0 | — |

- NBA 子集 15/15 全部为差值 `6`。
- 判别量是**北京开赛时刻**而非联赛：跨零点至上午开赛归前一日分组，下午至夜间开赛归当日分组。
- 该数据把边界约束在 **(11:30, 14:00]** 区间内：11:30 开赛仍归前一日分组，
  而 14:00 开赛已归当日分组。这与「D-1 11:30 → D 11:30（末端含）」的窗口描述相容，
  但**不足以**证明端点恰好取 `11:30`。引用 `11:30` 必须同时声明这是未钉死的假设值。
- 条数随数据集变化；任何引用都必须绑定当时的数据集指纹并重新测量。

#### 4.13.4 证据等级保持 PARTIAL

- 上述语义来自**第三方归档分组表头 + 本机观测**，**不是**官方 provider schema 契约。
- 取得官方编号规则文本前，`LOTTERY_MATCH_LIST_GROUP_WINDOW` 与
  `MARKET_HOME_WIN_SEMANTICS` 均为 `PARTIAL`，**不得**声称已验证。
- 历史实测数字（曾记录的 77 条 / NBA 31/31）**不得**硬编码复用；
  每次必须按当前数据集重新测量，数据集变更即失效。

#### 4.13.5 星期差不是同一性矛盾，但不得整体屏蔽冲突

- 编号星期与北京日期不一致时分类为 `DATE_SEMANTIC_MISMATCH`，
  **不得**据此判定 `DIFFERENT_EVENT`，**不得**单独生成同一性矛盾告警。
- 但该豁免**只覆盖星期差本身**：真实的队名矛盾、主客反向未决、fixture 标识竞争、
  强编号自相矛盾等冲突仍然**必须 fail closed**，不得以「日期语义不同」为由整体抑制。
- 参考实例：官方 NBA 页面标注 `2026-10-31`（当地周六），对应北京开赛 `2026-11-01`（周日）；
  编号 token `周六` 与当地日一致、与北京日相差 1。**该例无法区分**
  「token 跟随当地日」与「token 跟随上市分组日」，两种假设在此例上给出同一结果，
  因此**不构成**任一假设的判别证据。

#### 4.13.6 提供方显示顺序与胜负盘方向（实测）

- `500j` 的 `home` / `away` 按 provider 语义对应场地主客（该语义**未获官方书面确认**）；
  `500lq` 的 `home` 字段是**显示第一位**。两者不得互相当作场地真值。
- **主客显示顺序反转：8/8 对成立。** 在 `captured_at` 完全相同的 8 组快照中，
  `500j` 与 `500lq` 的 `home` / `away` **全部互换**，无一例外。
- **价格精确镜像：仅 3/8 对成立。** 只有下列三组两侧价格完全互为镜像：

| 赛事 | `500j` home / away | `500j` home_win / away_win | `500lq` home / away | `500lq` home_win / away_win |
| --- | --- | --- | --- | --- |
| `2026-10-28` 2307 / 周二307 | 纽约尼克斯 / 底特律活塞 | `1.40` / `2.15` | 底特律活塞 / 纽约尼克斯 | `2.15` / `1.40` |
| `2026-10-28` 2309 / 周二309 | 洛杉矶湖人 / 波特兰开拓者 | `1.52` / `1.92` | 波特兰开拓者 / 洛杉矶湖人 | `1.92` / `1.52` |
| `2026-11-05` 3316 / 周三316 | 洛杉矶快船 / 迈阿密热火 | `2.78` / `1.22` | 迈阿密热火 / 洛杉矶快船 | `1.22` / `2.78` |

- 其余 5 组虽 `captured_at` 相同，两侧价格却**不相等**（例如 `1.40/2.15` vs `2.09/1.43`）。
  因此：**相同 `captured_at` 不保证两侧是同一个报价**，不得据同一时间戳就断言两侧价格可互换。
- 可确定的结论：**`500j.home_win` 与 `500lq.home_win` 指向相反的两支球队**
  （依据是 8/8 的队名互换，不是价格相等），字段同名**不**等于同一支球队。
  任何按字段名对齐的合并都是错的。
- 仍**未**确定：`500lq` 显示第一位是否等于真实场地客队。缺少独立场地证据时
  `ACTUAL_HOME_TEAM_WIN_PRICE` / `ACTUAL_AWAY_TEAM_WIN_PRICE` 不可断言，
  `MARKET_HOME_WIN_SEMANTICS` 保持 `PARTIAL`。
- 样本 8 对全部来自篮球、且仅覆盖两个 provider，**不得**外推为全量 provider 契约。

#### 4.13.7 队名对应只能由人工证明

- 中文队名的书写差异（`休斯敦火箭` / `休斯顿火箭`，`俄克拉荷马城雷霆` / `俄克拉荷马雷霆`）
  **不得**由拼写相似度推断为同一球队。
- 等价关系只能通过操作者填写的 `team_name_correspondence`
  （`provider_team` / `source_team` / `verification_status`）建立，
  且仅 `SOURCE_REFERENCE_REVIEWED` 条目可用于符号换算。
- 该对应关系是**复核证据**，**不**构成生产归并授权，**不**替代 Ed25519 签名治理。

#### 4.13.8 禁止动作

- 不得交换 `home_win` / `away_win`，不得改写主客字段，不得据此自动归并 Canonical 记录；
- 不得自动剥离或纠正星期 token，不得在运行时路径修改 `normalize_competition_number()`；
- 不得用解释结果覆盖 `jczq_no` / `matchnum` / `round` 或 Canonical ID 中的编号段。

---

### 4.14 刷新写入者所有权与跨文件一致性

- **互斥权威只有一个**：`utils.concurrency.acquire_refresh_lock()` 持有的
  `<DATA_DIR>/.refresh.lock` OS 字节锁。`active_writer()` 与 `RefreshBusyError.owner`
  只是**建议性**元数据，**绝不**用来判断锁是否空闲。
- **第二个实例不得静默**：被拒时必须显式记录持有者
  （`pid` / `host` / `action` / `started_at`）；被拒实例**不得**写入任何受保护存储。
- **代标记**：`utils.refresh_state` 在**持锁期间**写 `<DATA_DIR>/.refresh_state.json`
  （`IN_PROGRESS` / `COMPLETED` / `FAILED` + `generation` + 结束时七库摘要）。
  不在锁内写它的调用方（例如生产修复）不会声称刷新语义。
- **七文件不是一个事务**：每个 JSON 由 `atomic_write_json` 原子替换，但一次刷新跨文件
  可达数分钟，因此**不得**声称七文件原子性。读方必须用
  `refresh_state.consistency()` 判定；`consistent = False` 时**不得**把七库当作同一快照。
- **原子替换 ≠ 无逻辑丢更新**：`os.replace` 只保证单文件不撕裂。任何"读-改-写"若跨进程
  没有排他段，仍会丢掉别人的新增（见 §4.17）。不得以"用了原子写"论证并发安全。
- **一致性必须失败即关闭**，以下任一情况一律 `consistent = False`：
  标记缺失/不可读/损坏（`NO_REFRESH_STATE_MARKER` / `REFRESH_STATE_UNREADABLE` /
  `MALFORMED_REFRESH_MARKER`）、schema 不支持、状态取值未知（`UNKNOWN_REFRESH_STATUS`）、
  标记只覆盖部分库（`INCOMPLETE_MARKER`）、**七个库未全部存在**（`STORE_MISSING`）、
  摘要与标记不符（`STORES_CHANGED_SINCE_MARKER`）、读取摘要期间代号或状态改变
  （`GENERATION_CHANGED_DURING_READ`）。
- **顾问性，不是保证**：`consistency()` 返回 `advisory=True`、
  `permanent_guarantee=False`、`seven_file_atomicity=False`。一次成功观测**不**代表后续读
  仍然一致；任何非刷新写入（例如 HTTP GET 物化预测快照）都会立即让已发布摘要失效。
  需要内部一致的多文件视图时，必须显式重新验证，不得复用旧结论。
- **无标记 = 不可判定**：`NO_REFRESH_STATE_MARKER` 必须按"不可判定"处理，**不得**当作一致。
- **中断恢复**：进程被 kill 时由 OS 释放字节锁；状态停留在 `IN_PROGRESS`，读方据此判为
  混合状态；下一次刷新推进 `generation` 即可自愈，**不需要**也不允许手工删锁。
- **不得删除** `.refresh.lock`；不得用 `.gitignore` 或"隐藏旁路开关"替代该锁。
- **新增文件白名单**：一次刷新只允许新增 `.refresh.lock`、`.refresh_state.json`、
  `.snapshots.lock` 三个运行时文件，其余新增一律视为越界。

---

### 4.15 持久化人工证据与稳定身份

- **位置**：`utils.evidence_store.resolve_evidence_dir()`，优先级
  显式参数 > 环境变量 `DSL_EVIDENCE_DIR` > `~/.daily-sports-lottery/evidence`。
  **仓库内路径一律拒绝**（`EVIDENCE_DIR_INSIDE_REPOSITORY`），不依赖 `.gitignore`，
  也不得写进任何受跟踪文件。
- **包含性按解析后的真实路径判定**：`realpath` + `normcase`，因此符号链接、Windows
  目录联接（junction）、大小写别名、相对路径别名指向仓库内部时一律拒绝
  （`EVIDENCE_DIR_INSIDE_REPOSITORY`）；解析失败即失败关闭（`PATH_RESOLUTION_FAILED`）。
  外部的合法目录必须继续可用。
- **分片键**：`pair_key(sorted(canonical_ids))`。**不含**数据集指纹、队名、比分与时间；
  数据集刷新**不得**让证据字节消失。`pair_key` 只是**稳定查找地址**，**不是**新的批准：
  地址命中不等于决定仍然有效。
- **追加式历史 + 单写者**：读-校验-追加-替换必须整体位于同一把跨进程排他锁
  （`<EVIDENCE_DIR>/.evidence.lock`）内，**不得**只依赖 `os.replace`；锁获取失败即
  `EVIDENCE_WRITER_BUSY` 失败关闭，绝不覆盖。记录不可修改、不可删除。
- **追加语义**：同一 `(reviewer, decided_at)` 但内容不同 → `CONFLICTING_REWRITE`；
  完全相同的重复提交 → `IDEMPOTENT_DUPLICATE`（不产生第二份）。
- **矛盾决定**：同一对出现互斥决定时 `decision_summary()` 返回 `CONFLICTING_LABEL` 且
  `effective_decision = None`，**不得**按"最新一条"取胜；两个有效决定都保留。
- **校验复用既有 schema**：`label_provenance` 必须是 `HUMAN_REVIEWED`；
  `reviewer` 不得是 `model` / `bot` / `auto` / `ai` / `system` 等；
  `approved` / `signature` / `merge` / `surviving_canonical_id` 等生产语义字段命中即拒。
- **存储侧也要校验**：`load_pair()` 必须校验分片 schema / `kind` / `pair_key` 与
  `canonical_ids` 的一致性，并**逐条**校验历史记录；不合规即
  `CORRUPT_EVIDENCE_FILE`（附精确原因），**不得**静默重置、**不得**用空文件覆盖。
- **五个维度必须分开陈述**：持久化、当前有效性、候选身份、数据集新鲜度、生产授权。
  `inspect_record()` 恒返回 `auto_reattached = False` 与 `production_authorized = False`。
- **重绑定只能由操作者完成**：即便 `BOUND`，下一步仍是 `OPERATOR_REVIEW_REQUIRED`；
  候选 ID 变化 → `CANDIDATE_ID_CHANGED`；**候选指纹变化 →
  `CANDIDATE_FINGERPRINT_CHANGED`**（提供了 `current_candidate_fingerprint` 才校验，
  但一旦提供就必须匹配）；数据集指纹变化 → `STALE_DATASET_FINGERPRINT`；
  同一对标的多候选 → `AMBIGUOUS_IDENTITY`（**拒绝，不猜**）；队名相似度**不是**身份输入。
- **只读导出**：`export_copy()` 先**完整校验**每个分片（损坏即拒绝），复制后比对
  SHA-256，并显式声明 `point_in_time_consistent = False`
  （导出是逐文件复制，不是跨文件点时间快照）。导出目标同样不得位于仓库内。
- **来源留存 ≠ 来源核验**：`retain_source_copy()` 只留存字节 + 摘要，恒返回
  `verified_by_human = False` / `sets_review_provenance = False` /
  `sets_verification_status = False`，且必须保留原始路径与 `sha256`。
- **不打印证据正文**：任何命令、日志、异常信息都不得回显记录内容。

---

### 4.16 NBA 供给诊断分级

- **七类必须分别陈述**，不得统称 "NBA unavailable"：
  `SOURCE_HAS_NO_FIXTURE` / `SOURCE_FETCH_FAILED` / `SOURCE_PARSE_FAILED` /
  `FIXTURE_FILTERED` / `INGESTION_REJECTED` / `PERSISTENCE_FAILED` / `UI_DATE_HIDDEN`。
- **"无可用盘口"属于 `FIXTURE_FILTERED`**：这是 `_admit_market_candidates` 的既有准入契约，
  不是取数失败，也不是解析失败。
- **只读源核验**：允许直接调用 `utils.fetcher_500` 的读取函数做覆盖审计；
  **不得**调用 `scraper.refresh()`，**不得**获取写入者锁，**不得**落盘。
- **联赛标签等价**：`is_nba_league()` 把 `NBA` 与 `美国职业篮球联盟` 视为同一联赛；
  不得因标签写法不同而漏计。
- **日期可见性**：`get_available_dates_by_sport()` 是运动感知日期契约；
  选择篮球时不得停留在 `basketball` 列表之外的日期（否则 `UI_DATE_HIDDEN`）。
- **不得**因历史数据集缺少某日期就断言源侧无供给：必须先做只读核验再下结论。

---

### 4.17 预测快照的跨进程写入者所有权

- **写入者不止刷新进程**：`ensure_snapshot()` 被 `GET /`、`GET /match/<id>`、
  `GET /api/today`、`GET /api/matches`、`GET /api/match/<id>` 调用，这些 HTTP 读路径
  会**物化**赛前快照。它们与 `scraper.refresh()` 可能处于**不同进程**。
- **进程内 `RLock` 不够**：`utils.prediction_snapshots._LOCK` 只在单进程内互斥；
  跨进程必须使用 sidecar 排他锁 `<DATA_DIR>/.snapshots.lock`
  （`utils.concurrency.acquire_sidecar_lock`）。
- **读-改-写整体在锁内**：`_load_store()` → 去重判断 → `_save_store()` 必须在同一临界区；
  锁外读到的旧视图**不得**用于写回，否则会覆盖别的进程刚新增的快照。
- **不得复用 `.refresh.lock`**：GET 路径不得因为刷新进行中而失败，也不得阻塞刷新。
  两把锁的获取顺序固定为「刷新锁 → 快照锁」，**禁止**反向，避免死锁；
  `refresh()` 内部物化快照属于同一顺序，因此不会自我死锁。
- **忙时必须显式降级**：快照锁超时返回既有记录并置 `created = False`，**不写**、
  不谎报成功、不静默丢弃；`_create_or_get()` 的 `(snapshot, created)` 契约保持不变。
- **锁文件不删除**：崩溃由 OS 释放字节锁；保留锁文件不会阻塞下一个写者。
- **快照身份与时序不变**：`snapshot_id = sha256(match_id|slot|model_version)`、
  「每场每版本一条」「已有快照不可覆盖」「仅 `upcoming` 且开赛时间已知才新建」
  全部保持；本次修正**不**改变预测数学、`same_event()`、编号解释或赔率方向。

---

### 4.18 人工决定的显式持久化入口

- **唯一写路径**：`tools.nba_human_review_workbench persist --reviews <file> --confirm`。
  没有 `--confirm` 一律 `EXPLICIT_CONFIRMATION_REQUIRED`，**零写入**。
- **只读命令绝不落盘**：`validate` / `summary` / `prepare` / `show` / `pilot` 不得写入证据目录。
- **不得自动生成人工属性**：`reviewer`、`decided_at`、`decision`、来源核验结论
  全部来自操作者文件；自动化只做校验与复制。
- **先校验后持久化**：只有 `validation_status = SUCCESS` 的记录才会写入；
  被拒记录一条都不落盘。
- **来源状态分离**：`SOURCE_REFERENCE_SUPPLIED` **绝不**因持久化变成
  `SOURCE_REFERENCE_REVIEWED`；`retain_source_copy()` 不得写入任何核验结论。
- **合成夹具 ≠ 运营验收**：没有真实操作者参与时，`DURABLE_OPERATOR_WORKFLOW`
  必须报告为 `BLOCKED`/`PARTIAL`，测试夹具不得当作真实人工复核证据。

---

### 4.19 已持久证据与当前候选的对账

- **唯一对账入口**：`python -m tools.nba_human_review_workbench audit-persisted
  --data-dir <DATA_DIR> --evidence-dir <EVIDENCE_DIR> [--output …] [--markdown …]`。
  该命令对七个受保护存储与外部证据目录**都只读**：不创建缺失目录、不修复分片、
  不重绑定、不写回任何记录。
- **稳定身份只用于定位**：分片按 `pair_key(sorted(canonical_ids))` 查找当前候选。
  **不得**用队名相似度、联赛标签、开赛时间或最近邻匹配来重建绑定关系。
  `pair_key` 命中只代表"这是同一对源记录"，**不**代表决定仍然有效或已获批。
- **绑定分类**沿用 `inspect_record()`：`BOUND_TO_CURRENT_CANDIDATE` /
  `CANDIDATE_ID_CHANGED` / `CANDIDATE_FINGERPRINT_CHANGED` /
  `STALE_DATASET_FINGERPRINT` / `AMBIGUOUS_IDENTITY`。额外允许两类**非冲突**结果：
  `CANDIDATE_NOT_IN_CURRENT_DATASET`（当前数据集已无该对）与 `CORRUPT`
  （分片不可读，只报告不修复）。
- **队列侧状态词表**：`NO_STORED_EVIDENCE` / `STORED_BUT_STALE` /
  `STORED_BUT_AMBIGUOUS` / `STORED_WITH_CONFLICT` / `STORED_AND_CURRENTLY_BOUND`。
  **无论哪一种**，人工复核动作都未完成：`operator_review_required` 恒为 `true`，
  `next_required_action` 只会是 `OPERATOR_REVIEW_REQUIRED` /
  `REATTACH_BY_OPERATOR_REQUIRED` / `ADJUDICATE_CONFLICT_REQUIRED` /
  `COLLECT_OPERATOR_DECISION`。
- **计数口径**：`bound_record_count` **不是**"已独立复核的人工决定数"；
  `genuine_operator_decision_count` 只统计**本次运行显式提供的操作者文件**，
  自述 provenance 无法在本命令内独立验证，必须如实报 0 并说明原因。
- **矛盾决定**：同一对出现互斥决定时保留全部历史、`conflict = true`、
  不给出 effective decision，并按 `ADJUDICATE_CONFLICT_REQUIRED` 交还操作者。
- **输出最小化**：报告与 CLI 输出**不得**包含 `reviewer` / `notes` / `decided_at`
  或来源正文；只保留审计所需的 pair key、Canonical 对、记录数、绑定结果、
  冲突标记与下一步动作。
- **观测完成 ≠ 对账干净**：`status` 只回答"这次检查跑完了没有"。对账结论必须由
  `reconciliation_verdict` 单独陈述，四种取值互斥：
  `AUDIT_COMPLETE_AND_CLEAN` / `AUDIT_COMPLETE_WITH_CORRUPTION` /
  `AUDIT_INCOMPLETE` / `AUDIT_INPUT_UNAVAILABLE`。只有第一种可以令
  `strict_acceptance_ready = true`。
- **损坏证据永远不是 clean**：存在损坏分片（含不支持的 schema、结构合法但历史记录
  不合规）时，裁决必须是 `AUDIT_COMPLETE_WITH_CORRUPTION`，**不得**因为"其余分片
  都正常"就报 `AUDIT_COMPLETE_AND_CLEAN`；混合存储**不得**被描述为"已完全对账"。
  同一存储中合法的分片仍必须可见（`stored_record_count` 不得被清零）。
- **不可读分片不得被重置**：不重写、不修复、不用空文件覆盖；缺失的证据目录
  **不得**被创建，且只能报 `AUDIT_INPUT_UNAVAILABLE`——观测成功**不**等于对账完成。
- **空目录可以干净，但覆盖为零**：已存在但无分片的存储裁决为
  `AUDIT_COMPLETE_AND_CLEAN`，同时必须给出
  `evidence_coverage_status = NO_STORED_EVIDENCE`。
  **干净 ≠ 有人工复核覆盖**，两者必须分开陈述。
- **枚举与读取是两个步骤**：`list_pairs()` 与随后的 `load_pair()` 之间存在窗口，
  另一个获授权的写者可以替换或删除分片。因此：
  - 单条读取失败必须转成显式观测（`CORRUPT` + `detected_during=READ_AFTER_ENUMERATION`
    或 `VANISHED` + `persisted_state = STORED_BUT_VANISHED_DURING_AUDIT`），
    **不得**变成未捕获异常（那只会给出 traceback 与无法解释的退出码）；
  - 只有**两次枚举**描述同一视图时才可以声称观测一致
    （`observation_stable = true`、`stability_reason = TWO_ENUMERATIONS_AGREE`）；
    否则裁决降级为 `AUDIT_INCOMPLETE`。
  - 该一致性是**顾问性**观测：它不构成跨文件点时间原子性，最后一次读取之后的写入
    仍然无法被这次运行感知。

---

### 4.20 批次持久化的非原子性与新鲜度边界

- **逐条追加**：`persist` 对每条被接受的记录单独调用一次追加；多记录操作**不是**
  原子批次（`batch_atomic = false`）。部分成功时必须分别列出
  `persisted`（含 `APPENDED` / `IDEMPOTENT_DUPLICATE`）与 `errors`（含
  `CONFLICTING_REWRITE` / `EVIDENCE_WRITER_BUSY` 等），不得抹掉已成功的历史。
- **状态词表**：`PERSISTED` / `PARTIAL` / `FAILED`，并保留
  `EXPLICIT_CONFIRMATION_REQUIRED` / `REVIEW_FILE_REQUIRED` / `REJECTED` /
  `NOTHING_TO_PERSIST` 等前置拒绝状态。
- **新鲜度边界**：校验与追加之间数据集可能被刷新。`persist` 必须在追加后重新计算
  数据集指纹并与校验时的指纹比较：
  - 一致 → `freshness_state = UNCHANGED`；
  - 不一致 → `DATASET_CHANGED_DURING_PERSIST`，且状态**降级为 `PARTIAL`**——
    记录已落盘（历史不可抹除），但**不得**声称"当前有效"；
  - 无法重算 → `RECHECK_UNAVAILABLE`，同样不得声称新鲜。
- **不引入七文件事务**：跨文件一致性仍为顾问性（§4.14），不得用本节的检测替代事务。
- **耐久性与当前有效性必须分开陈述**：以下字段各自独立，不得互相替代——
  `durable_record_written`（是否真的写下去了）、`persisted_record_count`、
  `persistence_outcome`（`PERSISTED` / `PARTIAL` / `FAILED` / `NOT_ATTEMPTED`）、
  `freshness_check_completed`、`freshness_verified`、`freshness_state`、
  `current_dataset_binding_verified`、`batch_atomic`（恒为 `false`）。
- **`status = PERSISTED` 的确切含义**：**全部**被接受的记录都已耐久写入、**且**
  写入后的数据集指纹比较真实完成并且相等。缺任一条件即降级为 `PARTIAL`
  （已有记录仍保留）或 `FAILED`（一条都没写入）。**不得**在未验证新鲜度时返回
  `PERSISTED`。
- **四类新鲜度必须分别保留**：`UNCHANGED`、`DATASET_CHANGED_DURING_PERSIST`、
  `VALIDATION_FINGERPRINT_MISSING`、`RECHECK_UNAVAILABLE`。
  `freshness_verified` **只能**在比较真实完成且相等时为 `true`：
  - 校验结果未携带指纹 → `VALIDATION_FINGERPRINT_MISSING`，不得声称新鲜；
  - 写入后无法重新加载数据集 → `RECHECK_UNAVAILABLE`；
  - 重新加载成功但算不出指纹 → 同样是 `RECHECK_UNAVAILABLE`，
    **不得**谎报为"数据集已变更"；
  - 一条记录都没写入时 → `NOT_RECHECKED`（没有可声称新鲜的对象）。
- **幂等重复不产生新证据**：`IDEMPOTENT_DUPLICATE` 仍然计入 `persisted_count`，
  但重复提交**不**刷新证据，也**不**绕过指纹校验——指纹缺失时它同样只能得到
  `PARTIAL`。
- **写入尝试与前置拒绝分开**：`EXPLICIT_CONFIRMATION_REQUIRED` /
  `REVIEW_FILE_REQUIRED` / `DATASET_NOT_AVAILABLE` / `REJECTED` /
  `NOTHING_TO_PERSIST` 属于"连尝试都没有开始"，此时
  `persistence_outcome = NOT_ATTEMPTED`；只有真正执行过追加的调用才会出现
  `PERSISTED` / `PARTIAL` / `FAILED`。
- **不得回滚**：部分成功后不得撤销已写入的记录，也不得改写历史；未验证新鲜度只影响
  结论，不影响落盘事实。

---

### 4.21 首次操作者复核包与真实输入门

- **复核包只在本地产出**：`pilot --output-dir` 与 `prepare --output-dir` 写入
  `reports/` 或操作者指定的外部目录；`pilot` 的卷宗在
  `candidate-dossier-supplements/`，`prepare` 的在 `dossiers/`，二者**不互相覆盖**。
- **复核包内容**：优先队列、候选卷宗、数据集指纹、原始来源编号字符串、
  原始主客观测、可用独立方向证据、缺失证据要求、空白评审模板、未决登记册、
  人工复核说明。全部为**只读派生**，不含任何自动决定。
- **真实输入门**：人工决定仅在操作者**独立撰写并显式提供**时才算真实。
  `reviewer` / `decided_at` / `decision` **不得**由测试、仓库元数据、模型或当前数据集推导。
  未提供操作者文件时：`REAL_OPERATOR_INPUT = NOT_AVAILABLE`、
  `GENUINE_OPERATOR_DECISIONS = 0`、`REAL_HUMAN_REVIEW_ACCEPTANCE = BLOCKED_OPERATOR_INPUT`。
- **合成夹具不是验收**：合成测试只能验证机制，**不得**用于把
  `REAL_HUMAN_REVIEW_ACCEPTANCE` 标为 PASS。
- **真实持久化需单独授权**：即使存在操作者文件，也**不得**在未获单独明确授权时
  对真实证据目录执行 `persist --confirm`。

---

### 4.22 结果完整性与退出码契约

对账与持久化的结论必须能被**进程退出码**判定，不必先解析详细 JSON。

| 命令 | 退出码 | 含义 |
| --- | ---: | --- |
| 全部只读命令 | `0` | 观测完成且无拒绝 |
| `validate` | `4` / `5` / `6` | 评审被拒 / 证据被拒 / 两者皆有 |
| `audit-persisted` | `0` | `reconciliation_verdict = AUDIT_COMPLETE_AND_CLEAN` |
| `audit-persisted` | `7` | 观测完成但对账不干净：损坏、不稳定或证据目录缺失 |
| `audit-persisted` | `2` | 输入不可用（数据集缺失、证据路径被拒） |
| `persist` | `0` | `status = PERSISTED`（耐久 + 新鲜度已验证） |
| `persist` | `8` | 追加已执行但整体未达可验证完成（部分写入 / 新鲜度未验证） |
| `persist` | `2` | 前置拒绝，连写入尝试都没有开始 |

- `7` 与 `8` 是**新增**码，**不得**与 `2` / `3` / `4` 的既有含义复用；
  也不得把它们并入 `2`（那会把"跑完但不干净"与"输入不可用"混为一谈）。
- 退出码 `0` 只表示**本次观测/本次写入**通过严格验收，**不**表示：
  人工复核已完成、证据已由人核验、覆盖率达标、或生产授权存在。
- CLI 摘要必须直接暴露决定性字段（裁决、`corrupt_shard_count`、
  `vanished_shard_count`、`observation_stable`、`freshness_state`、
  `freshness_verified`、`persistence_outcome`），操作者不该为了发现损坏去翻详细报告。
- 任何组合都**不得**授权生产：`executable` / `apply_available` /
  `production_write_authorization` / `production_authorized` 恒为 `false`，
  `surviving_canonical_id` 恒为 `null`，`decision` 恒为 `NO-GO`。
- 合成夹具只能验证机制：通过本节的回归**不**构成 `REAL_HUMAN_REVIEW_ACCEPTANCE`。

---

### 4.23 独立来源证据的日期语义（当地日 vs 北京日）

- **两个日期不是同一概念**：`candidate.event_date` 来自 `daily_matches.json` 的
  `date`，是**北京比赛日**；证据条目的 `actual_event_date` 按 §4.12 必须保留
  **来源侧原始当地比赛日**（NBA 官方标注的美方日期）。NBA 在美国晚间开赛时
  两者通常相差 1 天（当地 `2026-10-27` → 北京 `2026-10-28`）。
- **不得用裸字符串相等判等**：`tools.nba_human_review_workbench.resolve_orientation()`
  曾直接比较 `str(actual_event_date) == str(candidate.event_date)`，
  会把「有完整时区换算依据的同一场比赛」误判为 `event date mismatch`。
  现由 `event_date_compatible()` 统一判定。
- **兼容两条且仅两条路径**：
  1. 两字符串相等 → `DATE_EQUAL`（既有行为，不削弱）；
  2. 不相等时，**仅当**证据自带显式且自洽的换算依据才兼容。
- **换算依据必须是可选扩展字段**（不改 `EVIDENCE_REQUIRED_KEYS`、不破坏既有文档）：
  `source_utc_offset`（严格 `±HH:MM`）、`event_start_local`（naive ISO-8601 本地时间）、
  `event_start_utc`（aware UTC）、`beijing_event_date`（声明的北京日期）、
  `local_time_semantics`（仅 `UNAMBIGUOUS` 可接受）。
  必须同时满足：原始当地日期 = 本地时间戳日期；`本地时间 − 偏移` = UTC 时刻；
  `UTC + 8h` 的日期 = `candidate.event_date` = 声明的北京日期。
- **失败即关闭**：字段缺失、格式非法、偏移越界、本地时间带时区、
  UTC 时刻非 UTC、`AMBIGUOUS` / `NONEXISTENT` / 未声明的本地时间、
  换算不一致、声明北京日期不符 —— 一律不兼容，回退到严格日期相等。
- **用显式 UTC 偏移而非 IANA 时区库**：Windows 无系统 `tzdata`、`zoneinfo` 不可用，
  而 CI 为 Linux；依赖 IANA 数据库会造成平台判定不一致。换算只用
  `datetime` 算术，跨平台确定。偏移值必须由操作者从独立来源证实，不得推算。
- **不得**从竞彩编号的星期 token 推断开赛时间；不得用换算结果覆盖
  `actual_event_date` 或任何源记录时间字段；不得据换算推断场地方向。
- **日期换算通过 ≠ 人工核验**：条目仍需 `SOURCE_REFERENCE_REVIEWED` +
  非空 `checked_by`（§4.11/§4.12）才能支持方向；日期比较通过**不**产生
  `HUMAN_REVIEWED` 溯源，**不**建立跨源同一性，**不**授权任何归并或生产写入。
- `resolve_orientation()` 的 `date_semantics` 字段逐条给出判定原因，供只读审计；
  `authoritative` 恒为 `false`。

---

### 4.24 测试完整性：受保护存储边界、运行时工件与回归证据

- **历史哈希不是不变式**：`tests/test_evidence_concurrency_and_consistency.py` 的
  `test_er_24_*` 曾把某一时刻真实数据集的七个 SHA-256 **写死**在测试里。一次合法的
  真实刷新就会改写它们——那不是越权写入。**不得**用历史常数判定"当前数据是否被篡改"，
  也**不得**为了让历史常数成立去改写 `data/*.json`。
- **完整性必须绑定操作边界**：正确口径是 T0 观测 → 执行被检验的**只读操作** → T1 观测，
  逐库比较字节。任何初始摘要都合法，只要求它在边界内保持不变。
  **不得**把哈希算两遍而中间不做任何被检验的操作（空转测试不算证据）。
- **结果必须分开陈述**：`PROTECTED_STORES_UNCHANGED` / `UNAUTHORIZED_TEST_MUTATION` /
  `EXTERNAL_CONCURRENT_REFRESH` / `PROTECTED_STORE_MISSING` / `PROTECTED_STORE_UNREADABLE`。
  「缺失」与「未变」**不**等价；「摘要变化」**不**自动等于「越权写入」。
  并发刷新归因只依据刷新标记的代号/状态，只用于**诊断**，不改变失败结论；
  **不得**用"可能是别人刷新的"来豁免一次边界内的真实变化。
- **跳过策略只覆盖"没有私有数据集"**：干净检出缺少 `daily_matches.json` 时按既有策略
  `skip`；真实数据集存在而任一受保护库缺失/不可读时必须**显式失败**，
  既不得静默跳过，也不得补文件、不得伪造数据。
- **版本化作用域 ≠ 未跟踪运行时清单**：`test_rb33_*` 曾把
  `git ls-files --cached` 与 `git ls-files --others` **合并**后与历史基线比较，
  于是 `data/.snapshots.lock` 这类合法运行时锁被读成「未授权的版本化变更」。
  两者必须**分开陈述**：
  - **版本化作用域**：`ALLOWED_PATHS` 之外的跟踪集合必须仍等于历史基线集合，
    且这些文件逐字节不变；新增、删除、改动任一越界即失败。
  - **未跟踪运行时清单**：逐条分类、逐条可见；**不得**并入版本化判定，
    也**不得**被说成"已授权的代码变更"。
- **运行时锁是运行时工件，不是版本化代码**：`data/.refresh.lock`、
  `data/.refresh_state.json`、`data/.snapshots.lock` 只按**精确路径**容忍；
  **不得**写入 `ALLOWED_PATHS`、**不得**提交、**不得**删除；
  也**不得**用 `.gitignore` 或 `.git/info/exclude` 把失败的检查藏起来
  （本机曾用排除行掩盖该失败，属违规做法，已移除）。
- **精确豁免不得掩盖其它路径**：`data/` 内只允许上述已知旁车，其余未跟踪工件一律拒绝；
  `reports/` 是 §5.1 规定的本机工件根，其内容只计入清单。
  但**敏感密钥后缀**（`.pem` / `.key` / `.pfx` / `.p12` / `.der` / `.jks` /
  `.keystore` / `.kdbx` / `.gpg` / `.asc`）无论出现在哪里都**必须**拒绝，包括 `reports/` 内；
  受保护代码目录中出现的未跟踪可执行源文件（`.py` 等）同样**必须**拒绝。
- **符号链接 / 目录联接不得绕过**：已知旁车路径若本身是符号链接，或解析后父目录不是
  `data/`，一律失败关闭（`RUNTIME_SIDECAR_PATH_SUBSTITUTED`）。
- **无关的未跟踪本地笔记不构成版本化变更**：`LOCAL_UNRELATED_ARTIFACT` 只进入清单，
  不改变版本化结论；它**绝不**被重新归类为已授权变更，也**绝不**因此从清单里消失。
- **对抗性回归必须真实执行**：上述规则由**临时 Git 仓库 / 临时目录**上的负向测试证明
  （单库改动、多库改动、删除、等长替换、敏感密钥、可执行源文件、符号链接替换、
  新增跟踪路径、删除基线路径、合法起始摘要不误报）。
  **不得**为模拟负向场景改动本仓库的 Git 历史，也不得改动真实受保护存储。
- **回归证据必须来自真实进程**：聚焦与全量回归都必须保留**命令、开始/结束时间、退出码、
  通过/失败/跳过数、失败名与最终摘要行**。`EXIT_CODE = 0` 是唯一可声称「绿」的依据；
  **不得**由进度符号（`.` / `F` / `s`）推断通过；输出被中断或截断时只能记 `INCOMPLETE`，
  **不得**重建结论。日志写入本机 `reports/`，**不得**提交、不得写进 `data/`。
- **解释器必须显式选定**：`cryptography` 只安装在项目 `.venv` 中；用系统解释器跑全量会让
  信任根相关测试在 setup 阶段报 `Ed25519 backend ... unavailable`。
  这是**环境**差异而非代码回归，必须用项目虚拟环境执行并如实标注解释器。

---

### 4.25 忽略工件清单、NBA 联赛口径与只读端点边界

- **忽略路径不是不可见路径**：`git ls-files --others --exclude-standard` 不会列出被忽略目录的
  子项（本机 `reports/` 被 `.git/info/exclude` 整目录排除），只按该命令收集会让
  `reports/*.pem` 绕过「敏感密钥在哪都拒绝」的契约。清单必须**同时**读取
  `git ls-files --others --ignored --exclude-standard`。
- **忽略扫描必须显式限定**：只扫描承载仓库工件的根（`reports/`、`data/`、`artifacts/`、
  `.runtime/`、`instance/`、`docs/analysis/`）。依赖与构建树（`.venv/`、
  `frontend/node_modules/`、`frontend/dist/`）是第三方产物，含公开 CA 证书
  （实测 `.venv/Lib/site-packages/certifi/cacert.pem`），**不得**纳入扫描。
- **忽略工件只做一件事**：敏感密钥后缀一律拒绝（`SENSITIVE_KEY_ARTIFACT_IGNORED`）；
  已知运行时旁车仍按精确路径放行；其余计为 `IGNORED_LOCAL_ARTIFACT`，
  **永不**被当作已授权版本化变更，也**永不**因被忽略而从清单中消失。
- **折叠目录必须展开**：Git 可能返回被忽略目录本身（`reports/`）而不是其子项，
  两种形态必须给出同一文件列表（只枚举名字，不读取内容，不跟随符号链接）。
- **NBA 口径排除 WNBA**：`fetcher_500.is_nba_league()` 曾因 `"NBA" in "WNBA"` 把女子联赛
  计入 NBA 供给（真实数据上多计 3 场、凭空多出 2 个「NBA 比赛日」）。
  `WNBA` / `美国女子篮球联盟` **不**属于 NBA；该修正只改统计口径，
  **不**改变市场准入、赔率合并或主客方向。
- **只读端点的真实边界**（隔离合成存储实测）：`/api/dates`、`/api/status`、
  `/api/match/<id>/snapshots` **不写任何存储**；`/api/today`、`/api/matches`、
  `/api/match/<id>` 会物化赛前预测快照（隔离夹具中还会触达球队库），
  **不得**当作只读探针使用。运营验收只允许使用上述三个不写库的 GET 端点。
- **运动感知日期不是可选装饰**：当日默认日期可能只有足球（实测 `2026-11-12` 仅足球）；
  前端必须按 `dates_by_sport` 选择该运动的日期，否则会把「当日无篮球」误报成「没有比赛」。
- **源比数据集新不是代码缺陷**：源已列出而数据集缺失的赛事，若其比赛日晚于
  `meta.last_refresh` 且数据集该日无任何记录，原因是「源在最近一次刷新之后才发布」，
  记为 `FIXTURE_PENDING_NEXT_REFRESH`，**不得**记为 `PERSISTENCE_FAILED`。

---

### 4.26 NBA 刷新就绪与入库验收：执行成功 ≠ 业务成功

- **三类授权互相独立**：①只读运营检查（读本地存储、读刷新标记、读历史证据、
  通过既有只读适配器观测公有源、跑离线测试、在受保护存储之外写本机报告）；
  ②隔离刷新演练（合成数据集、被 mock 的源响应、临时目录里跑真实 `refresh()`）；
  ③真实运行库刷新。**开发指令本身不构成 ③ 的授权**，也不得从历史刷新、
  既有批准或 `/api/refresh` 的存在推断授权。缺 ③ 时必须记
  `REAL_REFRESH_AUTHORIZATION = NOT_GRANTED` / `REAL_REFRESH_EXECUTED = NO`，
  未执行的验收项记 `NOT_EXECUTED_AUTHORIZATION_REQUIRED`，**不得**写成通过。
- **`refresh_status = COMPLETED` ≠ `ALL_CURRENT_SOURCE_FIXTURES_INGESTED`**：
  标记只说明本次刷新走到最后一步；业务级入库验收必须在刷新**之后**单独测量
  新增/覆盖，且**不得**把上一批历史计数当作刷新后事实。
- **五个概念必须分别陈述**：`LAST_REFRESH_SUCCESS`（`meta.last_refresh`）、
  `CURRENT_SOURCE_OBSERVATION`（本进程真实抓取到的行）、
  `SOURCE_FIXTURES_NOT_YET_INGESTED`、`MARKET_INELIGIBLE_FIXTURES`、
  `POST_REFRESH_INGESTION_VERIFIED`（观测**晚于**最近刷新且无合格缺口）。
- **覆盖不可判定必须写成不可判定**：无观测（`SOURCE_NOT_OBSERVED`）、任一篮球源
  `unavailable` / `empty`（`SOURCE_NOT_HEALTHY`）、观测早于数据集
  （`OBSERVATION_PREDATES_LAST_REFRESH`）、时间戳不可解析时，一律
  `coverage_status = UNKNOWN` 且计数为 `null`，**绝不**返回 `0`。
  空响应**不得**被读作「零缺口」；缓存命中**不得**产生新的观测时间戳。
- **源观测只允许只读**：只能用 `utils.fetcher_500` 的读取函数（§4.16），
  不得调用 `scraper.refresh()`、不得获取写入者锁、不得落盘响应正文。
- **发布时刻不得推断**：只有在存在独立证据时才可写
  `SOURCE_PUBLICATION_TIME_VERIFIED`；由观测时刻或比赛日推断的一律记
  `SOURCE_AVAILABLE_AT_LATER_OBSERVATION`，其余记 `SOURCE_PUBLICATION_TIME_UNKNOWN`。
- **严格整批身份预检是有意契约**：`validate_ingestion_identity(existing, incoming)`
  在**市场准入之前**对整个观察批次执行（§4.7 / `docs/ingestion-identity-preflight.md` §2），
  因此一条随后会被过滤的「无可用盘口」行同样能让整批 fail closed。
  **不得**把它收窄成「只校验准入子集」：那会静默丢弃
  `SAME_SOURCE_ALIAS_DIFFERENT_EVENT` 等源侧信号，也不会增加任何入库记录。
  收窄只能由可复现的确定性缺陷证明其**错误**后另立治理条目。
- **拒绝必须零写入**：整批拒绝时七个受保护存储字节不变，刷新标记写
  `FAILED` 且带冲突类别，`consistency()` 随即 `consistent = False`。
- **隔离演练可以写临时七存储，绝不写 `data/`**：演练必须走真实
  `scraper.refresh()`、真实合并/准入/身份预检，且源适配器被 mock。
  演练必须覆盖：合格新赛事准入、无盘口过滤、已跟踪身份保持、跨源同事件不重复、
  WNBA 不计入 NBA、歧义整批拒绝（零写入）、源抓取失败显式报告、解析失败显式报告、
  空响应不得读作健康覆盖、并发刷新被既有锁拒绝、刷新中断不得声称原子性、
  既有预测快照不被覆盖、已结算比赛不重复结算。
- **不得声称七文件原子性**：刷新跨文件可达数分钟；中断后**不得**自动回滚单个存储、
  **不得**为了对上计数去修数、**不得**仅因函数未抛异常就宣布成功。
- **`ISOLATED_REFRESH_REHEARSAL = PASS` 不等于 `REAL_REFRESH_EXECUTED`**，
  也不等于 `POST_REFRESH_NBA_COVERAGE = VERIFIED`；三者必须分开陈述。

---

### 4.27 多源覆盖分类与进程内观测作用域

- **多观测去重不得先入为主**：`app.classify_observed_fixtures()` 与
  `app._classify_observed_fixtures()` 必须先按既有 `same_event()` 规则构造
  连通分量并做团校验；对同一无歧义事件的多条源观测（例如直播无盘口 + 竞彩有盘口），
  只要至少一条**独立**满足 `has_usable_market_odds()` 即归类为合格，**不得**因
  无盘口行排在前面而覆盖掉有盘口行，结果必须完全**顺序无关**。
- **分类绝不合并赔率、绝不改写身份**：只读分类不得把两条各自不完整的赔率合并为
  可用盘口，不得改写 `same_event()`，不得交换主客队名，不得推断队名别名，
  不得生成任何合并或写入授权。
- **已入库事件按事件去重**：同一已入库比赛同时出现在多个源观测中时，
  `already_ingested_events` 记为 `1` 而非源行数之和。
- **未决身份显式报告、绝不归零**：若观测包含身份不足（`INADEQUATE_EVENT_IDENTITY`）、
  非团桥接（`NON_CLIQUE_COMPONENT`）、成员所有者不一致
  （`COMPONENT_OWNER_INCONSISTENCY`）、多 Canonical 所有者（`MULTIPLE_CANONICAL_OWNERS`）
  或源 ID 冲突（`SAME_SOURCE_ALIAS_DIFFERENT_EVENT`），`classify_observed_fixtures()`
  与 `build_nba_coverage()` 必须报告 `IDENTITY_UNRESOLVED` 与
  `identity_unresolved_rows > 0`，`coverage_status = UNKNOWN`，各事件总数返回
  `null`（`post_refresh_ingestion_verified = False`），绝不返回误导性 `0`。
- **原行数与独立事件数分开暴露**：`build_nba_coverage()` 保留既有响应键，同时暴露
  `raw_nba_source_rows`、`distinct_established_nba_events`、`already_ingested_events`、
  `market_eligible_pending_events`、`market_ineligible_events` 与
  `identity_unresolved_rows`。
- **观测存储是进程内局部状态**：`fetcher_500.last_source_observation()` 是有意的
  非持久化内存字典；`current_source_observation` 显式声明 `scope = "PROCESS_LOCAL"`、
  `shared_across_processes = False`、`persistent = False`、`available` 与
  `unavailable_reason`。一个进程抓取不会同步给另一进程；`/api/status` 不自动触发
  外网抓取、不写入受保护存储；缓存命中不推进时间戳；单进程只读 CLI 探针不代表所有
  Web worker 状态。

---

### 4.28 权威开赛时间、赛前就绪门禁与只读诊断

- **不得把缺省或非法开赛时间伪装成 `00:00` 已知**：`utils.match_identity.classify_kickoff_time_value()`
  区分 `SOURCE_KICKOFF_TIME_PRESENT` / `SOURCE_KICKOFF_TIME_MISSING` /
  `SOURCE_KICKOFF_TIME_MALFORMED` / `SOURCE_KICKOFF_TIME_AMBIGUOUS`；
  `_parse_lq` / `_parse_live` / `_parse_wanchang` 在缺失、空串、模糊或格式非法时**不得**
  将 `kickoff_time_known` 置为 `True`，亦**不得**接受非真实日历日期（如 `2026-02-30`）。
  源明确写下 `"00:00"` 的真实午夜场保持 `kickoff_time_known = True`。
- **开赛时间解析与合并 fail-closed**：`utils.match_identity.is_kickoff_time_known()` 与
  `utils.daily_loader.get_match_datetime()` 禁止空字符串退回 `"00:00"`，并强制校验
  24 小时 `HH:MM` 与有效日历日期。`utils.match_lifecycle.resolve_match_update()` 与
  `utils.scraper._merge()` 仅接受无矛盾权威时间升级；单批次内同一目标事件出现互相
  冲突的已知开赛时间，或两源主客恰好互换时，保持 fail-closed 并不改写既有时间与主客。
- **赛前预测快照严格门禁**：`utils.prediction_snapshots._create_or_get()` 只对显式未开赛
  且权威开赛时间已知、`now < kickoff` 的 `upcoming` 赛事生成快照；`status` 为
  `live` / `finished`（含时间尚未到达的显式状态）或开赛时间未知/非法一律拒绝，
  且绝不通过补抓或编造时间替已完赛赛事追溯生成历史预测。
- **赛前赔率快照时序边界**：`utils.odds_snapshots.record_odds_snapshot()` 拒绝
  `status` 为 `live` / `finished`、已知 `now >= kickoff`、未知开赛时间的篮球赛事处于
  比赛当天或更晚自然日（`now_bj.date() >= match_date`）、以及其他运动未知开赛时间
  处于比赛自然日之后（`now_bj.date() > match_date`）的写入；未知开赛时间篮球在严格
  早于比赛自然日的前日观测仍允许记录。
- **只读赛前就绪诊断**：`app.build_nba_pregame_readiness()` 与
  `/api/status["source_health"]["pregame_readiness"]` 严格只读（不建快照、不写存储），
  显式分离 `upcoming_total`、`kickoff_time_known`、`kickoff_time_unknown`、
  `prediction_ready`、`prediction_snapshot_present`、
  `prediction_blocked_unknown_kickoff`、`prediction_blocked_ineligible` 与 B.3 时间溯源。

---

### 4.29 NBA 赛程时间补全、严格一对一绑定与有效状态诊断

- **合规赛程数据源与接入约束**：`cdn.nba.com` / `data.nba.com` / `stats.nba.com`
  对 Python 客户端分别返回 HTTP `403` 或读超时，**不得**构造旁路请求头强行抓取；
  线上可达且零鉴权的公开结构化赛程源为 `site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard`，
  同时 `utils/nba_schedule.py` 兼容解析 `scheduleLeagueV2` JSON 契约。
- **纯时间补全语义与标识符隔离**：`utils/nba_schedule.py` 仅作既有 Canonical NBA 记录的
  `time-only` 开赛时间补全，**不得**新增市场候选、**不得**改动 `same_event()` /
  `normalize_competition_number()` / `competition_event_key()` / `team_event_key()`，
  且严禁把 NBA / ESPN 赛事 ID 写入 `jczq_no` 或 Canonical ID。
- **显式 30 支 NBA 球队与联赛隔离**：通过 `NBA_FRANCHISE_MAPPINGS` 精确映射 30 支球队
  （禁止模糊匹配与自动互换主客），显式隔离 WNBA / 非 NBA 联赛；任一侧未映射、
  主客反向（`HOME_AWAY_ORIENTATION_CONFLICT`）、多候选冲突（`MULTIPLE_OFFICIAL_CANDIDATES` /
  `MULTIPLE_CANONICAL_CANDIDATES`）、日期错配（`BEIJING_EVENT_DATE_MISMATCH`）或
  已开赛/非排期状态一律 fail closed。
- **UTC 转北京时间契约**：`convert_utc_to_beijing()` 严格要求显式 UTC / 时区偏移，
  使用带时区 `datetime.astimezone(BEIJING_TZ)` 转换；无时区偏移、非法日历日期、
  缺失字段一律拒绝（绝不按假定美国本地时区推算）。
- **开赛时间真实溯源与防洗白**：`build_kickoff_time_provenance()` 明确分离
  `canonical_origin_source` 与 `actual_kickoff_time_source` / `kickoff_source_event_id` /
  `kickoff_source_observed_at` / `kickoff_source_scheduled_start_utc` /
  `kickoff_time_beijing` / `kickoff_verification_status`；无证据历史记录报告
  `NOT_ESTABLISHED`，禁止把非直连 NBA CDN 来源或篡改时间戳标记为 `OFFICIAL_NBA_VERIFIED`。
- **更新范围与不可变历史**：`apply_nba_schedule_time_enrichment()` 仅更新 `time`、
  `kickoff_time_known` 与 `kickoff_provenance`，保持主客、赔率、比分、结算及既有
  不可变预测/赔率快照字节不变；`scraper._refresh_impl()` 在现有 writer 锁内执行该补全。
- **存储状态 vs 有效观测状态**：`app.build_nba_pregame_readiness()` 同时暴露
  `stored_status`、`effective_status`（区分 `FUTURE_UPCOMING_VERIFIED_KICKOFF`、
  `UPCOMING_UNKNOWN_KICKOFF`、`PAST_KICKOFF_STORED_UPCOMING`、`HISTORICAL_STATUS_STALE`、
  `LIVE_SOURCE_CONFIRMED`、`FINISHED_SOURCE_CONFIRMED`、`STATUS_NOT_ESTABLISHED`）、
  `effective_status_reason` 与 `prediction_capture_eligible_now`，严禁仅因时间流逝自动推断完赛。
- **真实数据写边界**：未获明确单独操作授权时，禁止向真实 `data/*.json` 与外部人工评审存储写入；
  隔离预演结论不得冒充真实运行态写入结果。

---

### 4.30 赛前证据捕获时效性、溯源冲突落盘阻断与赛程提供商门禁

- **赛前捕获时效性与时间旅行漏洞阻断（Capture-Time Integrity）**：长耗时刷新过程（`scraper.refresh()`）中，必须严格区分刷新启动时刻 `refresh_started_at` 与真实的快照捕获决策时刻 `actual_capture_decision_at`；严禁使用过去的启动时间作为赛前快照的生成时间戳。`prediction_snapshots.capture_snapshot()` 与 `odds_snapshots.record_odds_snapshot()` 强制建立三重时效校验防线：
  1. **入场决策重验**：`refresh_started_at < kickoff_dt` 且 `decision_now < kickoff_dt`，任一超时即以 `KICKOFF_REACHED_BEFORE_CAPTURE` 拒绝；
  2. **模型评估后重验**：耗时模型计算完成后、进入持久化前，重新采样当前时间，若已达开赛时间则以 `KICKOFF_REACHED_DURING_MODEL_EVALUATION` 拒绝；
  3. **锁等待后重验**：获取持久化文件锁后、执行最终落盘前，再次重新采样当前时间，若已达开赛时间则以 `KICKOFF_REACHED_DURING_LOCK_WAIT` 拒绝。
  严禁向已达开赛时间或完赛的赛事补发虚假赛前快照，杜绝倒填快照（Backdating）与时间旅行证据洗白。
- **开赛时间溯源冲突落盘硬阻断（Provenance Conflict Enforcement at Write Boundary）**：`utils/match_identity.validate_kickoff_provenance_consistency()` 在不可变赛前快照与赔率快照落盘边界严格强制执行；凡记录内部存在相互矛盾的赛程主张（例如已记录非直连第三方来源却声称 `OFFICIAL_NBA_VERIFIED`、或溯源声明时间与 Canonical 开赛时间冲突）者，一律返回 `(False, PROVENANCE_CONFLICT)` 并硬阻断快照落盘。无结构化溯源的历史遗留记录（`PROVENANCE_NOT_ESTABLISHED`）保持只读兼容，不得误杀。
- **第三方赛程提供商契约与安全操作门禁（Provider Contract & Operational Gating）**：明确分类公开 ESPN Scoreboard 接口为第三方非官方、未授权公开端点（`PROVIDER_TYPE_ESPN_THIRD_PARTY`、`UNSUPPORTED_PUBLIC_ENDPOINT`、`PROVIDER_AUTH_UNVERIFIED`）；在未获得操作者或提供商显式自动化生产授权前，系统实施安全默认门禁（`nba_schedule.ENABLE_NBA_SCHEDULE_NETWORK = False`，操作状态暴露 `DISABLED_PENDING_AUTHORIZATION`），阻止自动化刷新发起未经授权的网络轮询；离线回归、缓存观测、足球及篮球彩票基础市场完全不受影响。
- **严格 NBA 联赛身份校验与误导性子串阻断**：赛程载荷解析严格基于联赛 UID 路径分段（`"s:40"` 与 `"l:46"`），彻底消除 `"s:40~l:46"` 缺省回退漏洞；显式拦截 WNBA（`"l:59"`）、缺失 UID、误导性子串（如 `l:460`）、矛盾联赛元数据、缺失球队 ID 及相互冲突的重复事件 ID。
- **赛程观测新鲜度、真实时空元数据与部分日期抓取分类**：网络抓取显式记录 `request_started_at` 与 `response_received_at`；命中缓存时暴露 `cache_hit=True` 与 `observation_age_seconds`，严禁在命中缓存时用当前时间刷新行内 `observed_at`；多日期抓取遇部分日期失败时，显式归类为 `PARTIAL_DATE_FETCH`，禁止静默掩盖部分缺失。

---

### 4.31 快照捕获时间权威、二元契约完整性、公共网络默认拒绝与 NBA 证据核对

- **预提交捕获时间权威与时钟源解耦（Precommit Capture-Time Authority）**：快照持久化持久层以 `get_beijing_now()` 作为最终捕获资格的时间权威。调用方显式传入的逻辑时间 `now`、刷新启动时间 `refresh_started_at` 与实际物理时钟（或测试时钟注入 `override_beijing_now()`）三者均必须独立通过开赛门禁校验：
  - 调用方显式传入的 `now` 仅作为快照元数据 `generated_at` / `captured_at` 的逻辑参考，**绝不能**免除、短路或绕过决策时、模型评估后与锁获取后的真实时钟重验；
  - 生产物理时钟与隔离测试时钟严格隔离，测试中必须通过显式确定性上下文管理器 `override_beijing_now()` 注入时间，严禁依赖系统当前自然时间或未闭合生成器；
  - 任何时间权威到达或跨越开赛时刻（`>= kickoff_dt`）的快照请求必须全部 fail-closed 拒绝落盘。
- **快照捕获结果二元解构真实契约（True Two-Element CaptureResult Contract）**：
  - `CaptureResult` 严格继承 `tuple` 并保持长度为 2（`len(result) == 2`），完美支持 `snapshot, created = result` 二元解构，`result[0]` 对应 `snapshot`，`result[1]` 对应 `created`；
  - 状态分类码通过属性 `.classification`、`.reason` 与 `.status` 暴露，**严禁声称或使用** `result[2]` 下标访问（元组下标越界将抛出 `IndexError`）；
  - 赛前赔率快照落盘函数 `odds_snapshots.record_odds_snapshot()` 的返回契约为 `dict | None`（成功持久化返回完整 `dict`，去重、重放或拒绝返回 `None`），**绝不返回** `(None, False)` 之类的二元元组。
- **公共赛程获取入口默认拒绝网络（Default-Deny Schedule Networking at Public Boundary）**：
  - 公共函数 `nba_schedule.fetch_nba_schedule_observations` 参数签名必须设为 `allow_network: bool = False`；
  - 省略网络权限参数调用、模块默认配置与日常刷新入口均默认拒绝（`OMITTED_NETWORK_PERMISSION = DENY`，`MODULE_DEFAULT_FALSE = DENY`）；
  - 拒绝时直接返回 `status = "disabled_pending_authorization"` 及 `PROVIDER_AUTOMATED_USE_UNAUTHORIZED` 错误码，严禁触碰底层 HTTP 网络客户端；
  - 严格区分三项独立权限维度：`PROVIDER_AUTOMATED_USE_PERMISSION`（第三方提供商使用授权）、`APPLICATION_NETWORK_ENABLEMENT`（应用网络开关）与 `REAL_RUNTIME_WRITE_AUTHORIZATION`（本地生产存储写入授权），不得互相替代或混淆。
- **赔率快照查询语义与真实数据对账（Odds History Query Semantics & Reconciliation）**：
  - 严格区分按快照 ID 单条读取（`get_odds_snapshot(snapshot_id)`）与按比赛 ID 查询历史序列（`get_odds_history_for_match(match_id)`）；
  - 严禁将 `match_id` 误传入 `get_odds_snapshot()`，严禁在遍历 `store["snapshots"]` 字典时将键字符串误判为缺失快照；
  - 生产事实对账证明：`500j-2026-11-13-4306` 至 `4309` 四场 NBA 赛事在真实存储中每场均完整保留 1 条不可变赛前赔率历史记录。
- **NBA 时序库存五分类无缝对账（NBA Temporal Inventory Mutual Exclusivity）**：
  - 待赛 NBA 赛事（`stored_upcoming`）必须按开赛时间已知性与自然日严格拆分为五个互斥且完备的集合：
    1. `VERIFIED_FUTURE_KICKOFF`（开赛时间已知且在当前时钟之后）；
    2. `VERIFIED_PAST_KICKOFF`（开赛时间已知但在当前时钟之前）；
    3. `UNKNOWN_KICKOFF_FUTURE_DATE`（开赛时间未知但比赛自然日在当前日期之后）；
    4. `UNKNOWN_KICKOFF_CURRENT_DATE`（开赛时间未知但比赛自然日为当前日期）；
    5. `UNKNOWN_KICKOFF_PAST_DATE`（开赛时间未知且比赛自然日在当前日期之前）。
  - 开赛时间未知（`kickoff_time_known == False` 或 `time == '00:00'`）的赛事**严禁**被归为未来开赛；
  - 24 场存储待赛 + 14 场已开赛（live）+ 15 场已完赛（finished）必须严格对账至 53 场 NBA Canonical 总数，零遗漏零重叠。
- **进程内内存 TTL 缓存边界（Process-Local In-Memory TTL Cache）**：
  - `nba_schedule` 的赛程缓存属于纯粹的 Python 进程内全局字典（`_SCHEDULE_CACHE`），生命周期受限于进程运行时，带有 300 秒 TTL；
  - 严禁将其描述为持久化磁盘缓存；缓存命中保留原始观测时间戳 `observed_at`，仅暴露 `observation_age_seconds`。

### 4.32 运行时证据完整性、快照时间戳保真与时序状态分离

- **快照证据时间戳保真（Snapshot Timestamp Truthfulness）**：
  - 新创建快照的真实物理证据时间戳（预测快照的 `generated_at`、赔率快照的 `captured_at`）必须**唯一且权威地源于执行物理/测试捕获的时钟**（`get_beijing_now().astimezone(BEIJING_TZ)`），**严禁**被调用方显式传入的逻辑时间 `now` 所覆盖、伪造或回拨；
  - 严格区分五个时间维度：`caller_logical_now`（调用方传入的逻辑业务时戳）、`actual_model_completion_time`（模型计算完成物理时间）、`actual_odds_observation_time`（赔率获取物理时间）、`actual_snapshot_precommit_time`（快照持久化前物理时间）与 `refresh_started_at`（批次刷新启动时间）；
  - 调用方传入的 `now` 仅用作前置合法性与业务时序约束（`caller_now < kickoff_dt`），绝不得将调用方逻辑时间写入快照作为证据生成时间；
  - 离线单元测试必须通过 `@contextmanager` 机制 `with override_beijing_now(...)` 注入受控的确定性物理时钟，严禁通过传参 `now=...` 试图伪造底层物理生成时间。
- **快照返回契约与幂等去重语义（Return Contracts & Idempotency）**：
  - `CaptureResult`：严格为 2 元素元组 `(snapshot, created)`，访问 `result[2]` 确定性抛出 `IndexError`；
  - `record_odds_snapshot`：返回类型为 `dict | None`。当观察到市场赔率未发生变动（连续重复观察或幂等重放）时，必须**返回 None**（而非既有记录字典），仅当本次调用切实新增并落盘了新快照时才返回快照字典。
- **生命周期状态的三重正交语义（Three-Way Separation of Lifecycle Status）**：
  - `STORED_STATUS`（落盘事实状态）：数据库/文件中静态存储的原始字段（`stored_live`、`stored_finished`、`stored_upcoming`），未经最新外部数据源确认前，**严禁**直接等同于现实物理世界的比赛进行状态；
  - `DERIVED_TEMPORAL_STATUS`（时序推导状态）：依据物理时钟与开赛时间纯函数计算的显示状态（如开赛已过 2 小时推导可能进入 live/finished），该状态仅供展示，**绝不得用于触发结算**或改写存储；
  - `SOURCE_CONFIRMED_FINAL_STATUS`（源确认终态）：由外部数据提供商明确给出比分、结算标志或完赛标志的状态，只有此类状态才能执行结算与模型评估。
- **CI 与真实运行时数据的确定性解耦（CI Isolation from Private Runtime Datasets）**：
  - 所有跟踪于 Git 的自动化测试（包括 `tests/test_snapshot_contract_corrections.py`）**严禁直接断言依赖未受跟踪的本地真实私有文件**（如 `data/daily_matches.json`、`data/odds_snapshots.json`）及其固定条目数（如固定的 53 场、24 场待赛或特定日期）；
  - 核心逻辑、算法和契约必须在基于 `tmp_path` 的确定性合成数据上进行全面验证；
  - 针对真实生产数据的诊断与审计必须隔离在本地只读脚本中（如 `reports/` 下），由操作者按需显式调用，不得作为 CI 门禁一部分；
  - 真实物理文件的 SHA-256 哈希值在报告中必须完整真实记录，严禁截断后凭空补全。

### 4.33 BALLDONTLIE NBA 赛程集成、凭据治理与赛前预测闭环契约

- **BALLDONTLIE 数据源身份与分类（Documented Third-Party Schedule Provider）**：
  - 数据源标识：`provider = "balldontlie_nba_games"`，`provider_type = "DOCUMENTED_THIRD_PARTY_NBA_SCHEDULE_API"`，端点类型为 `DOCUMENTED_AUTHORIZED_SOURCE`；
  - 严格区分第三方文档化 API 与 NBA 官方 CDN（`nba_official_schedule`），**严禁**为 BALLDONTLIE 赋予 `OFFICIAL_NBA_VERIFIED` 状态，验证通过后仅赋予 `SCHEDULE_PROVIDER_VERIFIED`；
  - 严禁将未经授权的公开 ESPN 抓取作为隐藏回退通道。
- **凭据管理与零泄露硬约束（Credential Boundary & Secret Redaction）**：
  - 凭据配置：通过安全环境变量 `DSL_BDL_API_KEY` 读取，严禁在代码、日志、异常栈、诊断报告或 CI 产物中明文硬编码或打印 API Key；
  - 严格遵守 Default-Deny 网络守卫：`allow_network=False` 时确定性返回 `disabled_pending_authorization`；
  - 缺少凭据时：当 `allow_network=True` 但未配置 `DSL_BDL_API_KEY` 时，确定性返回 `disabled_missing_credentials`，拒绝码为 `PROVIDER_CREDENTIALS_MISSING`，绝不盲目外发无效网络请求。
- **频控配额与重试边界（Rate Limiting & Bounded Retries）**：
  - BALLDONTLIE 免费层级硬性限制为 5 req/min；
  - 赛程请求必须支持日期批量查询（单次请求携带多个 `dates[]` 参数，覆盖北京日与北美对应日），避免逐场逐日轮询；
  - 遭遇 HTTP 429 时采用有界重试（最多 2 次指数退避），绝不无限循环重试；
  - 进程内全局缓存带有 90 秒 TTL，命中时严格保留原始 `observed_at`。
- **30 支 NBA 球队显式编码映射与 ID 隔离（30-Franchise Identity Mapping & Namespace Isolation）**：
  - 显式一一映射 BALLDONTLIE 数字 ID（1 到 30，严格按地理城市字母序）至规范队名与三字码；
  - 标识符格式为 `bdl:<id>`，与 `espn:<id>`、`nba:<id>` 完全隔离，严禁将不同源的数字 ID 混用；
  - 严格保持主客方向：`home_team` 为主，`visitor_team` 为客，方向反转或不匹配时坚决 fail-closed。
- **严格开赛时间补全边界（Time-Only Canonical Enrichment）**：
  - 赛程源仅作「开赛时间（time-only）补全」，绝不引入新赛事、绝不改动比赛 ID、队名、主客、比分、盘口赔率与结算；
  - 只有在比赛未开赛（`now < kickoff_at`）且状态为 `scheduled` 时才允许补全；开赛后一律拒绝并归为 `POST_START_UPDATE_REJECTED`；
  - 时间补全后 `kickoff_verification_status` 记为 `SCHEDULE_PROVIDER_VERIFIED`，溯源记录完整的提供商、外部赛事 ID 与 UTC 原始时间戳。
- **独立赛前预测与完赛结算流转（Isolated Pregame & Settlement Closure）**：
  - 赛前预测快照捕获必须满足：`canonical_fixture_exists`、`market_eligible`、`identity_unambiguous`、`schedule_time_verified`、`generated_at < kickoff_at`；
  - 真实生产刷新需要操作者明确的单次授权；未获授权时报告 `REAL_NBA_REFRESH_EXECUTED = NO` 与 `REAL_RUNTIME_REFRESH_AUTHORIZATION = NOT_GRANTED`；
  - 完赛结算只接受带有真实全场比分（`score.ft`）的 `finished` 赛事，未完赛赛事状态保持 `RESULT_PENDING`。

---

### 4.34 BALLDONTLIE 完整分页、进程内频控与真实捕获验收

- **完整性必须显式证明**：Games 查询固定日期过滤与 `per_page`（1–100，默认 100），
  遍历 `meta.next_cursor` 至明确结束；拒绝畸形/循环游标、冲突提供商 ID、后页故障。
  失败报告 `PAGINATION_INCOMPLETE`，**不得用不完整窗口补全 Canonical 时间**。
  返回页数、原始/去重数量、冲突 ID、剩余游标及失败原因，HTTP 200 不代表完整。
- **Free 层每分钟 5 次**：同一进程所有分页/重试/独立调用共享至少 12.1 秒请求间隔；
  可调大不可调小。默认最多 10 请求/120 秒，每页 429 最多重试 2 次，尊重秒数/HTTP 日期
  `Retry-After`，超预算失败退出。401/403 不重试；缓存命中不耗网络配额，清缓存不重置限流。
  **进程内限流不保证多个进程共享账户的全局配额**，不得声称分布式限流。
- **生命周期必须使用规范状态**：只有显式 `status_state = scheduled` 可成为待赛证据；
  未知、延迟、中止、延期、取消或矛盾状态不能升级。展示文字 `status` 不可替代它。
  BDL 已补全时间不能被市场时间静默覆盖；正常刷新新建预测前仍需本轮有效排期绑定。
  溯源保持 `balldontlie_nba_games` / `SCHEDULE_PROVIDER_VERIFIED`，严禁冒充 NBA 官方。
- **真实刷新与开发验收分离**：隔离临时存储与确定性时钟上走真实 `scraper.refresh()`；
  不可通过中途手改 Canonical 文件伪装集成成功。真实写入必须独立批准仓库、部署最终 SHA、
  绝对 DATA_DIR、仅一次正常刷新、提供商、七库写入范围、禁止自动重跑和禁止 Canonical 对账。
  无批准记 `NOT_EXECUTED_AUTHORIZATION_REQUIRED`；没有实际耐久赛前快照不得声称真实捕获成功。
- **账户与证据边界**：有 Key 不等于账户访问已验证、条款合规、网络许可或生产写入授权；
  缺失凭据记 `BLOCKED_CREDENTIALS`。历史报告/四份评审证据缺失只能如实记 `NOT_AVAILABLE`，
  不得制造其摘要。详见 `docs/nba-schedule-provider.md`。

---

### 4.35 Flask 只读启动与 HTTP 写边界

- **取代旧 GET 物化说明**：所有页面/API GET/HEAD 不新建快照、不写球队库；请求局部只读档案上下文不得污染共享缓存。正常 refresh 仍负责赛前持久化，模型数学不变。
- **默认全部关闭**：`DSL_RUNTIME_WRITES_ENABLED=false`、`DSL_BACKGROUND_REFRESH_ENABLED=false`、
  `DSL_LOCAL_UI_REFRESH_ENABLED=false`；DEBUG=False/reloader 不能替代显式启用，后台线程须同时满足两个开关。
- **启动器默认只读、`--refresh` 才激活**：`start.bat` / `start.sh` 必须把两个开关**显式设为 false**，
  `start.bat --refresh` / `./start.sh --refresh` 只为本次启动同时置为 true；未知参数只提示、不激活；
  该激活是**持续到进程结束**的写能力，**不是**一次性生产批准，进程内每次 `POST /api/refresh`
  仍需操作者当下授权；首次缺 `data/daily_matches.json` 时只有 `--refresh` 才执行
  `python -m utils.scraper`，只读启动以非零退出并给出可操作提示；脚本**从不**设置
  `DSL_BACKGROUND_REFRESH_ENABLED`。该行为由 `tests/test_runtime_refresh_authority.py`
  在沙箱中真实执行启动脚本回归，改动须同步测试。
- **操作状态由后端派生**：`/api/status.runtime` 是权威来源，`mode` 为
  `READ_ONLY_APPLICATION` / `LOCAL_REFRESH_AVAILABLE` / `TOKEN_REQUIRED`，
  `operating_state` 另含 `REFRESH_IN_PROGRESS` / `REFRESH_COMPLETED` / `REFRESH_FAILED`
  （来自 `.refresh_state.json`）。前端按钮与轮询只呈现后端结论，不是授权边界；
  `REFRESH_COMPLETED` 不等于七库事务快照。
- **POST 受控（主写开关总门）**：GET refresh 返回 405；POST 一律先要求
  `DSL_RUNTIME_WRITES_ENABLED=true`，否则 403 `RUNTIME_WRITES_DISABLED`——回环地址与
  `X-Requested-With` / `Sec-Fetch-Site` / Referer / Origin 等浏览器可伪造头**不构成**操作者授权。
  通过校验后仍分两路：程序化调用必须携带与服务端非空 `DSL_RUNTIME_WRITE_TOKEN` 恒定时间匹配的
  `X-Refresh-Token`（否则 403 `REFRESH_AUTHORIZATION_REQUIRED`）；本地 Web UI 通道只在
  **主写开关与 `DSL_LOCAL_UI_REFRESH_ENABLED` 同时显式开启**且回环同源上下文成立时免令牌，
  浏览器 bundle 与 URL 参数不得携带持久化凭据。令牌不得进入 URL、日志、报告或前端产物。
- **提供商网络只认显式开关**：`DSL_ENABLE_NBA_SCHEDULE_NETWORK` 仅取显式环境变量，默认 false；
  不得从「本地 UI 开关 + 凭据存在」推导授权（环境变量组合不能替代操作者批准）。
- **软件能力不等于操作批准**：真实启动、提供商只读请求、一次真实广域刷新分别授权；旧停止许可不授权重启。广域 refresh 可影响全部七库，不能借单场批准执行。
- **修改源码前先查运行实例、reloader、计划任务与刷新代标记**；未经许可不停止/启动进程。真实库变动须停止写能力操作并披露，不回滚、不修数、不抹除历史事件。
- 详见 `docs/runtime-readonly.md`；旧设备证据仍只报 NOT_AVAILABLE，Canonical 归并仍 NO-GO。

---

### 4.36 显式单场 NBA 赛果绑定

- `tools.nba_confirmed_result` 默认离线预览；既有 BDL 赛事 ID 必须在 Canonical 集合中唯一，
  历史预测、Canonical、官方 NBA 与 BDL 的双方球队映射、主客方向、UTC 开球必须全部一致。
- 两源必须明确 Final 且整数比分一致，NBA 平局终场拒绝；不得借此修改 `same_event()`、
  彩票编号、主客、赔率或 Canonical 归属；自动核对不得伪称 HUMAN_REVIEWED。
- 真实执行另需操作者批准精确 SHA、DATA_DIR、证据和预览摘要、单场三库范围及仅一次。
  软件写开关/摘要不是批准；上轮网络或刷新许可不可复用。其余四库必须字节不变。
- 执行复用 OS 刷新锁、快照锁、代标记、生命周期、结算与评估函数；写前验证当前七库摘要，
  不校准、不生成新预测、不广域刷新、不自动重试/回滚；部分失败显式 FAILED。
- 详见 `docs/nba-confirmed-result.md`。生产身份修复与 Canonical 归并仍受原有签名治理，
  本入口仅接收与已存赛事身份严格一致的确认赛果，不提供修复旁路。

---

### 4.37 加时赛果防护、通用赛事绑定与同批执行

- **常规时间平局不是终场**：`period == 4` 且两源比分相同时一律
  `REGULATION_TIE_NOT_FINAL` 拒绝；`period >= 5` 但任一来源未明确 Final 时
  `OVERTIME_IN_PROGRESS` 拒绝。绝不把平局自动转成终场比分，绝不估算或补齐加时得分。
  被拒绝的平局候选（如 500lq 的 110-110）只作为诊断证据留存，不得升级为赛果。
- **终场文字必须识别加时写法**：终场权威码是官方 `gameStatus == 3`；`gameStatusText`
  接受 `Final` 与 `Final/OT` / `Final/2OT`（正则 `Final(?:/[0-9]*OT)?`）。真实官方加时页
  写作 `Final/OT` 而非 `Final`，仅按字面 `Final` 匹配会把已确认加时终场误判为
  `OVERTIME_IN_PROGRESS`（真实数据已暴露此缺陷并修正）。进行中文字（`Q4` / `OT1` /
  `Halftime` / `End of Q4`）与畸形文字一律拒绝，不得放宽 `gameStatus == 3` 与逐节对账。
- **逐节对账是硬门禁**：两源 `period` 必须同为不小于 4 的整数且一致；官方 `periods`
  数组（前四节 `REGULAR`、加时 `OVERTIME`）与 BDL `q1..q4`/`ot1..ot3` 必须各自加总
  等于该源总分。缺节、类型错误、加总不符分别拒绝（`PERIOD_STRUCTURE_REQUIRED` /
  `PERIOD_MISMATCH` / `PERIOD_DATA_INCOMPLETE` / `PERIOD_SCORE_RECONCILIATION_FAILED`）。
  结果溯源必须记录 `final_period` 与 `overtime`。
- **通用身份锚定**：球队身份以 Canonical 队名为锚，经 30 队显式映射同时核对 `nba:` 与
  `bdl:` ID 及官方 tricode；不得硬编码特定对阵。官方引用 URL 必须由锚定队码与官方
  赛事 ID 构造（`https://www.nba.com/game/<away>-vs-<home>-<gameId>`），任意域名、
  错误队码、错误赛事 ID、附加查询串一律 `OFFICIAL_REFERENCE_MISMATCH`。
- **同批多场单一引擎**：计划格式为 `targets` 列表 + 共享 `store_hashes` / `generation` /
  `write_scope` / `preview_sha256`；单场是同批一场的特例。同批目标不得重复
  （`DUPLICATE_TARGET`）。一次明确批准可覆盖**事先完整可见**的目标集合；
  对单场的批准绝不延伸到其余场次，旧回执与旧授权不可复用。
- **一次执行 = 一次锁段 = 一次代号递增 = 一份回执**；整批预检（快照摘要 + 身份不变）
  先于任何写入，任一目标失配即零写入失败。部分失败写 FAILED 并在回执列出已完成目标，
  不自动重试、不回滚、不隐藏失败；跨文件仍非事务。
- 其余约束（§4.36 的三库写范围、其余四库字节不变、不广域刷新、不 Canonical 归并、
  自动核对不得伪称 HUMAN_REVIEWED）全部不变。

---

### 4.38 真实历史实力与隔离影子模型 V2

- **生产模型不变**：`basketball-margin-1` 的数学、`config.MODEL_VERSIONS`、`same_event()`、
  `normalize_competition_number()`、Canonical ID 与彩票编号**一律不改**。
  `basketball-margin-2-shadow` 是严格隔离的实验候选，`production_model_unchanged=True`、
  `writes_production_stores=False`；不替换生产版本、不改写历史快照/结算、
  不从 HTTP GET 物化影子预测、不未经批准更新生产球队库。
- **真实历史采集**：`utils.nba_history` 复用 `nba_schedule` 的 30 队映射与进程内共享频控，
  但用独立的带比分解析器。仅接受 `status_state==final`、非延期、整数非负比分、`period>=4`、
  主客不同、已知球队 ID、唯一身份、合法赛季与带时区 UTC 的比赛；冲突重复 ID 拒绝。
  默认拒绝网络、缺凭据 `disabled_missing_credentials`、分页不完整返回零条、绝不回退 ESPN/付费端点。
  凭据只从 `DSL_BDL_API_KEY` 读取，绝不进入源码/报告/参数/日志/Git。
- **时间完整性**：`source_observed_at` 是检索时刻，不证明历史预测时刻已观测；前瞻只用
  `scheduled_start_utc < cutoff` 的输入。回溯研究标注 `RETROSPECTIVE_WALK_FORWARD_RESEARCH`，
  不冒充原始实时快照，不倒填历史预测。
- **实力引擎**：`utils.nba_team_strength.compute_team_strength` 是确定性纯函数，共同先验
  `prior_elo=1500`、`K=20`、主场 Elo 加成 50、赛季过渡收缩 0.25；仅 `game_end_utc < as_of`
  的比赛更新，按时间升序、去重、拒绝平局。**不用队名哈希作为实力信号**。
  `average_point_differential` 是场均净胜分，**不是** possession-adjusted 净效率；
  `game_end_utc` 用「开赛+150 分钟+15 分钟×加时」估算（Free 无精确结束时刻，显式假设）。
  30 队全列出，`supported_team_count` 如实报告；空表/合成表不构成真实覆盖。
- **V2 概率契约**：保持 raw/display/market 三层语义；`0≤p≤1` 且 `home+away=1`；
  任一队 0 场 → `INSUFFICIENT_REAL_TEAM_DATA`，绝不伪造改进。参数为 documented 固定先验，
  **不从原始八场队列拟合**；未来拟合须用按时间切分的历史训练区间，禁止同日泄漏。
- **评估防泄漏**：走查回测按北京比赛日分块、扩张窗口（`as_of=D 当日 00:00`），
  `same_date_leakage=False`、`future_result_leakage=False`、`random_shuffled_cv=False`。
  指标始终在同一批合格比赛上计算。八场队列不支撑校准/盈利/正 EV 声明；
  前瞻 ≥100 场是未来目标，不自动创建周期性生产写入者。
- **只读对比工作流**：`tools.nba_model_comparison` 只读 `data/daily_matches.json` 与本地数据集，
  报告写 `reports/`，不写七库、不发起网络。真实采集须操作者单独批准提供商、赛季/日期范围、
  HTTP 预算、本机证据目的地、只读网络、不写运行库；无批准记 `NOT_EXECUTED_AUTHORIZATION_REQUIRED`，
  绝不以虚构实力替代缺失证据。详见 `docs/nba-model-v2-shadow.md`。

---

### 4.39 NBA 竞赛类型资格、真实前瞻门禁与获取完整性边界

- **常规赛资格按竞赛类型判定**：`utils.nba_history.classify_nba_competition()` 是确定性纯函数，
  优先级为显式 `season_type` → `postseason` 布尔 → `ist_stage` → 常规赛末日日期边界 → 默认常规赛。
  NBA Cup 小组赛与淘汰赛（除 Championship）**计入**常规赛战绩予以保留（`NBA_CUP_REGULAR`）；
  Championship（`NBA_CUP_CHAMPIONSHIP`）、Play-In（`PLAY_IN`）、Playoffs（`PLAYOFF`）**不计入**，
  排除但保留原始证据。未知 `season_type`、无法识别的 `ist_stage`、自相矛盾分类一律 fail closed
  （`UNSUPPORTED_COMPETITION` / `AMBIGUOUS_CLASSIFICATION`）。**不得**为凑 1230 场而任意删除比赛，
  **不得**改写原始比分或身份来满足赛季计数。
- **BALLDONTLIE Games 响应不含 `season_type` 字段**（它只是查询参数）；实际分类依赖
  `postseason` + `ist_stage` + 常规赛末日日期边界。`NBA_REGULAR_SEASON_END_DATES` 记录已文档化的
  常规赛末日（2025 赛季 = `2026-04-12`）；Play-In 落在该日之后且无 IST/postseason 标记。
  日期边界是**已文档化规则**，不是对提供商排序的假设。
- **1230/82 结构不变式是独立覆盖证明**：2025-26 常规赛合格集合必须满足 30 队 × 82 场 = 1230，
  每队恰好 82 场（`games_per_team_histogram == {82: 30}`）。该证明**不依赖**分页完成或游标排序，
  可独立认证 2025 常规赛窗口完整。`assemble_historical_dataset(regular_season_only=True)`
  分离合格/排除集合并保留 `excluded_competitions` 证据；`compute_team_strength` 与
  `walk_forward_backtest` 对 `regular_season_eligible is False` 的比赛防御性跳过并计数。
- **四个完整性属性互不等价**，不得混同：`CAPTURED_PAGE_CURSOR_CHAIN_CONTIGUOUS`（已捕获页连续）、
  `CAPTURED_RECORDS_VALID`（已捕获记录解析有效）、`CAPTURED_WINDOW_COMPLETE`（请求scope覆盖）、
  `PROVIDER_PAGINATION_COMPLETE`（提供商分页耗尽）。本地提供商契约**未文档化日期排序保证**，
  因此「最大捕获日期超出截止日」**不**足以证明未捕获尾页不含截止日内比赛；既有
  `cutoff_window_complete=true` 属过度声明，已更正。2026 进行中赛季无结构不变式且分页未完成 →
  覆盖 `UNRESOLVED`；整体 `HISTORICAL_CUTOFF_WINDOW_COMPLETE = UNRESOLVED`、
  `DATASET_COMPLETENESS = UNRESOLVED`。有界日期界定重抓需**新鲜操作者授权**，
  无授权记 `LIVE_REACQUISITION = NOT_EXECUTED`，**不得**为凑报告重试真实请求。
- **真实前瞻门禁**：`tools.nba_model_comparison.classify_fixture_eligibility()` 要求
  Canonical/球队身份已确立、主客方向已确立、带时区权威开赛时间已知、`prediction_as_of < verified_kickoff`。
  存储为 `upcoming` **不**等于真实前瞻。六类分离：`STORED_UPCOMING` / `VERIFIED_FUTURE_FIXTURE` /
  `STALE_STORED_UPCOMING`（开赛已过）/ `KICKOFF_UNKNOWN` / `IDENTITY_UNRESOLVED` /
  `POSTGAME_RETROSPECTIVE_COMPARISON`。只有 `VERIFIED_FUTURE_FIXTURE` 可作前瞻对比。
  `500lq` 显示第一位非已核验场地主队 → `DISPLAY_ORDER_UNVERIFIED`，方向未决，
  **绝不**自动交换主客、**绝不**自动归并反向候选、**绝不**未经单独授权改动生产 Canonical 状态。
- **对比语义三分类**：`PROSPECTIVE_SHADOW_COMPARISON`（权威开赛晚于 as_of）/
  `RETROSPECTIVE_MODEL_DIAGNOSTIC`（过期/历史，仅作诊断，**不**冒充实时赛前预测）/
  `PROSPECTIVE_COMPARISON_BLOCKED`（开赛未知或身份/方向未决）。**计算出 V2 概率不足以标记前瞻**。
  必备字段含 `provider_game_id` / `stored_status` / `derived_temporal_status` / `verified_kickoff` /
  `time_to_kickoff_seconds` / `home_away_binding_status` / `fixture_eligibility` /
  `comparison_classification` / `disqualification_reason`。
- **校正回测诚实修订**：走查回测保持按北京比赛日分块扩张窗口，`no_same_date_result_leakage` /
  `no_future_result_leakage` / `no_target_result_in_features` 必须为真，标注
  `RETROSPECTIVE_WALK_FORWARD_RESEARCH`，**不**冒充原始实时快照。V1/V2 必须在**同一批合格比赛**上对比，
  并报告固定 50% 与扩张主胜先验基线；历史无赔率时市场对照保持 `N/A`，**绝不**伪造历史 odds。
  数据集整体未认证时回测标注 **PROVISIONAL** 而非 accepted；既有研究值（1404 样本）作
  `SUPERSEDED_RESEARCH_ESTIMATES`，**不得**强行让新结果匹配旧值，V2 变差也如实报告。
- **有界消融不调参**：V1 冷启动 / V2-Elo-only / V2-Elo+form / V2-complete 在同一队列上对比，
  经 `v2_params` 隔离（`form_weight=0` 得 Elo-only；rest 参数置 0 得 Elo+form）。
  走查回测不传 `fixture_kickoff` → `_rest_days` 返回 `None` → rest 分量恒 0，
  故 Elo+form 与 complete 在回溯队列上指标相同；休息/背靠背贡献仅在已知开赛时刻的真实前瞻中激活，
  回溯研究无法度量，**如实陈述**。**不得**为提升报告而调参，**不得**把影子模型升级为生产。
- **红线不变**：`basketball-margin-1` 与 `basketball-margin-2-shadow` 数学不改、
  `same_event()` / `normalize_competition_number()` / Canonical ID / 彩票编号不改、
  七个受保护存储字节不变、历史快照/结算不可改写、生产 Canonical 归并仍 `NO-GO`。
  详见 `docs/nba-model-v2-shadow.md` 与 `reports/phase3x-r/`（本机工件）。

---

### 4.40 当前赛季窗口认证、提供商支撑前瞻门禁与不可变影子捕获

- **不得假设 `season_type=regular` 完整**：文档只说明省略 `season_type` 时返回全部非季前赛类型，
  未说明 `regular` 是否含计入常规赛战绩的 NBA Cup 比赛。历史窗口主分区**省略** `season_type`，
  由 `classify_nba_competition` 排除 Championship / Play-In / Playoffs / 季前赛；
  `season_type=ist` 分区只做子集核验并按 ID 去重，**不得**作为额外来源叠加计数。
  **不得**发送未文档化的 `postseason` 参数作为范围依据。
- **季前赛必须显式排除**：响应不带 `season_type`，早于 `NBA_REGULAR_SEASON_START_DATES`
  揭幕日（官方赛程 grounding）的无标记记录分类为 `PRESEASON`，排除但保留证据；
  新赛季接入前必须补充其揭幕日。
- **日期边界**：起始 = 揭幕日前一日；结束 = cutoff 在 UTC 与北京时区下的较晚日期；
  再按 `scheduled_start_utc < cutoff` 严格过滤。**不得**用可能在零点附近漏场的单一时区日期过滤。
- **网络需按精确规划单独批准**：`plan_history_window` 不联网并给出 `plan_sha256`；
  操作者须批准提供商、赛季、cutoff、起止日期、`season_type` 覆盖、`max_requests`（含重试与核验分区）、
  `per_page`、`max_elapsed_seconds`、≥12.1 秒间隔与只读用途。预算不够时报告限制，**不得**超额。
  缺凭据记 `BLOCKED_CREDENTIALS`；旧批准、旧规划摘要不可复用。
- **窗口认证 fail closed**：`certify_history_window` 只有全部分区游标耗尽、截止前全部确认完赛、
  无冲突、NBA Cup 核验无缺口、既有捕获全部被重新确认时才 `VERIFIED`；否则 `UNRESOLVED` 并列原因。
  对账冲突**并列保留**，绝不覆盖；**不得**用摘要重建缺失观测，**不得**以「最大日期超出 cutoff」推断完整。
- **前瞻门禁必须有提供商证据**：`VERIFIED_FUTURE_FIXTURE` 要求市场跟踪身份、唯一 BDL 绑定、
  `balldontlie_nba_games` / `SCHEDULE_PROVIDER_VERIFIED` 溯源且开赛一致、`as_of` 前 900 秒内的
  `scheduled` 且未延期观测、观测主客与存储主客完全一致、有效胜负盘与 `as_of < kickoff`。
  历史存储观测**不**证明当前仍按期；缺当前观测记 `SCHEDULE_STATUS_UNVERIFIED`，**不得**默认已排期。
  `as_of` 之后取得的观测**不得**当作 `as_of` 之前可得的信息。
- **影子工件只在本机且不可变**：`tools/nba_shadow_capture` 只写 `reports/` 或仓库外目录，
  `DATA_DIR` 内一律拒绝；按 `snapshot_identity` 独占创建，内容不同即 `SHADOW_ARTIFACT_IMMUTABLE`；
  **不得**写 `prediction_snapshots.json`、**不得**赛后重建或改写概率。提供商绑定只作用于内存副本。
- **前置门禁**：历史数据集 `REGULAR_SEASON_DATASET_CERTIFIED` 与 `CURRENT_SEASON_WINDOW_COMPLETE`
  均为 `VERIFIED`；`prediction_as_of <= generated_at < verified_kickoff`；V2 只用
  `game_end < prediction_as_of` 的真实完赛。任一缺失即 `REAL_PROSPECTIVE_SHADOW_SNAPSHOT = BLOCKED`，
  **不得**以合成夹具、回溯重建或新基础设施替代真实前瞻证据。
- **评估只读**：`evaluate_shadow_artifact` 按同一 Canonical ID + BDL 赛事 ID 连接、要求官方确认终场与
  工件摘要一致；**不**结算、**不**写库、**不**自动运行赛后写入者。≥100 场前瞻队列是未来目标，
  不得为累积样本创建周期性生产任务。
- **红线不变**：V1 数学与 `config.MODEL_VERSIONS`、`same_event()`、Canonical 身份、彩票编号、
  七个受保护存储均不改；V2 不升级生产；Canonical 归并 `NO-GO`。详见 `docs/nba-model-v2-shadow.md` 第九章。

---

### 4.41 篮球赛果投递诊断、来源缺失分类与 NBA 证据请求

- **唯一篮球完场来源是 `live_basketball` 即时列表**：赛事离开该列表后不存在篮球完场源；
  `wanchang` 解析器固定产出足球记录。generic 完赛源 `ok` **不**证明篮球目标被覆盖，
  `generic_finished_source_scope = FOOTBALL_ONLY` 时必须明确提出，不得用源健康总标志掩盖缺口。
- **投递状态七类互斥**（`utils.result_delivery.RESULT_DELIVERY_STATUSES`）：
  `NO_SOURCE_OBSERVATION` / `SOURCE_REQUEST_FAILED` / `SOURCE_RETURNED_EMPTY` /
  `SOURCE_FIXTURE_NOT_PRESENT` / `SOURCE_RECORD_PARSED_BUT_NOT_MATCHED` /
  `SOURCE_RETURNED_NON_FINAL_RESULT` / `SOURCE_RETURNED_CONFIRMED_FINAL_RESULT`。
  识别目标行只按既有 `same_event()`；跨源候选证据（`classify_cross_source_candidate`）只是
  **诊断**，`authoritative` / `is_approval` 恒为 false，不授权身份、赔率合并、入住或结算。
- **pending 选择口径**：仅统计有未结算赛前快照、且未 `is_finalized_match` 的篮球赛事；
  原因分为 `STORED_LIVE_WITHOUT_FINAL_RESULT` / `FINAL_RECORD_WITHOUT_VALID_SCORE` /
  `KICKOFF_PASSED_WITHOUT_FINAL_RESULT` / `UNKNOWN_KICKOFF_PAST_DATE` 等；
  开赛未到记 `not_yet_due`，无 pending 快照单独计数，**不得**与"缺口"混同。
- **NBA 结果路径必须先有既有提供商绑定**：`kickoff_provenance` 必须为
  `balldontlie_nba_games` + `SCHEDULE_PROVIDER_VERIFIED` + 唯一 `kickoff_source_event_id` +
  UTC 开赛一致；否则 `result_path = PRIOR_PROVIDER_BINDING_REQUIRED`
  （`evidence_request.state`），**不得**凭彩票编号、队名相似或推断补齐赛事 ID。
  绑定成立但未取回证据时 `AWAITING_EXTERNAL_CONFIRMED_RESULT_EVIDENCE`；证据请求列出
  NBA 官方页与 BDL Final/分节要求，且恒 `evidence_authorization = NOT_GRANTED`、
  `network_requests_performed = 0`。取得证据后仍走 §4.36/§4.37 的 preview + 独立 execute，
  **不得**在诊断模块内结算。
- **非 NBA 篮球不得套用 NBA 路径**：无已批准的竞赛兼容赛果源时
  `result_path.state = SOURCE_NOT_AVAILABLE`、`reason = NO_APPROVED_COMPETITION_COMPATIBLE_RESULT_SOURCE`、
  `nba_path_applicable = false`；`tools.nba_confirmed_result.bind_result` 必须以
  `PRIOR_PROVIDER_BINDING_REQUIRED` 拒绝，不得放宽验证器让非 NBA 赛事通过。
- **只读与输出边界**：`python -m tools.basketball_result_delivery --data-dir <DIR>` 仅消费本地存储与
  进程内源观测，恒报 `writes_performed = 0`；输出路径落在 `DATA_DIR` 内一律拒绝；
  `/api/status.source_health.result_delivery` 只给摘要（`sample_targets`、`truncated`），
  完整目标清单留在 CLI 报告。缺少观测时如实报 `NO_SOURCE_OBSERVATION`，不得编造 status。
- **真实闭环仍需单独授权**：诊断通过不等于真实赛果已获取；外部证据请求、真实绑定与生产写入
  各自需要独立批准，未获授权时 `REAL_NBA_POSTGAME_CLOSURE` 保持 BLOCKED。
- **赛果验证等级不得混称**：`SOURCE_RETURNED_CONFIRMED_FINAL_RESULT` 只对应
  `SOURCE_REPORTED_FINAL`（单一即时源报告），**不得**表述为
  `INDEPENDENT_OFFICIAL_RESULT_VERIFIED` 或 `FULL_TWO_SOURCE_RESULT_VERIFIED`；
  后两者只能来自 §4.36 / §4.37 的 NBA 官方页 + BDL 严格双源核对。
  文档中的绑定状态同样不得互换：已绑定 → `AWAITING_EXTERNAL_CONFIRMED_RESULT_EVIDENCE`；
  未绑定 → `PRIOR_PROVIDER_BINDING_REQUIRED`。

---

### 4.42 可复用 NBA 赛果证据工作流

- **唯一入口与默认离线**：`python -m tools.nba_result_workflow` 提供
  `select` / `plan` / `acquire` / `preview` / `run`；除 `acquire`/`run` 的显式
  `--allow-network` 外，**不得**发起任何外部请求。`select`、`plan`、`preview`
  必须只读、离线、零写入运行库。
- **网络授权是每次显式的范围**：`--allow-network` 必须与
  `--max-requests`、`--max-targets`、`--allowed-provider`、`--max-cost` 一起使用；
  默认 `max_requests=0` 即 `NETWORK_AUTHORIZATION_REQUIRED`。软件开关不是操作者批准；
  一次批准不得延伸到新的目标集合或新的时间窗。
- **请求控制**：无自动重试；BDL 起始间隔 ≥ 12.1 秒，官方页 ≥ 1 秒；不访问付费端点、
  不订阅、不注册、不超授权成本；`--max-cost` 必须为 0 或经单独批准。
- **失败诊断必须留存**：一旦发起过请求，任何终止路径都必须保留 `requests`
  （endpoint、`started_at`、`observed_at`、HTTP 状态或脱敏异常类型）与
  `requests_performed`；发现页首次失败还必须给出 `first_request`，并写入
  `runs/<run_id>.json`。不得只返回原因字符串，不得保留响应正文或凭据。
- **调度裕量**：BDL pacing 使用单调时钟，并在 12.1 秒下限之上增加
  `PACING_MARGIN_SECONDS = 0.25` 的调度裕量；报告必须同时给出名义下限与
  `effective_bdl_pacing_seconds`。裕量只放大间隔，不得缩小既有下限。
- **证据留存**：原始官方页 HTML、BDL 原始 JSON、赛程发现页原始 HTML 及其 SHA-256
  必须保存到 `reports/result-evidence/`（或显式外部目录）；清单必须记录 provider、
  endpoint、`started_at`、`observed_at`、HTTP 状态、字节数、SHA-256、目标 match id、
  provider game id 与代码 SHA。**不得**保存凭据，也不得把证据写入 `data/`。
- **输出路径边界**：`--output`、`--evidence-dir` 及所有写入目标必须在任何操作前校验；
  解析相对路径、`..`、符号链接、Windows junction 与硬链接别名；拒绝写入 `DATA_DIR`、
  七个受保护存储、`.refresh_state.json`、凭据文件，以及会覆盖 `manifest.json` /
  `preview.json` / `preview-targets.json` / `runs/` / 原始证据的保留路径。
- **凭据先检查后落盘**：赛程发现页、官方比赛页、BDL 响应、缓存原始响应在持久化或
  复用前必须检查是否含凭据；命中即失败关闭，不保留污染字节、不删除既有证据、
  不在 stdout/stderr/异常文本/清单中输出凭据。不得用真实凭据做测试。
- **目标数量边界一致**：自动选择与显式 `--target-match-id` 都必须受 `max_targets`
  约束；显式集合超限必须在任何网络请求前以 `TARGET_LIMIT_EXCEEDED` 拒绝，
  重复显式 ID 去重并记录；不得为提高上限而修改 `MAX_TARGETS_LIMIT`。
- **缓存观测时间完整**：缓存必须保留原始 `source_observed_at`、`official_observed_at`、
  `bdl_observed_at`、`cache_reused_at`、`evidence_validated_at` 与文件摘要；
  缺失/不一致时拒绝缓存，**不得**用当前时间代替历史观测时间；不得静默覆盖已有原始证据。
  预览必须使用当前选择的确切目标集，不得消费无关或陈旧 manifest 条目。
- **官方发现日**：`BEIJING_MATCH_DATE_MINUS_ONE` 仅在 UTC 开球小时 `<08:00` 或
  `>=16:00` 视为 `SAFE`；`08:00–16:00` 视为 `AMBIGUOUS`，必须由操作者显式
  `--official-date` 或 `--official-game-id` 解析，不得猜测或静默增加发现请求。
- **校验只复用既有验证器**：逐目标校验必须调用
  `tools.nba_confirmed_result.bind_result`（官方页 + BDL + 快照 + 主客 + 开球 +
  逐节对账），**不得**另建第二套结算/验证器。批量预览必须调用
  `preview_batch`，拒绝目标必须保留精确原因且不得静默进入 accepted 集。
- **缓存只复用已验证证据**：命中缓存必须校验 manifest 状态、快照摘要、BDL 赛事 ID
  与原始文件 SHA-256；任一不符即重新获取（在授权预算内）或失败关闭。陈旧预览由
  既有 `execute` 的代号/七库摘要/预览摘要校验拒绝。
- **执行仍只有一条路径**：工作流只产出 `preview-targets.json` 与 `preview.json`；
  真实写入必须另获批准并使用 `tools.nba_confirmed_result --execute`，
  仅允许 `daily_matches.json` / `settlements.json` / `evaluation_rows.json`，
  其余四库字节不变；不得自动执行部分批次。
- **联赛边界**：非 NBA 篮球（WNBA、德篮甲、欧篮联、西篮甲、巴西 LDB 等）不得使用
  NBA 官方/BDL 工具；足球 `wanchang` 是独立结果源，历史抓取需单独授权。
- **不作为后台任务**：不得新增调度器、常驻后台刷新或无人值守写入；
  每日流程由操作者按 `docs/daily-operations.md` 显式执行。
- **回归**：`tests/test_nba_result_workflow.py` 覆盖离线默认、预算/频控、凭据不泄露、
  官方 game id 发现、证据留存、加时对账、身份拒绝、批量预览、缓存复用与陈旧运行拒绝。

---

### 4.43 足球历史赛果复用入口

- **唯一入口与默认离线**：`python -m tools.football_result_workflow` 提供
  `select` / `acquire` / `preview` / `run`。`select` 与 `preview` 只读、离线、零写入；
  `acquire` 必须显式 `--allow-network` 且同时给出 `--date` 与 `--max-requests`，
  每个日期最多一次请求，无自动重试，`--max-cost` 恒为 0。
- **复用既有源适配器**：采集只调用 `utils.fetcher_500.fetch_finished_matches(date)`，
  不新建第二套 HTTP 抓取器；解析仍由既有 `_parse_wanchang` 完成。
- **行位置 ID 不是 Canonical 身份**：`500w-...-<n>` 是行位置派生、跨批次不稳定，
  **绝不**写入 Canonical ID、结算或评估引用。源行只能按
  `(sport, date, home, away)` 精确匹配既有 Canonical 记录。
- **主客反向不自动交换**：源行与 Canonical 恰好主客互换时只报
  `ORIENTATION_CONFLICT`；不得交换 `home` / `away`、不得交换赔率、不得自动合并。
- **歧义与冲突失败关闭**：同一队对匹配到多条 Canonical 记录时
  `AMBIGUOUS_CANONICAL_MATCH`；重复源行、互相冲突的源比分、与既有终场比分冲突
  分别拒绝并保留证据；不得任选一条继续。
- **只读预览**：`preview` 只产出候选、拒绝原因、`settlement_id` / `evaluation_id`、
  generation、七库摘要与 `preview_sha256`；不得写入任何受保护存储，不得调用
  `settle_snapshot` 或物化评估。结算执行仍须另行授权，并复用既有生命周期、
  结算与评估机制，不得另建足球结算引擎。
- **证据边界**：获取的解析行与清单写入 `reports/football-result-evidence/` 或显式
  外部目录，必须记录 provider、endpoint、`started_at`、`observed_at`、行数、
  代码 SHA 与文件 SHA-256；不得写入 `data/`，不得保存凭据或响应正文中的密钥。
- **非 NBA 篮球不适用**：本入口只处理足球；WNBA、德篮甲、欧篮联、西篮甲、
  巴西 LDB 等不得套用本入口或 NBA 官方/BDL 工具。
- **回归**：`tests/test_football_result_history.py` 覆盖精确匹配、反向拒绝、
  歧义拒绝、无快照、已结算、重复/冲突源行、非终态/非法比分、只读预览与
  无网络授权零请求。

---

### 4.44 跨源编号形态对应与准入级重复守卫

- **观测结论（PARTIAL，绑定当时数据集）**：四位编码式编号（`6301`）的首位是星期
  token，与展示式（`周六301`）解析到同一编码式。在 2026-11-29 的数据集上：
  四位编号记录 437/437、展示式记录 131/131 符合 §4.13.3 分组日规则（开赛
  ≤11:30 → 前一日 token；≥14:00 → 当日 token；(11:30, 14:00] 区间不可判定），
  并观测到 123 对 `500j <d><rest>` 与 `500lq 周<d><rest>` 同日期共现（全部主客互换
  或拼写变体）。**同日同序号不同前缀是真实不同事件**（实测 159 组，如
  `1001` 与 `2001`）——**永不**对四位编号统一剥离首位，**永不**在运行时路径改写
  `normalize_competition_number()`。形态对应是**候选级信号**，不是身份相等；
  合并仍 `NO-GO`，取得官方编号规则文本前不得升级。
- **准入级重复守卫（`utils.scraper._admit_market_candidates`）**：仅对**首次出现**
  且自带原始编号的候选执行；复用既有 `classify_cross_source_candidate`
  （不得另建第二套解释器）。触发条件从严且全部满足：同运动同日期、
  `numbers_comparable`、`numbers_agree is True`、结论 ∈
  {`CANDIDATE_SAME_EVENT`, `AMBIGUOUS`}。**`CONTRADICTORY_EVIDENCE` /
  `CANDIDATE_DIFFERENT_EVENT` 永不触发**（编号互斥或队名互斥 = 真实不同事件，
  继续走既有准入；`1001` vs `2001` 因此独立准入）。被拒候选零写入、留有界证据
  （`cross_source_duplicate_candidates_rejected` / `cross_source_duplicate_evidence`）；
  先到者存活（流水线顺序固定：直播行先于 XML 兜底候选）。**不归并、不删除、
  不选存活 ID、不改写 `same_event()`、不触碰 `validate_ingestion_identity()`**。
- **生命周期连续性不被守卫破坏**：已跟踪记录的更新路径（`same_event` 命中）在
  守卫之前，已跟踪 XML 记录继续按既有方式更新；对侧源缺席时候选照常准入。
- **方向性盘口守卫（`_attach_odds`）**：盘口行自带主客队名，挂载前按
  `team_relation` 复核方向——两位**恰好互换** → 整行跳过
  （`REVERSED_DIRECTIONAL_ODDS_NOT_ATTACHED`），任何方向的键都不得写入，
  **绝不交换价格**；拼写变体/无法判定 → 保持既有挂载（编号是 provider 身份链路，
  变体不得独自否决）并计 `VARIANT_ORIENTATION_ATTACHED_BY_NUMBER` 留痕，
  **不得**据变体断言别名等价。大小分键只从方向关系成立的行补入。
- **候选证据恒非批准**：守卫消费的分类器结论 `authoritative` / `is_approval` /
  `authorizes_odds_merge` / `authorizes_event_admission` 恒为 `False`；
  守卫拒绝 ≠ 人工裁决，真实身份裁定仍走既有治理流程。
- **历史记录不受守卫追溯影响**：既有双记录（含 2026-11-29 的五对 NBA 候选）
  原样保留；守卫只阻止**新**重复对的产生。
- **回归**：`tests/test_cross_source_identity_guard.py` 覆盖
  SOURCE_NUMBER_NAMESPACE_DISTINGUISHED / VERIFIED_CROSS_SOURCE_EVENT_MATCH /
  UNVERIFIED_NUMBER_SUFFIX_REJECTED / REVERSED_TEAM_DIRECTION_DETECTED /
  REVERSED_DIRECTIONAL_ODDS_NOT_ATTACHED / TOTAL_MARKET_ORIENTATION_PRESERVED /
  AMBIGUOUS_ALIAS_FAILS_CLOSED / UNRELATED_SAME_NUMBER_EVENT_REJECTED /
  DIFFERENT_SPORT_NEVER_MATCHES / DIFFERENT_DATE_BOUNDARY_HANDLED /
  NO_DUPLICATE_PREDICTION_CAPTURE / NO_DUPLICATE_SETTLEMENT_OR_CALIBRATION /
  EXISTING_CANONICAL_HISTORY_UNCHANGED 十三场景。

---

### 4.45 足球历史证据门与跨源候选状态暴露

- **目标集必须贯穿全程**：`tools.football_result_workflow` 的显式 `--match-id`
  集合写入采集 manifest（`approved_target_match_ids`）并在预览阶段强制执行——
  解析到目标集之外的候选一律 `OUT_OF_SCOPE_TARGET` 拒绝；显式集合超限
  `TARGET_LIMIT_EXCEEDED`，未知 ID `UNKNOWN_TARGET_MATCH_ID`；预览 `target_scope`
  显式陈述 `BOUND_MANIFEST` / `BOUND_EXPLICIT` / `UNBOUND`，**不得**用
  "目标数相同"冒充同一目标集。
- **预览只消费登记证据**：manifest 存在时逐文件复核 SHA-256（不符即
  `EVIDENCE_DIGEST_MISMATCH` 失败关闭），不得静默吞下无关缓存行文件。
- **严格候选证据门**（`utils.football_result_history.match_source_rows`）：
  源行联赛与 Canonical 联赛必须一致（变体拒绝，不断言别名）；双方开赛时间
  必须可比且一致（`KICKOFF_EVIDENCE_UNAVAILABLE` / `KICKOFF_EVIDENCE_CONFLICT`）；
  快照 sport/主客队/联赛必须一致（`SNAPSHOT_IDENTITY_MISMATCH`）；
  `prediction_generated_at < kickoff_at` **严格**成立且两者为带时区可解析时间
  （`PREDICTION_NOT_STRICTLY_BEFORE_KICKOFF`）。既有宽松
  `is_valid_prematch()` 不再单独作为预览依据（生产结算语义不变）。
- **原始证据留存**：`fetch_finished_matches` 现在保留最近一次真实响应的原始
  字节与请求元数据（`last_wanchang_raw_observation` / `wanchang_raw_response_bytes`）；
  工作流把 `.raw.html` 与逐请求元数据（实际请求/响应时间、HTTP 状态、重定向数、
  响应 SHA-256、解析器版本、观测日期窗口）写入证据目录。**缓存命中不得刷新
  任何观测时间戳**；落盘前必须凭据扫描（命中即拒绝）；raw 文件不进入预览消费
  清单（`evidence_files` 只含解析行文件）。
- **输出路径硬链接守卫**：写路径与七个受保护存储或凭据文件同 inode
  （`os.path.samefile`）即拒绝——符号链接守卫之外的新增防线。
- **`500w` 行位置 ID 永不成为 Canonical 身份**（不变）。
- **跨源重复候选必须可见**：`utils.basketball_identity_evidence.
  scan_cross_source_duplicate_candidates` 只读扫描市场跟踪记录（廉价预分组、
  有界输出），`/api/status` 的 `source_health.cross_source_duplicate_candidates`
  暴露候选对；每条恒带 `authoritative=false` / `is_approval=false` /
  `CANDIDATE_EVIDENCE_ONLY_NOT_MERGED`。暴露是诊断，**不是**合并、裁决或
  生产授权；读取端点必须零写入。

---

### 4.46 足球 V2 影子候选隔离

- **生产模型不变**：`football-coldstart-1` 与 `config.MODEL_VERSIONS` 不动；
  生产路径（scraper / predictor）不 import `models.football_model_v2`。
- **候选只有一件事**：因果联赛环境先验（严格 `settled_at < prediction_generated_at`
  的真实全场比分；Laplace α=1；全局先验 2.7）等比重校已持久化的 λ 总量
  （因子有界 [0.5, 2.0]），再复用生产比分矩阵与 Dixon-Coles 修正。
  **零自由参数**（两个常数均为文档化值，不从队列拟合）；**零赔率输入**
  （纯模型边界；市场信息属另一候选家族，不得混入后自称独立对比）。
- **点时特征边界**：攻防评分未持久化——候选**不得**使用
  `team_strength.json` 的现值重建历史输入；只允许评估行中已存在的特征。
- **回溯走查 ≠ 前瞻验收**：`RETROSPECTIVE_WALK_FORWARD_RESEARCH` 永远不构成
  前瞻对照；晋升（改 `config.MODEL_VERSIONS`）是显式操作者决定，必须满足
  事前定义的晋升标准；"点估计略优、区间含 0"必须如实报为不显著
  （`INCREMENTAL_VALUE = PRELIMINARY`），不得写成已验证改进。
- 影子工件只写 `reports/` 或仓库外目录，不可变、不可回填；不得把 V2 概率
  追加进生产预测快照或评估行。

---

### 4.47 足球 V2 因果完整性契约与前瞻影子捕获

- **时间必须 UTC 归一比较**（`models.football_model_v2`）：走查与先验一律把
  时间解析为**带时区 datetime 并归一 UTC** 后比较，**绝不**比较 ISO 字符串
  （不同偏移下字符串序 ≠ 时间序，曾构成真实未来泄漏通道）。缺失、畸形、naive
  时间一律 fail-closed 拒绝，绝不编造时区偏移。
- **因果边界严格**：先验贡献者必须 `settled_at < prediction_generated_at`
  （同一时刻不算；等价时刻不同偏移同样不算）；恰在预测截点结算的不进入先验。
  可辩护时序：被评分行必须 `prediction_generated_at < kickoff_at`
  （`POST_KICKOFF_PREDICTION_REJECTED`）；贡献者必须 `settled_at > kickoff_at`
  （`CHRONOLOGY_VIOLATION`）。
- **贡献者完整性**：物理赛事（北京开赛日 + 双方队名，顺序无关）至多贡献一次；
  目标行自身物理事件（含重复 Canonical 孪生）绝不进入自己的先验；同物理事件
  比分冲突时**全部拒绝**贡献（`CONTRIBUTOR_SCORE_CONFLICT`），绝不任选一条；
  缺有效比分的行可被评分但绝不贡献；总进球只来自行自身不可变 `final_score`，
  **绝不**接受调用方注入的总进球映射（无 `final_score_totals` 参数）。
- **数值输入完整性**：λ、先验必须为**有限正数**（NaN/inf/≤0/非数值/bool 一律
  `InvalidNumericInputError`，绝不静默截断——旧行为曾把 NaN λ 变成 0.05、
  inf λ 变成 6.0）；输出概率必须 0≤p≤1 且和为 1，否则拒绝落盘。
- **单侧 λ 触界的等比保持局限必须显式陈述**：缩放后单侧 λ 触到 [0.05, 6.0]
  稳定性边界时等比关系不再保持；数学按原样保留（不改 α=1、全局先验 2.7、
  缩放因子 [0.5,2.0]），但每次输出必须携带 `ratio_preserved` 与 `scaling_note`，
  报告不得默认比例未变。
- **评估口径必须单一**：指标、配对差、基线与配对自助必须共用**同一**合格队列
  与**同一**概率集（百分比按和归一化到 1，即 canonical `validate_row` 约定）。
  存储百分比不总满足和=100；裸 `/100` 与归一化是**两种不同口径**，不得混用
  （0.4411 与 0.4475 的 draw AUC 差异即来源于此；LogLoss 配对差 0.0059 vs
  0.0064 同理）。确定性配对差是点差的权威值；自助只提供区间。
- **研究重算一次**：因果修正后对既有历史研究**恰好重算一次**（已执行，113/113
  合格、0 排除、0 身份冲突、113 独立物理事件），不对结果调参、不改 α/先验/
  上限来改善分数；候选数学在完整性修正后**冻结**。
- **前瞻影子捕获（`tools.football_shadow_capture`）**：默认拒绝（需显式
  `--enable` 或 `DSL_FOOTBALL_SHADOW_CAPTURE_ENABLED=true`；软件开关不是操作者
  批准）；证据截点 = V1 快照 `generated_at`（V1/V2 共享）；先验贡献者只来自
  不可变评估行中 `settled_at < 截点` 的真实全场比分；`actual_candidate_generated_at`
  取捕获时真实时钟（`get_beijing_now()`），**绝不**倒填为 V1 时间戳；开赛未知、
  任一时钟已过开赛、V1 快照不严格早于开赛、同一物理事件存在第二条 Canonical
  记录（身份歧义）一律拒绝；影子记录按 `shadow_prediction_id` 独占创建、
  内容摘要锁定、不可覆盖；输出目录在 `data/` 内一律拒绝；绝不写七个受保护存储。
- **配对评估只消费既有赛果证据**：绑定既有结算/评估行的同一
  `final_score` / `result_fingerprint`；V1 快照摘要与捕获时不一致即拒绝
  （`ORIGINAL_V1_SNAPSHOT_MUTATED`）；赛果与比分矛盾即拒绝；重复评估幂等；
  产物分类恒为 `PAIRED_EXPERIMENTAL_EVALUATION`，**绝不**进入生产评估行、
  结算或校准存储；不新建第二套赛果引擎。
- **准入守卫证据可见性**（`utils.scraper._admit_market_candidates`）：重复候选
  证据必须暴露 `candidate_kickoff_time_known` / `counterpart_kickoff_time_known`
  与 `predictive_representation`（`PRESERVED_BY_COUNTERPART` /
  `SUPPRESSED_NO_KNOWN_KICKOFF_RECORD`）——当守卫抑制了唯一带已知开赛的表示时
  必须可见，绝不静默。到达顺序钉死的事实：先到者存活（生产流水线固定 live 行
  先于 XML 兜底候选）；对已跟踪记录的赛程证据补全走更新路径（守卫之前），
  反向对的失配侧 `HOME_AWAY_ORIENTATION_CONFLICT` fail-closed，赛程证据因此
  **绝不**引入重复预测捕获，也**绝不**归并既有反向对。
- **逐目标真实时钟与提交前复核**（Phase 7-A）：影子捕获批内每个目标独立取
  带时区时钟（绝不复用批首时刻）；候选概率计算前校验该时刻；**提交不可变
  工件前再次取钟复核开赛**（`KICKOFF_CROSSED_BEFORE_ARTIFACT_COMMIT` 拒绝，
  零写入）；`actual_candidate_generated_at` 保留真实捕获时刻，绝不倒填；
  生产用物理时钟，注入时钟仅限隔离测试。
- **贡献者时序链完整且按截点评估**（`validate_contributor_row` /
  `assemble_asof_contributors`，走查与捕获**共用同一实现**）：
  `historical_prediction_at < historical_kickoff_at < historical_settled_at
  < target_prediction_cutoff` 全链严格；时间缺失/畸形/naive 拒绝；比分非法
  拒绝；去重/冲突**只按目标截点可得证据评估**——更晚才出现的冲突记录
  **绝不**回溯压制更早目标已作出的合法贡献；贡献者保留评估行 id 与证据摘要
  （`contributor_evidence_digest`）。研究/捕获贡献者一致性是必需回归
  （`RESEARCH_AND_CAPTURE_CONTRIBUTOR_PARITY`）。数学常数冻结：α=1、
  全局先验 2.7、缩放 [0.5, 2.0]——不为历史分数调参。
- **快照身份 ≠ Canonical ID**：捕获前逐项核验精确快照 ID、模型版本、sport、
  竞赛身份、主客方向、快照自带开赛时刻 vs 当前核验开赛时刻、生成时刻、
  摘要与完整概率类别；开赛变更不可安全调和即拒绝该目标
  （`ORIGINAL_SNAPSHOT_KICKOFF_MISMATCH` / `ORIGINAL_SNAPSHOT_TEAM_DIRECTION_MISMATCH`）。
- **物理事件键的日期必须是北京时区换算**：由 aware 时间戳解析后
  `astimezone` 到北京取自然日；**绝不用裸字符串切片**做权威日期换算
  （UTC 串 `[:10]` 会给出错误的分组日）；同一时刻不同偏移 → 同一键。
  身份歧义排除按 Canonical 北京比赛日（`date` 字段）+ 双方队名（顺序无关），
  开赛未知的孪生（如 500j 组）仍参与判定。
- **严格配对验证**（`_evaluate_one`）：复用 `utils.settlements.result_fingerprint`
  / `outcome_from_score`——重算指纹并与评估行+结算行双比对（非空指纹不足为凭）；
  快照/结算/评估三向 ID 绑定、主客方向、结算时序、候选概率合法性逐项核验；
  缺结算证据拒绝。配对评估身份 `paired_evaluation_id = sha256(shadow_prediction_id)`
  **稳定**：同一影子预测只允许一份已接受评估工件，指纹冲突 →
  `CONFLICTING_RESULT_NO_DUPLICATE_PAIR` 拒绝且不覆盖既有实验证据。
- **工件与运行安全**：输出目录解析后进入 `data/` 或触及受保护存储/旁车名
  一律拒绝；文件名只允许受控摘要模式；原子独占创建（临时文件 + fsync +
  `os.link` 独占落定，崩溃不留半截正式工件；不支持硬链接时退回独占创建写）；
  已捕获目标重复捕获返回**显式** `ALREADY_CAPTURED`（保留原预测与原时间戳，
  绝不生成同 ID 冲突新时间戳）；`repository_commit_sha`（真实提交身份）与
  `candidate_implementation_digest`（单模块摘要）分别记录，**绝不**混称；
  捕获前要求刷新标记可读且无活动写者（`IN_PROGRESS` / 缺标记 → 拒绝），
  记录 generation 与七库摘要、批后逐字节复核（不一致显式上报）。
- **跨刷新抑制必须度量**：同刷新固定处理顺序不可达 ≠ 跨刷新不可达——
  「刷新 1 XML-only（开赛未知）存活 → 刷新 2 live（开赛已知）被守卫拒绝」
  的情形已在隔离中复现（`tests/test_prospective_coverage_guard.py`），
  被抑制的可预测机会以 `SUPPRESSED_NO_KNOWN_KICKOFF_RECORD` 显式计数可见；
  保持保守拒绝，不归并、不转移快照、不交换方向价格、不剥编号前缀；
  需要独立源身份证据时提出精确证据请求而非猜测。

---

### 4.48 足球历史比分解析与 NBA 历史采集续传（Phase 7-B 修正）

- **wanchang 完场行的全场比分在 pk 列结构内**：完赛行的比分单元格是
  `<div class="pk"><a>{主队全场进球}</a><a>{让球线文本}</a><a>{客队全场进球}</a></div>`
  （让球线可为 `-` / 平手 / 受球半 / 一球 等文本）。旧实现剥离标签后要求
  cell[5] 恰为 `h-a`——**只有让球线恰为 `-` 时偶然成立**，其余线全部误判为
  无比分（真实留存证据重放：25/25 授权目标行丢失全场比分；修正后
  +308 行恢复全场值）。修正后解析必须：
  - **显式全场语义**：pk 锚点结构必须恰为 [数字, 线文本, 数字]，首/尾数字为
    全场比分；锚点数、结构或摘要不符即**歧义拒绝**（score=None），绝不取
    整行首个"形似比分"的数字——同一行内还有半场比分与让球线等无关数值；
  - **半场比分固定在 cells[7]**，与全场分开保存（`score["ht"]`），绝不混同
    （真实行如 意甲 全场 2-4 / 半场 2-1）；从整行正则抓到的"比分"可能是
    半场值——上阶段报告的"恢复比分"实为半场，已更正；
  - 兼容旧直排比分布局（既有支持保留）；非 `完` 状态不入完场语义；
  - `500w` 行位置 ID 仍非 Canonical 身份；解析修正不改变任何生产结算语义
    （结算只接受既有生命周期机制产出的完赛记录）。
- **证据级预览分级**（`tools.football_result_workflow`）：`_assert_safe` 的
  受保护存储别名守卫必须引用**已定义**常量（复用模块既有 `PROTECTED`，
  不得引入第二份定义——曾因引用未定义名导致 preview 子命令 NameError 崩溃）。
  预览输出必须显式分级：**`EXECUTION_GRADE`** 要求 manifest 绑定 + 全部已消费
  证据文件经登记 SHA-256 核验；未登记/未核验/未绑定一律 `RESEARCH_ONLY`
  （仅供研究），绝不静默升格为可执行候选。显式 `--match-id` 清单**不得扩大
  manifest 范围**（只允许交集，越界 id 显式记录）。
- **NBA 历史分页可续传**（`utils.nba_history`）：传输中断不得反复丢弃已完成
  采集进度。续传检查点必须绑定 provider / 赛季 / season 过滤 / 分区身份 /
  base_query / 页大小 / 原计划 SHA-256 / **逐页载荷摘要** / 请求游标链 /
  下一游标 / 唯一比赛 id / 冲突 id / 实际历史请求数；**裸游标不构成检查点**。
  校验（`verify_partition_checkpoint`）覆盖：计划摘要、窗口、分区、查询、
  页大小一致；游标链连续（首页请求游标为空，页 i 请求游标 = 页 i-1 下一
  游标）；逐页载荷摘要重算一致；唯一 id 覆盖留存页；冲突 id 一票拒绝。
  续传运行**绝不**重取已留存页。**显式无自动重试模式**（`no_auto_retry=True`）：
  HTTP 429 立即终止（Retry-After 留存）、传输失败立即终止（保留脱敏异常
  类别：CONNECT_TIMEOUT / READ_TIMEOUT / TLS_ERROR / CONNECTION_ERROR）、
  每次物理尝试如实记账；单调钟请求间距 ≥12.1s 不变；进程内频控**不**构成
  账户级全局限速保证。`COMPLETE` 只在游标明确耗尽时为真。真实续传仍需
  新的操作者授权——已消耗的请求额度**不**自动授权新调用。
- **已采集进度不可丢弃**：既有采集证据（页载荷、摘要、清单）不可变；
  续传证据追加式或独立存放。数据集完整性只能由游标耗尽 + 结构不变式
  （30 队 × 82 = 1230）证明，**不得**由"续传功能成功"冒充。

### 4.49 受控历史足球结算执行与 NBA 分页重定向阻断

- **历史足球受控执行门禁（`tools.football_result_workflow execute`）**：
  - 必须显式绑定经校验的预览产物、预览 SHA-256、原始目标清单及其 SHA-256、
    预期 `generation`、七库 SHA-256 清单与 `--confirm-production-write`，
    并受既有写开关 `DSL_RUNTIME_WRITES_ENABLED` 约束。
  - 仅接受 `preview_grade == EXECUTION_GRADE` 且 `execution_eligible == true` 的预览；
    现存历史预览产物 `preview-corrected.json` 当前记录为 `RESEARCH_ONLY`
    （`execution_eligible=false`），**不得**直接执行或就地篡改既有取证文件，
    必须先基于既保留原始 HTML 离线重放生成可执行的 `EXECUTION_GRADE` 预览。
  - 普通 `preview` 与 `run` 保持只读边界，**绝不**隐式执行生产结算；
    命令行 `--match-id` 仅可用于受控清单子集核对，**不得**扩大既定清单范围。
  - 写入前必须在跨进程刷新锁与 sidecar 锁内完成全量证据链与逐目标重校验
    （代码版本、清单/重放/原始响应摘要、解析器版本、Canonical 身份、
    物理赛事实体无竞争、快照摘要与严格赛前时间、终场比分与既有结算/评估无冲突）；
    任一项失败必须**零写入拒绝**。
  - 写范围严格限定三库（`daily_matches.json`、`settlements.json`、
    `evaluation_rows.json`），其余四个受保护存储（`prediction_snapshots.json`、
    `odds_snapshots.json`、`team_strength.json`、`calibrated.json`）必须**字节不变**；
    全部目标均与既有落盘一致时返回 `ALREADY_IDENTICAL` 且不修改文件。
  - 靶向历史执行**不是**一次完整生产刷新：**严禁**为迎合标记而调用
    `RefreshLease.begin()` / `complete()`；三库定向写入导致旧刷新一致性标记失效时，
    回执必须诚实报告 `STALE_EXPECTED_TARGETED_MUTATION` /
    `EXPECTED_TARGETED_MUTATION_MARKER_STALE`，应由后续正常完整刷新重建一致性标记。
  - 提交前须先对三库生成原始字节备份；若写入中途发生异常，必须中止并报告
    `PARTIAL_WRITE`，保留原始备份与逐目标真实状态，**绝不**自动重试或静默回滚。
- **NBA 历史分页传输安全（`utils/nba_history.py::_paginate_games`）**：
  - 所有对外 `requests.get()` 调用必须显式传入 `allow_redirects=False`；
    遇到任何 HTTP `3xx` 重定向响应必须立即阻断并按单次物理请求计入 `attempts`，
    输出清理后的错误分类 `HTTP_<status>_REDIRECT_BLOCKED`，**绝不**自动跟踪跳转、
    **绝不**隐式重试、**绝不**持久化响应 `Location` 目标，并完整保留既有断点游标
    `next_cursor_remaining` 与已落盘数据集。

### 4.50 篮球研究基础设施：研究/生产隔离与时间点可用性契约

`research/` 是**离线研究**包，与生产运行期严格分离。它只消费已认证数据集，
产出研究特征、切分清单与评价接口；**绝不**写入 `data/`、创建生产快照/结算/评估行、
训练或晋升生产模型、发起任何体育数据源网络请求。

- **模块职责（不得重复实现既有能力）**
  - `research/certified_dataset.py`：数据集 + 认证文件的显式路径载入与绑定校验。
  - `research/availability.py`：时间点可用性契约（唯一的时间语义裁决处）。
  - `research/team_state.py`：按**结果可用时间**推进的球队状态机；
    Elo 参数与更新公式取自 `utils.nba_team_strength`，不得另立一套常数。
  - `research/features.py`：赛前特征数据集（特征/标签严格分离）。
  - `research/splits.py`：时间切分清单；`research/metrics.py`：评价接口；
    `research/market_readiness.py`：只读历史赔率映射审计；
    `research/cli.py`：唯一入口，显式输入输出路径。
  - 球队编码、中文队名映射一律复用 `utils.nba_schedule`；分类指标一律复用
    `utils.nba_model_evaluation.evaluate_rows`。**禁止**新建等价引擎或映射表。
- **认证绑定不得假定**：认证产物**不含**数据集文件哈希。研究输入必须重算
  「数据集文件中的逐场内容摘要」并与认证载荷内嵌数据集比对；
  不一致即 `certification_dataset_binding_failed`，不得按目录约定推定。
- **时间点可用性契约（本仓库最重要的研究红线）**
  - 七个时间概念必须分开：`scheduled_start_at`、`actual_start_at`、`actual_end_at`、
    `source_observed_at`、`result_available_at`、`feature_as_of`、`research_generated_at`。
  - 本数据源**不提供**实际开赛/结束时刻；研究记录中这两个字段恒为 `None`，
    **不得**用「开赛 + 固定时长」推算后冒充真实时间。
  - 两种模式必须显式选择并写入产物：`STRICT_OBSERVED_AS_OF`（只认真实观测证据）与
    `RETROSPECTIVE_CONSERVATIVE_REPLAY`（显式保守假设，`retrospective_only=true`）。
  - 边界一律严格小于：`result_available_at < feature_as_of`。
  - 回溯默认采用**封闭比赛日**：结果在其假定结束时刻所在北京日的次日 00:00 才可用。
    该策略永不比既有日块口径更宽松；`closed_day_block=false` 只能显式开启。
  - **不得**因为严格模式可用样本少就静默切换模式。两个认证数据集都是事后批量采集，
    严格模式下历史样本为 0 是**真实结论**，不是实现缺陷。
- **特征/标签隔离**：标签（`home_win` / 比分 / 分差 / 总分）只能来自目标比赛自身终场结果，
  绝不进入特征计算。目标比赛自身结果恒不参与其特征（可用时间必然晚于自身开赛时刻）。
- **不可用特征**：`offensive rating`、`defensive rating`、`pace`、球员/阵容/伤病特征
  在缺少 possessions 与 box score 时**一律不可用**；场均净胜分不得改名为效率指标。
- **切分约束**：禁止随机打乱、禁止全量标准化后再切分、禁止用测试窗口调参。
  2026–27 窗口已用于一次无调参重放，必须标注
  `PREVIOUSLY_INSPECTED_TEMPORAL_EVALUATION_WINDOW`，`untouched_holdout_available=false`。
- **研究产物目录**：一律写入 `reports/`（本地、不入远端）。CLI 的输出路径守卫会拒绝
  逃逸研究根目录与任何指向 `data/` 的写入。测试不得依赖本机 `reports/` 真实证据，
  只用合成夹具。
- **真实历史回测 ≠ 真实生产评估**：研究回测结果不得写入
  `data/evaluation_rows.json`，不得描述为生产预测成绩，不得用于模型晋升。

### 4.51 认证语义：空 IST 分区与截止后计数口径

`utils/nba_history.py::certify_history_window` 必须把「证据状态」与「认证结论」分开表达：

- `partition_completion_status` 区分 `EXHAUSTED` / `NOT_EXHAUSTED` / `REQUEST_FAILED` /
  `NOT_REQUESTED`；**已请求不等于已耗尽**。
- `ist_crosscheck_evidence_status` 取值必须能区分：非空且一致（`POSITIVE_MATCH_EVIDENCE`）、
  非空但冲突、**合法空分区**（`VACUOUS_EMPTY_PARTITION`）、
  **应出现却为空**（`UNEXPECTED_EMPTY_PARTITION`）、请求失败、未请求、未耗尽。
- 空分区**不等于**正面同 ID 匹配证据（`vacuous_evidence=true`），也**不得**无条件判失败；
  合法空分区必须给出 `empty_partition_reason` 与非空 `coverage_evidence_basis`。
- 主分区若出现 Cup 决赛（`ist_stage` 含 `championship`），而 `season_type=ist` 分区返回空，
  属于自相矛盾，必须 fail closed（`IST_PARTITION_UNEXPECTEDLY_EMPTY`）。
- `season_type=ist` 在实测中只选中 Cup 决赛，**不是**小组赛过滤器。Cup 小组赛覆盖
  由主分区 `ist_stage` 结构不变式（60 场 / 6 组 × 10 / 每队 4 场）单独证明，
  与决赛分区交叉核验是两件事，`cup_group_stage_evidence` 必须分开记录。
- 截止后计数有三种口径，不得混用或互相替代：
  `post_cutoff_raw_records`（原始记录数）、`post_cutoff_final_games` /
  `post_cutoff_non_final_records`（其中已完赛 / 未完赛）、
  `dataset_excluded_post_cutoff_count`（装配阶段计数；认证器按开赛时刻预过滤，恒为 0）。
- 新增字段一律**增量**：既有 `reasons`、`CURRENT_SEASON_WINDOW_COMPLETE`、
  `regular_season_games`、内嵌 `dataset` 的语义与取值不得改变；
  任何真实认证产物、计划哈希与原始响应**不得**修改，重放只能写入新的本地研究目录。

### 4.52 篮球 Walk-Forward 回测：训练/评价隔离与候选模型选择

`research/backtest.py` + `research/models.py` 构成滚动回测体系。核心约束：

- **冻结切分不得调整**：必须复现 Phase 8-A 的 development / embargo / validation /
  temporal_evaluation，并逐窗口核对 `provider_game_ids_digest`；不符即 fail closed。
  不得因为回测结果不理想而改动切分、把 embargo 并入训练或验证。
- **训练标签按可用时间准入**：训练样本的条件是
  `result_available_at < training_cutoff`，**不是** `scheduled_start_utc < cutoff`。
  只用开赛时间判断会让「当时还没打完」的比赛进入训练集。
- **验证窗口一次性使用**：317 场 validation 只做一次预先声明的候选比较；
  不得在看到结果后反复改特征/超参数再把同一窗口称为独立测试。
  若发生基于 validation 的选择，必须在报告中披露选择偏差。
- **2026–27 的 296 场受保护**：不参与训练、特征筛选、超参数搜索或排行榜。
  允许在**参数已冻结**的前提下为市场对照生成预测，但必须标注
  `MARKET_REFERENCE_ONLY_NOT_FOR_SELECTION`，且
  `temporal_evaluation_rows_used_for_training / used_for_selection` 必须为 0。
  该窗口已被 7-E / 8-A 观察，**不得**再称为 untouched holdout。
- **超参数只在 development 内部选**：正则化强度由 development 内部 folds 的验证块决定，
  validation 不参与；选择过程与最终取值必须写进产物。
- **标准化只在训练行上拟合**：均值/方差不得使用验证行；缺失值用训练行均值填补并计数。
- **模型注册表**：每个候选必须声明 model_id / model_version / prediction_task /
  required_features / target_definition / training_policy / probability_output /
  margin_output / missing_feature_policy / applicable_sample_scope。
  不得因为输入字段不同而暗中改变评价样本。
- **样本一致性**：先报各模型覆盖率，再在共同 cohort 上比较；
  不得用不同样本量的指标直接判优劣。共同 cohort 之外的适用范围指标单独保留。
- **不确定性按比赛日分块**：自助法以北京比赛日为重采样单位，
  不得把同日相关比赛当独立样本而夸大显著性；样本不足时明确标注。
- **方向规则**：`p_home > 0.5` 判主胜。恒为 0.5 的模型没有方向（永远落到客胜），
  其 accuracy 仅供参考，不得据此评价模型能力。
- **窗口难度必须先说明**：验证窗口与内部 folds 的平均实力差距/主胜率/样本量若差异明显
  （`window_comparability.difficulty_comparable = false`），验证窗口的命中率
  **不得**当作模型的普遍表现。
- **生产模型只读**：`basketball-margin-1` 通过 `predict_basketball` 只读调用，
  不修改参数、不写生产快照/结算/评估行、不晋升。其概率是**整数百分比**，
  分辨率为 0.01 且可能恰为 0/1，量化误差作为模型属性如实记录，不得额外平滑美化。
- **研究预测 ≠ 生产预测**：研究预测记录带 `evaluation_scope`，
  永不写入 `data/evaluation_rows.json`，也不得描述为真实历史生产预测成绩。
- **禁止**：随机切分、用未来标签拟合、用测试窗口调参、为提升命中率删减困难样本、
  未经证据支持的 ROI/盈利能力声明。

### 4.53 概率校准研究：OOF 契约、方法选择与原始概率保护

`research/calibration.py` 只回答「已有概率是否可信」，不寻找更高命中率的分类器。

- **原始概率永不覆盖**：校准后概率单独存放，原始值原样保留并单独审计
  （范围、精确 0/1、重复值、量化网格、logit 裁剪次数）。不得为了指标好看而平滑、
  隐藏或删除异常概率。
- **OOF 定义必须说清楚**：对**有拟合参数**的模型，OOF 必须来自没见过目标标签的训练窗口；
  对**无参数**模型（Elo 概率、生产模型概率），预测是特征的确定性函数、从未见过标签，
  因此天然 out-of-sample。这一区别必须写进产物（`oof_basis`），不得含糊。
- **校准器只看过去**：训练样本准入条件是
  `result_available_at < calibration_training_cutoff`，且被评价窗口自身的标签绝不参与拟合。
  首个 OOF 月份没有历史时标记 `INSUFFICIENT_CALIBRATION_HISTORY` 并退回 identity，
  **不得**改用 in-sample 数据凑出校准结果。
- **validation 与 2026–27 双重隔离**：317 场 validation 不参与校准器训练，也不参与方法选择；
  296 场 temporal evaluation 同样不参与。校准器冻结后对 validation 只做**一次**描述性诊断，
  标记 `PREVIOUSLY_INSPECTED_VALIDATION_DIAGNOSTIC`，且不得据此回头改校准器。
- **方法选择不看单一指标**：入选条件是 pooled Brier **与** LogLoss 同时改善，
  且在多数校准窗口内稳定；并列时取复杂度更低者。**ECE 单独改善不足以入选**——
  只降 ECE 却抬高 Brier/LogLoss 的方案视为没有改善。
- **样本不足即阻断**：Isotonic 需要 ≥200 行、≥10 个不同预测值且两类标签齐备，
  否则返回 `INSUFFICIENT_EVIDENCE`；不得用训练集上的低 ECE 作为启用理由。
- **区分校准与区分能力**：Brier 分解必须同时报告 Reliability 与 Resolution，
  并说明等宽分箱下恒等式只是近似（残差如实输出）；改善校准不等于改善排序能力。
- **不确定性按比赛日分块**：原始与校准后概率必须**配对**重采样，输出 Brier/LogLoss
  差值区间；不得把同日多场比赛当独立样本。
- **校准器只属于 research 层**：不得接入生产预测链路，不得修改生产模型概率输出，
  不得写入任何生产存储。

### 4.54 前瞻影子预测：不可变账本、赛前窗口与结果分离

`research/shadow.py`（纯逻辑）+ `tools/nba_shadow_live.py`（只读网络层）构成前瞻影子体系。
核心契约是**先预测、先冻结、后比赛、再记录结果、最后评价**。

- **默认全关**：`SHADOW_CAPTURE_ENABLED=false`、`LIVE_NETWORK_ENABLED=false`、
  `SCHEDULER_ENABLED=false`、`PRODUCTION_WRITE_ENABLED=false`、`MODEL_PROMOTION_ENABLED=false`。
  真实采集必须**同时**满足 `DSL_SHADOW_LIVE_CAPTURE=1` 与命令行 `--authorize-live-capture`，
  缺一即返回 `DISABLED_NOT_AUTHORIZED` 且**零网络请求**。
- **网络只存在于 `tools/`**：`research/` 保持「不导入 HTTP 客户端」的既有不变量，
  赛程与单场比分获取集中在 `tools/nba_shadow_live.py`，只调用只读端点，
  `allow_redirects=False`、不自动重试、失败即返回原因。
- **赛前窗口冻结**：`capture_policy_id` 固定为 `pregame-t90-w15-lead30`，
  窗口是 `[scheduled_start − 105min, scheduled_start − 30min]`。
  开赛后才采集一律 `BLOCKED_TEMPORAL_INTEGRITY`；早于窗口 `OUTSIDE_CAPTURE_WINDOW_EARLY`；
  两者都只记录尝试，**不写预测**。任何 policy 变更必须换 id 并另建 cohort。
- **不可回填**：错过窗口记 `MISSED_CAPTURE_WINDOW` / 阻断原因，**绝不**赛后补录、
  **绝不**用开赛后特征重算、**绝不**删掉漏采记录来掩盖覆盖率。
- **不可变账本**：SQLite append-only；`predictions` 与 `outcomes` 各有
  `BEFORE UPDATE/DELETE` 触发器，任何修改直接 `RAISE(ABORT)`。
  唯一键 `(game_id, model_id, model_version, capture_policy_id)`；重复采集必须幂等，
  内容不同时**保留原始记录**并写 `DUPLICATE_CAPTURE_CONFLICT` 事件，绝不覆盖。
- **结果与预测分离**：只有 `status_state=final` 且比分合法（非负、主客不同）才追加结果；
  同一比赛的不同结果按 `result_version` 递增追加并记 `RESULT_REVISED`，旧版本保留。
  延期/取消/未完成只记事件，不进入评价。
- **模型版本冻结**：每次预测记录 `model_code_sha`（模型相关源文件摘要）、
  `model_config_digest`（Elo 参数 + 生产模型配置）、`feature_schema_version`、
  `feature_digest`、`capture_policy_digest`。代码或参数变化必须换版本、另建 cohort，
  不得无标识混跑；同一模型同场比赛出现多版本会被 `shadow-audit` 标出。
- **存储隔离**：账本位于 `var/research-shadow/shadow.sqlite3`（`.gitignore` 已排除 `var/`），
  与 `data/`、`reports/` 都分离。`ShadowLedger` 拒绝写入 `data/` 与 `reports/` 下的路径；
  清理报告不会删除长期影子数据，影子数据也绝不进入 Git。
- **评价门槛预先冻结**：初步正式评价需 ≥300 场且 ≥40 个比赛日；
  更强时间稳定性需 ≥500 场、≥60 个比赛日、≥3 个时间窗口。
  未达标一律 `INSUFFICIENT_PROSPECTIVE_EVIDENCE`，**不得**降低门槛凑 ACCEPTED。
  达到门槛也不等于具备晋升资格。
- **不得**把 Phase 8-B/8-C 已观察的 317 场 validation 或 296 场 temporal evaluation
  当作前瞻样本；前瞻样本只能来自本阶段授权启用之后新采集的比赛。

### 4.21 自动化影子运营：状态与证据分库、时钟、预算与漏采

- **证据与运营状态必须分库**：`var/research-shadow/shadow.sqlite3` 只存 append-only 证据
  （预测 / 结果 / 采集尝试 / 审计事件）；`var/research-shadow/ops.sqlite3` 存可变的运营状态
  （赛程生命周期、增量历史、请求预算、运行记录）。**不得**把调度器的状态更新写进证据库，
  那会让 append-only 审计被正常的状态刷新淹没。
- **真实运营不接受注入时间**：`--captured-at` 之类的参数只允许离线重放，且产物必须标
  `INJECTED_REPLAY`；真实模式一律取系统时钟，并在时钟回拨（新时间早于上次成功运行）时
  `BLOCKED_CLOCK_INTEGRITY` 直接退出，不发请求。
- **数据源的日期参数不是 UTC 日**：BALLDONTLIE 的 `dates[]` 按美国东部比赛日过滤
  （实测请求 `2026-12-02` 返回的是 UTC `2026-12-03T00:00Z` 开赛的比赛，对应美东 12-01 19:00）。
  落库时用数据源自己的 `source_date`；缺失时按 **`America/New_York`（IANA，含夏令时）** 换算，
  **不得**用固定 UTC-5 或北京日/UTC 日直接当查询日。缺 `tzdata` 时运营层
  `BLOCKED_SCHEDULE_DATE_INTEGRITY`，不得降级猜测。
- **日期映射必须可证**：`provider_date` 记录 `provider_date_basis`
  （`SOURCE_DATE` / `DERIVED_KICKOFF`）。只有 `SOURCE_DATE` 行能作为"日期语义正确"的证据；
  回填行不计入。任何一条 `SOURCE_DATE` 行与开赛时刻在美东时区下不一致 → 阻断出预测。
- **不带日期过滤的 `/v1/games` 必须拒绝**：实测会从赛季最早一场开始翻页，返回数百条
  `datetime` 为 null 的旧赛事。没有可解析开赛时间的观测一律不入生命周期表。
- **漏采不能只看计数器**：`capture_attempts` 只在「窗口打开时跑过周期」才留痕；
  若整段窗口内一次都没跑，计数器保持 0 而比赛已永久不可采集。
  漏采必须由「赛程生命周期 × 预测记录 × 运行记录」独立推导，并区分
  `NO_CYCLE_RAN_DURING_WINDOW`（系统停机）与 `DISCOVERED_AFTER_WINDOW_CLOSED`（发现过晚）。
- **请求预算必须持久化且按北京日结算**：请求时刻存 UTC，结算时先换算成北京日的 UTC 区间。
  最小间隔是**跨周期**约束，同周期内由 `max_requests_per_cycle` 约束。
  **失败请求同样计入预算**，不得用重试绕过上限；429 一律按指数退避熔断。
- **12.1 秒间隔不足以证明合规**：实测 5 次请求（间隔 50–81 秒）后即返回 HTTP 429。
  在供应商限额被可靠核验之前，**不得**启用长期无人值守的真实网络运营。
- **球队状态新鲜度是预测前门禁**：判据是「已知赛程中开赛超过 settle 时长的比赛是否都进了历史」，
  而不是「历史最后一场有多新」。缺口存在时 `BLOCKED_STALE_TEAM_STATE`，**不得**用陈旧状态出预测。
- **增量历史必须覆盖全部合法常规赛结果**，不能只更新「产生过影子预测」的比赛，
  否则漏采会让后续球队实力失真。季后赛按 `postseason` 排除；该字段缺失且比赛在 5–9 月时保守排除。
- **调度器安装/卸载必须显式授权**：`shadow-scheduler-install` 未带
  `--authorize-scheduler-install` 时只输出计划，不写文件、不执行 `schtasks`。
  调度器**只**调用 `shadow-run-once`，不得调用 `refresh()`、结算或任何生产写入入口。
- **单实例保护用影子目录的锁文件**（复用 `utils.concurrency.acquire_sidecar_lock`），
  不占用生产 refresh 的锁，影子运营与生产刷新可以并行。

---

## 五、本地报告与交付顺序

### 5.1 报告只存在于本机，绝不进入远程

- 最终报告写入 `<仓库根>/reports/`，该目录**只属于本地检出**。
- 排除规则通过 Git 本地元数据建立，使用
  `git rev-parse --git-path info/exclude` 定位文件（兼容 `.git` 为文件的 worktree），
  并**幂等**追加 `/reports/`；不得用 `.gitignore` 代替。
- **不得** `git add -f reports/`；报告不得进入任何提交或推送。
- 该规则属于**本机 Git 元数据**，因此**不会**出现在全新克隆（包括 CI checkout）中；
  CI 不需要也不得创建它。本地校验命令如下（在未配置该规则的全新克隆上会输出为空，
  这属于预期环境差异，不代表规则缺失）。
- 评审工作流产出的候选队列、评审记录、预览文件同样属于本机工件：
  默认写入 `reports/` 或仓库之外的临时目录，**不得**写入 `data/`，也不得提交。
- 验证：`git check-ignore -v reports/<文件>` 必须命中；`git ls-files -- reports/` 必须为空。

### 5.2 远程 CI 必须先于最终报告完成

固定顺序：**提交 → 推送 → 定位最终 SHA 的 CI → 等待终态 → 核对每个 job → 才写报告**。

- 不得用旧 SHA 的 CI 结果作为验收证据；
- 不得以「各个 job 成功」推断「workflow 成功」，必须以 workflow 终态为准；
- 终态为失败 / 取消时，记录真实结果并前向修复后重新验证，**不得**放弃 CI 直接写成功报告；
- 未取得可验证终态前，**不得**生成最终报告，也不得写占位报告。

### 5.3 精确 SHA 的 CI 校验

- 以命令定位：`gh run list --commit <FINAL_SHA>`、`gh run view <RUN_ID> --json
  databaseId,headSha,status,conclusion,jobs,url`，必要时 `gh run watch <RUN_ID> --exit-status`。
- 记录 run id、URL、`headSha`、`status`、`conclusion` 与每个必需 job 的名称与结论。
- 仓库 CI 为 `.github/workflows/ci.yml`，`develop` 触发，四个 job：
  `offline-tests`（ubuntu / windows）与 `staging-validation`（ubuntu / windows）。
- **阻断门是 Windows**：`ubuntu-latest` 带 `continue-on-error: ${{ matrix.os == 'ubuntu-latest' }}`，
  属**顾问性信号**——Linux 环境差异不得掩盖或阻断 Windows 回归。
  验收时必须分别陈述：Windows 两项是否成功（阻断）、Ubuntu 两项的实际结论（顾问）。
  **不得**把"Ubuntu 通过"当作跨平台结论，也**不得**把"Ubuntu 失败"当作代码回归证据。

---

## 六、验收

- 提交前运行 `python -m pytest -q`（项目虚拟环境），并在回复中报告**真实执行结果**。
- 全量回归必须保留**进程退出码**与**最终摘要行**（见 §4.24）。只有退出码为 `0`
  才能声称本地全绿；摘要缺失时记 `INCOMPLETE`，**不得**由进度符号推断通过。
- 必须分别标注三类结论：`SYNTHETIC_TEST_VERIFIED`、`REAL_DATA_MEASURED`、
  `REAL_DATA_NOT_AVAILABLE`，不得混同。
- 重复评审工作流必须**真实执行**一次 `generate` / `validate` / `preview`
  （本机有真实数据时对真实数据执行，否则对隔离夹具执行），并如实报告：
  候选数、已评审数、待评审数、被拒绝记录数与预览结论。
- 依赖人工标签的精度 / 召回指标，只有在**独立评审决定存在**时才能报告，
  且必须注明其来源为自述本地评审（非签名组织批准）；否则记 `N/A`。
- CI：`.github/workflows/ci.yml`，push / PR 到 `develop` 触发，
  矩阵 `ubuntu-latest` + `windows-latest` × Python 3.12。
  **最终 SHA 上 Windows 两个 job 必须 `success`**；Ubuntu 两个 job 为顾问信号
  （`continue-on-error`），其结论必须如实记录，但**不**构成阻断。
