# 每日运营：赛程、赛前快照与赛后赛果

本文给出**可重复使用**的每日操作序列。默认全部只读；真实网络刷新、真实外部证据采集与真实生产写入是三个独立授权。

## 1. 日常链路

```text
1. 获取竞彩赛程与盘口（只读启动 / 显式刷新）
2. 捕获符合条件的不可变赛前预测
3. 查看 pending 赛果
4. 选择有既有提供商绑定的 NBA 目标
5. 生成有界请求计划
6. 获准后采集官方 + BDL 赛果证据
7. 离线校验 + 既有严格批量预览
8. 单独批准后执行结算
9. 读取评估摘要与剩余缺口
```

## 2. 命令序列

### 2.1 启动与赛前数据

默认只读：

```powershell
.\start.bat
```

需要本机写能力时（本次进程有效，不是一次性生产批准）：

```powershell
.\start.bat --refresh
```

也可手动执行一次刷新（会写入受保护存储，需操作者授权）：

```powershell
.\.venv\Scripts\python.exe -m utils.scraper
```

### 2.2 查看 pending 赛果

```powershell
.\.venv\Scripts\python.exe -m tools.basketball_result_delivery --data-dir data `
  --output reports\pending.json --markdown reports\pending.md
```

该命令只读，不联网、不写库。

### 2.3 选择 NBA 目标（离线）

```powershell
.\.venv\Scripts\python.exe -m tools.nba_result_workflow select --data-dir data --max-targets 3
```

只选择「有待结算赛前快照 + 既有唯一 BDL 绑定 + 开球已过」的 NBA 赛事。
显式 `--target-match-id` 与自动选择受同一个 `--max-targets` 约束；超限会在任何
网络请求前以 `TARGET_LIMIT_EXCEEDED` 拒绝，重复 ID 会去重并记录。
输出包含：

- `targets`：本次可进入证据采集的目标；
- `not_selected_eligible`：合格但超出 `--max-targets` 的目标；
- `rejected`：无绑定、非 NBA、已结算、缺快照、身份冲突等及精确原因；
- `queue`：按 `PROVIDER_BOUND_AND_PENDING` / `PROVIDER_IDENTITY_NOT_ESTABLISHED` /
  `ALREADY_SETTLED` / `IDENTITY_CONFLICT` / `RESULT_CONFLICT` /
  `MISSING_OR_INVALID_PREGAME_SNAPSHOT` 分类的只读计数。

显式指定目标：

```powershell
.\.venv\Scripts\python.exe -m tools.nba_result_workflow select --data-dir data `
  --target-match-id 500j-2026-11-16-7312 --target-match-id 500j-2026-11-16-7313
```

### 2.4 生成有界请求计划（离线）

```powershell
.\.venv\Scripts\python.exe -m tools.nba_result_workflow plan --data-dir data `
  --allow-network --max-requests 7 --max-cost 0
```

`plan` 只计算请求数与端点，不联网。默认 `max_requests=0` 时状态为
`NETWORK_AUTHORIZATION_REQUIRED`；预算不足时为 `REQUEST_BUDGET_INSUFFICIENT`。

### 2.5 采集真实赛果证据（需明确网络授权）

```powershell
.\.venv\Scripts\python.exe -m tools.nba_result_workflow acquire --data-dir data `
  --allow-network --max-requests 7 --max-cost 0 --pacing-seconds 12.1
```

- 请求预算：`1 次官方赛程发现 + 每场 1 次官方页 + 每场 1 次 BDL`；可用
  `--official-game-id MATCH=GAMEID` 跳过发现页。
- BDL 频率：起始间隔至少 12.1 秒；官方页至少 1 秒。
- 无自动重试；不访问付费端点；不订阅；不注册；`--max-cost 0`。
- 凭据只从环境变量 `DSL_BDL_API_KEY` 或本地 `.DSL_BDL_API_KEY` 读取，不写入证据。
- 所有响应在落盘前检查是否含凭据；命中即失败关闭，不保留污染字节、不输出凭据。
- 原始响应保存到 `reports/result-evidence/nba-official/` 与
  `reports/result-evidence/balldontlie/`，并写 `manifest.json`；发现页文件名含运行 ID，
  不覆盖历史发现页。
- 已验证目标可被缓存复用；缓存必须带原始 `source_observed_at` / 官方与 BDL 观测时间
  及文件摘要，缺失或不一致时拒绝，不用当前时间代替。
- 官方发现日默认取北京比赛日减一天；UTC 开球在 `08:00–16:00` 时标记
  `AMBIGUOUS`，必须显式提供 `--official-date MATCH=YYYY-MM-DD` 或
  `--official-game-id MATCH=GAMEID`，不会猜测或自动增加发现请求。
- `--output` 与 `--evidence-dir` 不能解析到 `data/`、七个受保护存储、
  `.refresh_state.json`、凭据文件或保留证据路径；相对路径、`..`、符号链接、
  junction 与硬链接别名都会被拒绝。

### 2.6 严格批量预览（离线）

```powershell
.\.venv\Scripts\python.exe -m tools.nba_result_workflow preview --data-dir data
```

复用既有 `tools.nba_confirmed_result.preview_batch()`，输出：

```text
accepted target set
snapshot ids + digests
official / BDL game ids
verified final scores
settlement / evaluation ids
current generation
seven-store hashes
preview_sha256
write scope
```

被拒绝的目标不会静默进入 accepted 集；预览不授权执行。

### 2.7 执行（需单独生产授权）

只有操作者批准精确预览后，才使用既有入口：

```powershell
$env:DSL_RUNTIME_WRITES_ENABLED = "true"
.\.venv\Scripts\python.exe -m tools.nba_confirmed_result `
  --targets-file reports\result-evidence\preview-targets.json `
  --execute --expected-preview-sha256 <preview_sha256> `
  --receipt reports\result-evidence\execution-receipt.json
```

只写 `daily_matches.json`、`settlements.json`、`evaluation_rows.json`；
其余四库必须字节不变。一次执行 = 一次锁段 = 一次代号递增 = 一份回执；
不自动重试、不回滚、不做广域刷新或 Canonical 对账。

### 2.8 读取评估与覆盖

```powershell
.\.venv\Scripts\python.exe -m utils.evidence_status
curl.exe http://127.0.0.1:5000/api/evaluation-summary
curl.exe http://127.0.0.1:5000/api/status
```

### 2.9 足球历史赛果（离线选择 / 有界获取 / 只读预览）

离线选择「已完赛、缺有效比分、但有合法赛前快照」的足球目标：

```powershell
.\.venv\Scripts\python.exe -m tools.football_result_workflow select `
  --data-dir data --max-targets 40 --output reports\football-selection.json
```

有界获取指定日期的完场页（需操作者单独批准网络；每个日期最多一次请求，无自动重试）：

```powershell
.\.venv\Scripts\python.exe -m tools.football_result_workflow acquire `
  --data-dir data --date 2026-10-29 --date 2026-11-01 `
  --allow-network --max-requests 2
```

只读预览（不写七个受保护存储）：

```powershell
.\.venv\Scripts\python.exe -m tools.football_result_workflow preview `
  --data-dir data --evidence-dir reports\football-result-evidence
```

- 源行只按 `(sport, date, home, away)` 精确匹配 Canonical；`500w-...-<n>` 行位置
  ID **不是** Canonical 身份，绝不写入结算或评估引用。
- 主客反向只报 `ORIENTATION_CONFLICT`，不自动交换；同一队对多条 Canonical 记录
  报 `AMBIGUOUS_CANONICAL_MATCH`；重复/冲突源比分拒绝。
- 预览只输出候选、拒绝原因、`settlement_id` / `evaluation_id`、generation、
  七库摘要与 `preview_sha256`。`select` / `acquire` / `preview` / `run` **不执行写入**。
- 受控历史结算执行（需独立操作授权、`DSL_RUNTIME_WRITES_ENABLED=true`、七库快照处于一致态，且预览必须为 `EXECUTION_GRADE` / `execution_eligible=true`；若现存预览为 `RESEARCH_ONLY` 如既有 `preview-corrected.json`，会被拒绝且须先离线重放生成 `EXECUTION_GRADE` 预览）：

```powershell
.\.venv\Scripts\python.exe -m tools.football_result_workflow execute `
  --data-dir data `
  --evidence-dir reports\historical-football-replay\evidence `
  --preview reports\historical-football-replay\evidence\preview.json `
  --expected-preview-sha256 <PREVIEW_SHA256> `
  --target-manifest reports\phase7a\football-history\evidence\manifest.json `
  --expected-target-manifest-sha256 <TARGET_MANIFEST_SHA256> `
  --replay-manifest reports\historical-football-replay\evidence\manifest.json `
  --expected-replay-manifest-sha256 <REPLAY_MANIFEST_SHA256> `
  --expected-generation <GEN> `
  --expected-store-hashes reports\...\final-digests.json `
  --confirm-production-write `
  --receipt reports\historical-football-exec-receipt.json `
  --backup-dir reports\historical-football-backups
```

- `execute` 严格只改写 `daily_matches.json`、`settlements.json`、`evaluation_rows.json` 三库，其余四个受保护存储保持字节不变；不伪造 `RefreshLease` 完成标记，写入后回执诚实标记 `STALE_EXPECTED_TARGETED_MUTATION`，等待后续正常刷新重建一致性快照；若提交中途异常则保留三库原始 `.bak` 备份并返回退出码 `5`（`PARTIAL_WRITE`），绝不静默回滚。

## 3. 证据与缓存

默认证据目录：`reports/result-evidence/`（Git 本地排除）。

```text
reports/result-evidence/
├── manifest.json                 # 最近一次运行的目标、请求与验证结果
├── runs/<run_id>.json            # 每次运行的完整清单
├── preview-targets.json          # 可交给 tools.nba_confirmed_result 的目标
├── preview.json                  # 严格预览
├── nba-official/
│   ├── nba-discovery-<date>.response
│   └── nba-game-<gameId>.response
└── balldontlie/
    └── bdl-<gameId>.response
```

每个请求记录：provider、endpoint、`started_at`、`observed_at`、HTTP 状态、
响应字节数、SHA-256、目标 match id、provider game id、代码 SHA。
**不记录凭据。**

## 4. 边界

- **足球**：`wanchang` 是足球完场源；支持 `e=YYYY-MM-DD` 日期参数，但历史抓取需单独授权。
  缺失比分不补造；历史盘口方向仍为 `PARTIAL`。`tools.football_result_workflow`
  的 `select` / `acquire` / `preview` / `run` 只做选择、有界获取与只读预览，不执行结算写入；
  受控 `execute` 仅可在绑定既有清单、`EXECUTION_GRADE` 预览、预期摘要/代数及
  `--confirm-production-write` 下更新三库（Canonical 比分、结算、评估行），且其余四库字节不变。
- **非 NBA 篮球**：当前没有获准的竞赛兼容赛果源，保持 `SOURCE_NOT_AVAILABLE`；
  不得把 NBA 官方/BDL 工具用于 WNBA、德篮甲、欧篮联、西篮甲、巴西 LDB 等赛事。
- **身份**：联赛编号、队名相似、同日时间接近都不是独立身份证据；不得自动归并
  `500j` / `500lq` 或转移 provider id。
- **评估**：3 场结算不等于 3 次正确预测；小样本不用于声明模型优越性。
- **授权**：`--allow-network`、`--execute`、`DSL_RUNTIME_WRITES_ENABLED=true`
  都是软件门，不替代操作者批准。

## 5. 持续前瞻足球评估循环（Phase 7-B 起的日常流程）

> 无人值守调度器**不建**；以下每一步都是操作者手工执行的显式操作，
> 各自需要其授权范围（见 §4 授权边界）。原始研究起点
> `2026-11-29T19:58:02.642530+08:00`（20 场首批队列）永久保留。

1. **重估市场新鲜度**：读取 `/api/status`（只读端点）与 `.refresh_state.json`。
2. **必要时刷新**：`DSL_RUNTIME_WRITES_ENABLED=true python -m utils.scraper`
   （一次执行；刷新后复基线 generation 与七库摘要）。
3. **核验新合格未来 V1 快照**：重跑
   `reports/phase7a/prospective-football/select-eligible-fixtures.py`（只读）。
4. **捕获新 V2 影子**：`tools.football_shadow_capture capture --enable`
   （显式 `--match-id` 绑定批准目标集；上限按批准；输出目录沿用
   `reports/phase7a/prospective-football/shadows/` 或新批次目录）。
5. **保留既有不可变队列**：已捕获工件绝不覆盖/重生成（工具本身强制
   `ALREADY_CAPTURED` / `SHADOW_ARTIFACT_IMMUTABLE`）。
6. **评估已落定队列**：`tools.football_shadow_capture evaluate --enable`
   （对既有 shadows 目录运行；幂等；PENDING 保持 PENDING）。
7. **报告累计研究覆盖**：真实影子数 / 配对评估数 / PENDING 数 /
   唯一物理赛事数 / 联赛数 / 两类时序分类计数 / 前瞻观测周期。

边界：批次目标必须显式有界；跨批次不得产生重复物理事件证据（捕获前
身份歧义检查按 Canonical 北京比赛日 + 两队拒绝孪生）；时序分类冻结
（`SAME_CYCLE` 优先，`SAME_EVIDENCE_CUTOFF_COMPUTED_LATER` 如实分层）；
前瞻证据不计入任何回放/历史研究队列。

## 6. NBA 赛程证据与历史赛果的口径区分（Phase 7-B 更正）

- **历史赛果证据 ≠ 未来赛程覆盖**：对已结算历史比赛（如
  `500j-2026-11-16-7314`）取得的双源证据只用于确认历史结果，
  **不得**计为"未来赛程补全覆盖"。
- 未来赛程工作必须：选真实未来 NBA 赛事 → 既有赛程 provider 工作流 →
  核验 provider game id / 未来开赛 / 主客队 id / 观测新鲜度 →
  拒绝跨源身份歧义；只读采集与生产 `apply_nba_schedule_time_enrichment`
  写入是**两种不同授权**。
- 不得通过对两个歧义 Canonical 表示同时补全赛程制造重复预测机会；
  Canonical 归并保持 NO-GO。
