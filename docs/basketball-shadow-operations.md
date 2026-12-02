# 篮球影子运营 Runbook

前瞻影子预测的自动化运营手册：调度、数据新鲜度、请求预算、故障处置与部署步骤。

> 适用范围：`research/ops.py`、`tools/nba_shadow_ops.py`、`tools/nba_shadow_scheduler.py`，
> 以及 `research/cli.py` 的 `shadow-*` 子命令。
> 契约层设计见 `docs/basketball-research-foundation.md` 第十三节。

---

## 1. 一次运营周期做什么

```text
shadow-run-once
├── 0  时钟校验（回拨即 BLOCKED_CLOCK_INTEGRITY，不发请求）
├── 1  赛程刷新（缓存 900s；窗口临近必刷）→ 写 schedule_games + revisions
├── 2  增量历史（吸收本周期观测里的 FINAL；更早缺口按数据源比赛日补）
├── 3  赛程生命周期更新（状态可能已变 FINAL）
├── 4  球队状态新鲜度门禁（不通过则不出预测）
├── 5  窗口内比赛生成两个冻结模型的预测 → append-only 证据库
├── 6  赛后结果关联（复用本周期观测，零额外请求）
├── 7  采集状态推导（含漏采与原因）
└── 8  计算下一次建议执行时间
```

**一次周期最多 3 次请求**，且优先复用同一份载荷：赛程发现窗口（北京昨天 → 未来 3 天）
一次请求就同时覆盖「新赛程」与「刚结束的比赛结果」。

## 2. 两个数据库

| 文件 | 内容 | 可变性 |
| --- | --- | --- |
| `var/research-shadow/shadow.sqlite3` | 预测、结果、采集尝试、审计事件 | **append-only**（4 个触发器） |
| `var/research-shadow/ops.sqlite3` | 赛程生命周期、增量历史、请求预算、运行记录 | 可变，每次变更留 revision |

两者都在 `var/` 下，被 `.gitignore` 排除，且与 `data/`、`reports/` 分离：
清理报告不会删除长期运营数据。

## 3. 常用命令

```bash
# 初始化增量历史（只需一次，从已认证研究数据集导入）
python -m research.cli shadow-seed-history \
  --research-games reports/phase8a/research-dataset/research-games.json

# 跑一个运营周期（真实网络，需 G2/G3 授权）
DSL_SHADOW_LIVE_CAPTURE=1 python -m research.cli shadow-run-once \
  --live --authorize-live-capture

# 只看不写（离线重放，产物标 INJECTED_REPLAY）
python -m research.cli shadow-run-once --replay \
  --at 2026-12-03T22:20:00+00:00 --observations obs.json

python -m research.cli shadow-operational-status   # 调度/覆盖/新鲜度/证据进度
python -m research.cli shadow-health               # 健康检查，不健康返回码 2
python -m research.cli shadow-daily-report --out reports/<dir>/daily.md
python -m research.cli shadow-scheduler-plan       # 只打印计划，不注册任何东西
```

## 4. 请求预算（冻结）

| 项 | 值 | 依据 |
| --- | --- | --- |
| 每周期上限 | 3 | 赛程 1 + 结果补 2 |
| 每日上限 | 20 | 北京日结算 |
| 最小间隔 | 60 s | 实测 12.1 s 不够：5 次请求（间隔 50–81 s）即 429 |
| 连续失败熔断 | 5 次 | 之后退避 7200 s |
| 429 退避 | 300 s 起指数增长 | 尊重 `Retry-After` |
| 重定向 | 一律阻断 | `allow_redirects=False` |
| 隐式重试 | 禁止 | 失败即返回，由预算决定下次 |

预算计数在 `request_ledger` 表里持久化，**跨进程**生效；失败请求同样计数。

> ⚠️ 在供应商限额被可靠核验之前，**不得**启用长期无人值守的真实网络运营。

## 4.5 日期映射与 tzdata

数据源的 `dates[]` 按**美国东部比赛日**过滤。运营层因此：

1. 优先用载荷里的 `source_date`（`provider_date_basis = SOURCE_DATE`）；
2. 缺失时用 `America/New_York`（IANA，含夏令时）换算，并标记 `DERIVED_KICKOFF`；
3. 每个周期核对 `provider_date` 与开赛时刻在美东时区下的日期是否一致，
   只要有一条 `SOURCE_DATE` 行对不上 → `BLOCKED_SCHEDULE_DATE_INTEGRITY`，不出预测。

Windows 的 `zoneinfo` 不附带时区库，因此 `requirements.txt` 显式依赖 `tzdata`。
缺该依赖时运营层会阻断（而不是退回固定 UTC-5 猜测）。

## 5. 数据新鲜度门禁

判据不是「历史最后一场有多新」，而是：

```text
已知赛程中，开赛时间早于 (预测截止 - 6h)、状态非延期/取消、
且不在 history_games 里的比赛 → 存在缺口 → BLOCKED_STALE_TEAM_STATE
```

后者能抓到「结果采集断了两天」这种真实缺口，前者不能。

## 6. 漏采记账

`capture_attempts` 只在「窗口打开时跑过周期」才留痕。若整段窗口内一次都没跑，
计数器保持 0，但比赛已永久不可采集。因此漏采由三张表独立推导：

| 原因 | 含义 | 可否补救 |
| --- | --- | --- |
| `NO_CYCLE_RAN_DURING_WINDOW` | 窗口期内系统没运行 | 否 |
| `DISCOVERED_AFTER_WINDOW_CLOSED` | 窗口关闭后才首次发现该比赛 | 否 |
| `CYCLE_BLOCKED_BY_TEMPORAL_GUARD` | 跑了但被时间守卫拒绝 | 否 |
| `CYCLE_FAILED_DURING_WINDOW` | 跑了但周期失败 | 否 |

**任何情况下都不回填**：错过窗口的比赛只会被记为漏采，绝不生成事后预测。

## 7. Windows 部署（本机已核验的步骤）

```powershell
# 1. 查看计划（不注册）
.venv\Scripts\python.exe -m research.cli shadow-scheduler-plan

# 2. 授权后注册（需要操作者显式同意 G3）
.venv\Scripts\python.exe -m research.cli shadow-scheduler-install `
  --authorize-scheduler-install --interval-minutes 15

# 3. 确认注册状态
schtasks /Query /TN DailySportsLottery-ShadowOps /FO LIST

# 4. 立即手动触发一次（验证任务本身可跑）
schtasks /Run /TN DailySportsLottery-ShadowOps

# 5. 卸载
.venv\Scripts\python.exe -m research.cli shadow-scheduler-uninstall `
  --authorize-scheduler-install
```

注册的任务只运行 `var/research-shadow/run-shadow-once.bat`，该包装脚本内容为：

```bat
@echo off
cd /d "<仓库根>"
set DSL_SHADOW_LIVE_CAPTURE=1
"<仓库根>\.venv\Scripts\python.exe" -m research.cli shadow-run-once --live --authorize-live-capture
```

不写注册表、不建服务、不碰生产任务。停止方式：`schtasks /End /TN DailySportsLottery-ShadowOps`
或直接卸载。

Linux 可选适配：`shadow-scheduler-plan --format systemd` 生成 unit 文本，**未在本机验证**。

## 8. 故障处置

| 症状 | 含义 | 处置 |
| --- | --- | --- |
| `BLOCKED_BACKOFF` | 429 后仍在退避窗口 | 等 `blocked_until`，不要手动绕过 |
| `BLOCKED_REQUEST_BUDGET` | 今日/本周期预算用尽 | 次日再跑，检查是否有异常循环 |
| `BLOCKED_STALE_TEAM_STATE` | 历史有缺口 | 看 `overdue_games`，先补结果再出预测 |
| `BLOCKED_CLOCK_INTEGRITY` | 系统时钟回拨 | 校时后重跑；不要改历史记录 |
| `shadow_runner_already_running` | 另一个周期在跑 | 正常；锁在进程退出时由 OS 释放 |
| 账本审计 `PASS=false` | 证据完整性异常 | 停止采集，保留现场，不要改库 |
| `BLOCKED_SCHEDULE_DATE_INTEGRITY` | 日期映射不自洽或缺 tzdata | 检查 `schedule_date_integrity` 明细；不要放宽 |

## 9. 备份与恢复

- 两个 sqlite 文件可整体复制；`shadow.sqlite3` 用 `sqlite3 .backup` 或直接拷贝
  （WAL 模式下先 `PRAGMA wal_checkpoint(TRUNCATE)`）。
- 恢复只需把文件放回 `var/research-shadow/`；`ops.sqlite3` 缺失会重建，
  但 `shadow.sqlite3` 丢失意味着预测证据丢失，**不可重建**。
- 迁移只做加列（`ALTER TABLE ... ADD COLUMN`），不重建表、不改既有行。
