"""
Football V2 shadow candidate —— 联赛环境校准的泊松（隔离实验，不进生产）
=====================================================================

Phase 6-B Workstream D 引入；Phase 6-C Workstream A 完成因果完整性修正。

V1 数学审计（reports/phase6b/football-v1-mathematical-audit/）确认的主要限制：

- 期望进球分布被结构性压缩（λ_home std ≈ 0.13、draw 概率全队列 0.26–0.30）；
- Elo → 攻防评分斜率仅 0.15/400，且 1165/1168 队样本量低于先验收缩阈值；
- 模型完全没有联赛进球环境项（base_rate=1.35 全局常数）；
- Dixon-Coles rho 只移动平局"水平"，不改变平局"排序"（AUC 对 rho 不敏感）。

本候选 **只** 做一件事：用**因果（settled_at < prediction_generated_at）的联赛
场均总进球先验**重校 λ 总量，再复用生产 `models.poisson_model` 的比分矩阵与
Dixon-Coles 修正重推胜平负。不引入外部依赖、不拟合自由参数（平滑 α=1 与全局
先验 2.7 = base_rate×2 都是文档化常数）、绝不使用赔率（保持纯模型边界）、
绝不改写生产模型或历史快照。

因果完整性契约（Phase 6-C Workstream A，全部 fail-closed）
----------------------------------------------------------
1. **时间一律解析为带时区 datetime 并归一到 UTC 比较**——绝不比较 ISO 字符串：
   不同时区偏移的字符串序 ≠ 时间序（如 ``2026-11-02T01:00+08:00`` 实际早于
   ``2026-11-01T16:00Z``）。缺失、畸形、naive（无时区）的时间一律拒绝，
   绝不编造时区偏移。
2. **因果边界严格**：``settled_at < prediction_generated_at``（同一时刻不算，
   等价时刻不同偏移同样不算）；赛果恰好在预测截点结算的不进入先验。
3. **可辩护时序**：每条被评分预测必须 ``prediction_generated_at < kickoff_at``；
   每条贡献者必须 ``settled_at > kickoff_at``（结算晚于开赛）。
4. **贡献者完整性**（研究走查与前瞻捕获共用 ``validate_contributor_row``
   同一契约）：贡献者满足完整时序链
   ``historical_prediction_at < historical_kickoff_at < historical_settled_at
   < target_prediction_cutoff``；一个物理赛事（开赛**北京日**（由 aware 时间戳
   换算，绝不用字符串切片）+ 双方队名，顺序无关）至多贡献一次；目标行自身的
   物理事件（含其重复 Canonical 孪生）绝不进入自己的先验；最终比分只来自
   评估行自身携带的不可变 ``final_score`` 字段——绝不接受调用方注入的总进球
   映射；去重/冲突**按目标截点可得证据评估**：更晚才出现的冲突记录**绝不**
   回溯压制更早目标已作出的合法贡献；缺有效比分的行不贡献（但仍可被评分）。
5. **数值输入完整性**：λ 必须为有限正数（NaN/inf/≤0/非数值一律拒绝而非静默
   截断）；先验总量与缩放因子必须有限；输出概率必须 0≤p≤1 且和为 1。
6. **单侧 λ 上限的等比保持局限（显式文档化）**：缩放后单侧 λ 触到 [0.05, 6.0]
   稳定性边界时，主客**等比关系不再保持**（另一侧仍按比例缩放）。该局限按
   原样保留（不改变候选数学），但每次输出都显式携带 ``ratio_preserved`` 与
   ``scaling_note``，绝不让调用方误以为比例未被改动。

边界（不可绕过）：
- 这是 `RETROSPECTIVE_WALK_FORWARD_RESEARCH` 的评估对象，不是生产模型；
- 不替换 `football-coldstart-1`，不改 `config.MODEL_VERSIONS`；
- 生产路径（scraper / predictor）不 import 本模块；
- 评估只能使用不可变评估行中**预测时刻已存在**的特征
  （λ、联赛、Elo、settled_at、比分）；攻防评分未持久化，故本候选不使用。
"""
from __future__ import annotations

import bisect
import hashlib
import json
import math
from datetime import datetime, timedelta, timezone
from typing import Iterable, Sequence

from models.poisson_model import score_matrix, win_draw_loss
import config

#: 北京时区（本模块本地定义，避免 models → utils 新增依赖边）
BEIJING_TZ = timezone(timedelta(hours=8))

#: 影子候选显式版本号（与生产版本命名空间隔离）
MODEL_VERSION = "football-v2-league-env-shadow"
MODEL_NAME = "elo-poisson-dixon-coles-league-env"

#: 拉普拉斯平滑 α（与既有因果基线一致的文档化常数，不从队列拟合）
LAPLACE_ALPHA = 1.0
#: 全局总进球先验 = base_rate × 2（文档化常数）
GLOBAL_TOTAL_GOALS_PRIOR = 2.7

#: 单侧 λ 稳定性边界（复用既有实现的文档化常数；触界时等比关系不再保持）
LAMBDA_FLOOR = 0.05
LAMBDA_CAP = 6.0
#: 缩放因子边界（文档化常数）
SCALE_FACTOR_FLOOR = 0.5
SCALE_FACTOR_CAP = 2.0


class FootballV2IntegrityError(ValueError):
    """因果/数值完整性契约失败的基类（fail closed，绝不静默修正）。"""


class TemporalIntegrityError(FootballV2IntegrityError):
    """时间缺失、畸形或 naive（无时区）——绝不编造时区偏移。"""


class ContributorIntegrityError(FootballV2IntegrityError):
    """先验贡献者违反因果边界、身份冲突或携带非法比分。"""


class InvalidNumericInputError(FootballV2IntegrityError):
    """数值输入非法（非数值 / NaN / inf / ≤0）——绝不静默截断。"""


def parse_causal_datetime(value, *, field: str) -> datetime:
    """
    解析 ISO 时间为 **带时区** datetime 并归一到 UTC。

    缺失、非字符串、畸形、naive（无时区）一律抛 ``TemporalIntegrityError``；
    绝不接受任意"假定偏移"，绝不编造时区。
    """
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise TemporalIntegrityError(f"NAIVE_TIME_REJECTED:{field}")
        return value.astimezone(timezone.utc)
    if not isinstance(value, str) or not value.strip():
        raise TemporalIntegrityError(f"MISSING_TIME:{field}")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        raise TemporalIntegrityError(f"MALFORMED_TIME_REJECTED:{field}")
    if parsed.tzinfo is None:
        raise TemporalIntegrityError(f"NAIVE_TIME_REJECTED:{field}")
    return parsed.astimezone(timezone.utc)


def _validate_positive_finite(value, *, field: str) -> float:
    """λ / 先验等核心数值输入：必须为有限正数（bool 与非数值一律拒绝）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidNumericInputError(f"INVALID_NUMERIC_INPUT:{field}")
    number = float(value)
    if not math.isfinite(number):
        raise InvalidNumericInputError(f"NON_FINITE_NUMERIC_INPUT:{field}")
    if number <= 0:
        raise InvalidNumericInputError(f"NON_POSITIVE_NUMERIC_INPUT:{field}")
    return number


def _integer_total_goals(home, away) -> float | None:
    """
    校验并合成真实全场总进球（来自不可变评估行的 ``final_score``）。

    双方都必须是**非负整数**（int，或值为整数的 float——比分不可能有小数）；
    任一侧缺失/负数/非整数/非有限 → ``None``（该行不进入先验，但可被评分）。
    """
    def _side(v):
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        f = float(v)
        if not math.isfinite(f) or f < 0 or f != int(f):
            return None
        return f

    h, a = _side(home), _side(away)
    if h is None or a is None:
        return None
    return h + a


def physical_event_key(kickoff_at, home_team, away_team) -> tuple:
    """
    物理赛事身份键（用于先验贡献去重）：开赛**北京日** + 双方队名（顺序无关）。

    ``kickoff_at`` 为带时区 datetime 或可解析的 ISO 字符串：一律解析为 aware
    后**换算到北京时区**再取自然日——绝不用裸字符串切片当权威日期换算
    （不同偏移下 ``[:10]`` 会给出错误的分组日）。

    只用于「同一物理赛事不得重复贡献」这一窄目的；它**不是** Canonical 身份、
    不参与 ``same_event()``、不授权任何归并。队名拼写变体不会互相去重
    （只有可证明的同一书写才去重；别名等价必须由独立人工证据建立）。
    """
    kickoff_dt = kickoff_at if isinstance(kickoff_at, datetime) else None
    if kickoff_dt is None:
        kickoff_dt = parse_causal_datetime(kickoff_at, field="physical_event_key.kickoff_at")
    beijing_date = kickoff_dt.astimezone(BEIJING_TZ).date().isoformat()
    teams = sorted([str(home_team or ""), str(away_team or "")])
    return (beijing_date, tuple(teams))


def contributor_evidence_digest(contributor: dict) -> str:
    """贡献者证据摘要（评估行 id + Canonical id + 比分 + 结算时间的规范 JSON）。"""
    payload = json.dumps({
        "match_id": str(contributor.get("match_id") or ""),
        "evaluation_id": str(contributor.get("evaluation_id") or ""),
        "total_goals": contributor.get("total_goals"),
        "settled_at": str(contributor.get("settled_at") or ""),
    }, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def validate_contributor_row(row: dict) -> tuple[dict | None, str | None]:
    """
    共享贡献者校验契约（研究走查与前瞻捕获共用同一实现）。

    时序硬约束（全部严格、UTC 归一）：

        historical_prediction_at < historical_kickoff_at
        historical_kickoff_at   < historical_settled_at
        historical_settled_at   < target_prediction_cutoff   （由调用方执行）

    返回 ``(贡献者记录, None)`` 或 ``(None, 排除原因)``；时间缺失/畸形/naive、
    时序违反、比分非法、身份缺失一律拒绝（绝不编造或静默修正）。
    贡献者记录携带 ``match_id`` / ``evaluation_id`` / ``total_goals`` /
    ``settled_at``（原始串）/ ``settled_utc`` / ``physical_event_key``（北京日）。
    """
    mid = row.get("match_id")
    if not isinstance(mid, str) or not mid.strip():
        return None, "CONTRIBUTOR_IDENTITY_MISSING"
    try:
        prediction = parse_causal_datetime(row.get("prediction_generated_at"),
                                           field="contributor.prediction_generated_at")
        kickoff = parse_causal_datetime(row.get("kickoff_at"), field="contributor.kickoff_at")
        settled = parse_causal_datetime(row.get("settled_at"), field="contributor.settled_at")
    except TemporalIntegrityError as exc:
        return None, str(exc).split(":")[0]
    if not prediction < kickoff:
        return None, "CONTRIBUTOR_POST_KICKOFF_PREDICTION"
    if not kickoff < settled:
        return None, "CONTRIBUTOR_CHRONOLOGY_VIOLATION"
    total = _integer_total_goals(
        (row.get("final_score") or {}).get("home"),
        (row.get("final_score") or {}).get("away"),
    )
    if total is None:
        return None, "CONTRIBUTOR_INVALID_SCORE"
    home_team = row.get("home_team")
    away_team = row.get("away_team")
    if not home_team or not away_team:
        return None, "CONTRIBUTOR_IDENTITY_MISSING"
    try:
        key = physical_event_key(kickoff, home_team, away_team)
    except TemporalIntegrityError:
        return None, "CONTRIBUTOR_IDENTITY_MISSING"
    return {
        "match_id": mid,
        "evaluation_id": str(row.get("evaluation_id") or ""),
        "league": str(row.get("league") or ""),
        "settled_at": row.get("settled_at"),
        "settled_utc": settled,
        "total_goals": total,
        "physical_event_key": key,
    }, None


def assemble_asof_contributors(
    rows: Iterable[dict],
    *,
    prediction_cutoff_utc: datetime,
    target_physical_key: tuple | None = None,
    league: str | None = None,
    sport_filter: str | None = "football",
) -> tuple[list[dict], dict]:
    """
    在**单一预测截点**下装配因果贡献者（与走查的逐目标推进同一语义）。

    - 只收 ``settled_utc < prediction_cutoff_utc`` 的行（截点后证据不可见）；
    - 去重/冲突按截点时刻可得证据评估：同物理事件先到者贡献；总进球一致 →
      只计一次；不一致 → 该键全部成员排除（冲突在截点前不存在就不影响）——
      **绝不**因更晚才出现的冲突记录回溯压制更早的合法贡献；
    - 目标自身物理事件（含孪生）绝不入池；联赛 / 运动过滤按参数。

    返回 ``(贡献者列表, 诊断)``；贡献者按结算时间升序，携带
    ``contributor_evidence_digest`` 可直接复用。
    """
    diag = {
        "rows_scanned": 0,
        "sport_or_league_filtered": 0,
        "exclusion_reasons": {},
        "settled_at_or_after_cutoff": 0,
        "target_event_excluded": 0,
        "duplicate_contributions_suppressed": 0,
        "contributor_keys_conflicted": 0,
        "contributor_rows_suppressed_by_conflict": 0,
    }
    eligible: list[dict] = []
    for row in rows:
        diag["rows_scanned"] += 1
        if sport_filter is not None and str(row.get("sport") or "") != sport_filter:
            diag["sport_or_league_filtered"] += 1
            continue
        if league is not None and str(row.get("league") or "") != str(league):
            diag["sport_or_league_filtered"] += 1
            continue
        contributor, reason = validate_contributor_row(row)
        if contributor is None:
            diag["exclusion_reasons"][reason] = diag["exclusion_reasons"].get(reason, 0) + 1
            continue
        if not contributor["settled_utc"] < prediction_cutoff_utc:
            diag["settled_at_or_after_cutoff"] += 1
            continue
        if target_physical_key is not None and contributor["physical_event_key"] == target_physical_key:
            diag["target_event_excluded"] += 1
            continue
        eligible.append(contributor)

    eligible.sort(key=lambda c: (c["settled_utc"], c["match_id"]))
    contributors: list[dict] = []
    by_key: dict[tuple, float] = {}
    conflicted_keys: set[tuple] = set()
    suppressed_by_conflict = 0
    for contributor in eligible:
        key = contributor["physical_event_key"]
        if key in conflicted_keys:
            suppressed_by_conflict += 1
            continue
        previous = by_key.get(key)
        if previous is None:
            by_key[key] = contributor["total_goals"]
            entry = dict(contributor)
            entry["contributor_evidence_digest"] = contributor_evidence_digest(contributor)
            contributors.append(entry)
        elif previous == contributor["total_goals"]:
            diag["duplicate_contributions_suppressed"] += 1
        else:
            conflicted_keys.add(key)
            contributors = [c for c in contributors if c["physical_event_key"] != key]
            diag["contributor_keys_conflicted"] += 1
            suppressed_by_conflict += 1
    diag["contributor_rows_suppressed_by_conflict"] = suppressed_by_conflict
    return contributors, diag


def league_environment_prior(
    history_rows: Sequence[dict],
    league: str,
    *,
    as_of: datetime,
    alpha: float = LAPLACE_ALPHA,
    global_prior: float = GLOBAL_TOTAL_GOALS_PRIOR,
) -> dict:
    """
    因果联赛环境先验（显式、可强制的因果契约）。

    契约（违反即抛 ``ContributorIntegrityError``，绝不静默忽略）：

    - ``as_of`` 必须是带时区 datetime；每条 ``history_rows`` 必须携带可解析的
      带时区 ``settled_at``，且严格 ``settled_at < as_of``（调用方在推进历史池
      时已保证；此处作为最后一道防线再次强制）；
    - ``total_goals`` 必须是有限非负整数（比分不可能为负或小数）；
    - 同一 ``match_id`` 或同一物理事件键在 ``history_rows`` 内出现两次即冲突：
      比分一致时只计一次；比分不一致时**全部拒绝**（绝不任选一条）。

    返回先验总进球与观测数；观测不足时按 Laplace α 向全局先验收缩
    （绝不返回 NaN 或伪造观测数）。数学与既有实现完全一致（不改候选数学）。
    """
    if getattr(as_of, "tzinfo", None) is None:
        raise TemporalIntegrityError("NAIVE_TIME_REJECTED:as_of")
    as_of_utc = as_of.astimezone(timezone.utc)

    totals: list[float] = []
    contributor_ids: list[str] = []
    seen_ids: set[str] = set()
    seen_keys: dict[tuple, float] = {}
    for row in history_rows:
        if str(row.get("league") or "") != str(league or ""):
            continue
        settled = parse_causal_datetime(row.get("settled_at"), field="contributor.settled_at")
        if not settled < as_of_utc:
            raise ContributorIntegrityError("CAUSAL_BOUNDARY_VIOLATION:settled_at>=as_of")
        total = row.get("total_goals")
        if isinstance(total, bool) or not isinstance(total, (int, float)) \
                or not math.isfinite(float(total)) or float(total) < 0 or float(total) != int(total):
            raise ContributorIntegrityError("INVALID_CONTRIBUTOR_TOTAL_GOALS")
        mid = str(row.get("match_id") or "")
        if mid in seen_ids:
            raise ContributorIntegrityError("DUPLICATE_CONTRIBUTOR_IDENTITY")
        key = row.get("physical_event_key")
        if key is None:
            # 直接 API 调用方可能只携带 (league, total_goals, settled_at, match_id)：
            # 有完整物理身份时按物理事件去重（北京日归一）；无身份或时间不可解析时
            # 退化为仅按 Canonical ID 去重（绝不产生退化碰撞键导致的伪冲突）。
            kickoff = row.get("kickoff_at")
            home = str(row.get("home_team") or "")
            away = str(row.get("away_team") or "")
            try:
                key = (physical_event_key(kickoff, home, away)
                       if kickoff and home and away else ("__no_physical_identity__", mid))
            except TemporalIntegrityError:
                key = ("__no_physical_identity__", mid)
        previous = seen_keys.get(key)
        if previous is not None:
            if previous != float(total):
                raise ContributorIntegrityError("CONTRIBUTOR_SCORE_CONFLICT")
            continue  # 同一物理赛事（比分一致）：至多贡献一次
        seen_ids.add(mid)
        seen_keys[key] = float(total)
        totals.append(float(total))
        contributor_ids.append(mid)

    k = len(totals)
    mean_observed = (sum(totals) / k) if k else None
    prior = (sum(totals) + alpha * global_prior) / (k + alpha) if k or alpha else global_prior
    return {
        "league": league,
        "observed_matches": k,
        "observed_mean_total_goals": mean_observed,
        "smoothed_prior_total_goals": prior,
        "global_prior_total_goals": global_prior,
        "alpha": alpha,
        "contributor_ids": sorted(contributor_ids),
        "as_of": as_of_utc.isoformat(),
    }


def predict_v2_probabilities(
    lambda_home: float,
    lambda_away: float,
    prior_total_goals: float,
    *,
    rho: float | None = None,
) -> dict:
    """
    用联赛环境先验重校 λ 总量后，经生产比分矩阵重推胜平负（纯函数）。

    - 只缩放总量（保持 V1 的主客比例），不改动 λ 的相对结构；
    - 缩放因子有界 [0.5, 2.0]，防止极端先验扭曲；
    - 单侧 λ 触到 [0.05, 6.0] 稳定性边界时**等比关系不再保持**——该局限按
      原样保留（不改数学），但输出显式携带 ``ratio_preserved`` 与
      ``scaling_note``（``PER_SIDE_CAP_BOUND_RATIO_ADJUSTED``）；
    - 比分矩阵与 Dixon-Coles 修正完全复用生产 ``models.poisson_model``；
    - 输入必须为有限正数（NaN/inf/≤0/非数值/bool 一律 ``InvalidNumericInputError``，
      绝不静默截断）；输出概率必须合法归一（0≤p≤1 且和为 1）；
    - 返回概率为纯模型概率（**绝不**融合赔率）。
    """
    lam_h_in = _validate_positive_finite(lambda_home, field="lambda_home")
    lam_a_in = _validate_positive_finite(lambda_away, field="lambda_away")
    prior_in = _validate_positive_finite(prior_total_goals, field="prior_total_goals")

    if rho is None:
        rho = config.MODEL_CONFIG["dixon_coles_rho"]
    lam_h = max(LAMBDA_FLOOR, lam_h_in)
    lam_a = max(LAMBDA_FLOOR, lam_a_in)
    current_total = lam_h + lam_a
    if current_total <= 0:  # 理论不可达（上方已校验为正）；防御性保留
        return {"home_win": 0.0, "draw": 0.0, "away_win": 0.0,
                "scaled_lambda_home": lam_h, "scaled_lambda_away": lam_a,
                "scale_factor": 1.0, "prior_total_goals": prior_in,
                "ratio_preserved": False, "scaling_note": "DEGENERATE_LAMBDA_TOTAL"}
    raw_scale = prior_in / current_total
    scale = max(SCALE_FACTOR_FLOOR, min(SCALE_FACTOR_CAP, raw_scale))
    scaled_h = max(LAMBDA_FLOOR, min(LAMBDA_CAP, lam_h * scale))
    scaled_a = max(LAMBDA_FLOOR, min(LAMBDA_CAP, lam_a * scale))

    ratio_h = scaled_h / lam_h if lam_h > 0 else 1.0
    ratio_a = scaled_a / lam_a if lam_a > 0 else 1.0
    ratio_preserved = math.isclose(ratio_h, ratio_a, rel_tol=1e-12, abs_tol=1e-12)

    matrix = score_matrix(scaled_h, scaled_a, rho=rho)
    home, draw, away = win_draw_loss(matrix)
    probabilities = {"home_win": home, "draw": draw, "away_win": away}
    for name, p in probabilities.items():
        if not math.isfinite(p) or p < 0.0 or p > 1.0:
            raise InvalidNumericInputError(f"INVALID_PROBABILITY_OUTPUT:{name}")
    if not math.isclose(sum(probabilities.values()), 1.0, rel_tol=1e-9, abs_tol=1e-9):
        raise InvalidNumericInputError("NON_NORMALIZED_PROBABILITY_OUTPUT")
    return {
        **probabilities,
        "scaled_lambda_home": scaled_h,
        "scaled_lambda_away": scaled_a,
        "scale_factor": scale,
        "prior_total_goals": prior_in,
        "ratio_preserved": ratio_preserved,
        "scaling_note": "RATIO_PRESERVED" if ratio_preserved
        else "PER_SIDE_CAP_BOUND_RATIO_ADJUSTED",
    }


def prepare_walk_forward_rows(eval_rows: Iterable[dict]) -> tuple[list[dict], dict]:
    """
    把不可变评估行转成走查输入（只取预测时刻已存在的特征），逐条 fail-closed 校验。

    排除原因显式计数（绝不静默丢行）：缺失联赛 / 时间缺失或畸形或 naive /
    预测不早于开赛（``POST_KICKOFF_PREDICTION_REJECTED``）/ 结算不晚于开赛
    （``CHRONOLOGY_VIOLATION``）/ λ 非有限正数 / 概率类别不完整或非法 /
    赛果未知 / 物理身份缺失。缺少有效 ``final_score`` 的行**仍可被评分**
    （有 ``actual_outcome``），只是 ``prior_eligible=False``（不进入先验池）。

    概率一律按三元之和**归一化到和为 1**（既有 ``validate_row`` 同一口径），
    绝不用未归一的原始百分比直接评分。

    返回 ``(prepared_rows, diagnostics)``；``diagnostics`` 含逐原因计数与
    ``excluded_rows`` / ``scorable_rows`` / ``prior_eligible_rows``。
    """
    prepared: list[dict] = []
    reasons: dict[str, int] = {}
    prior_eligible = 0

    def _exclude(reason: str) -> None:
        reasons[reason] = reasons.get(reason, 0) + 1

    for row in eval_rows:
        mid = row.get("match_id")
        if not isinstance(mid, str) or not mid.strip():
            _exclude("MISSING_MATCH_IDENTITY")
            continue
        league = row.get("league")
        if not league or not str(league).strip():
            _exclude("MISSING_LEAGUE")
            continue
        try:
            gen = parse_causal_datetime(row.get("prediction_generated_at"),
                                        field="prediction_generated_at")
            settled = parse_causal_datetime(row.get("settled_at"), field="settled_at")
            kickoff = parse_causal_datetime(row.get("kickoff_at"), field="kickoff_at")
        except TemporalIntegrityError as exc:
            _exclude(str(exc).split(":")[0])
            continue
        if not gen < kickoff:
            _exclude("POST_KICKOFF_PREDICTION_REJECTED")
            continue
        if not settled > kickoff:
            _exclude("CHRONOLOGY_VIOLATION")
            continue
        eg = (row.get("expected_score_data") or {}).get("expected_goals") or {}
        lam_h, lam_a = eg.get("home"), eg.get("away")
        if lam_h is None or lam_a is None:
            _exclude("MISSING_EXPECTED_GOALS")
            continue
        try:
            lam_h_v = _validate_positive_finite(lam_h, field="lambda_home")
            lam_a_v = _validate_positive_finite(lam_a, field="lambda_away")
        except InvalidNumericInputError:
            _exclude("INVALID_LAMBDA_INPUT")
            continue
        probs = row.get("model_probabilities") or {}
        classes = ("home_win", "draw", "away_win")
        values = []
        invalid_probs = False
        for cls in classes:
            v = probs.get(cls)
            if isinstance(v, bool) or not isinstance(v, (int, float)) \
                    or not math.isfinite(float(v)) or float(v) < 0:
                invalid_probs = True
                break
            values.append(float(v))
        if invalid_probs:
            _exclude("INVALID_PROBABILITY_VALUES")
            continue
        total_p = sum(values)
        if total_p <= 0:
            _exclude("INVALID_PROBABILITY_VALUES")
            continue
        if row.get("actual_outcome") not in classes:
            _exclude("MISSING_OR_UNKNOWN_ACTUAL_OUTCOME")
            continue
        home_team = row.get("home_team")
        away_team = row.get("away_team")
        if not home_team or not away_team:
            _exclude("MISSING_PHYSICAL_IDENTITY")
            continue
        total_goals = _integer_total_goals(
            (row.get("final_score") or {}).get("home"),
            (row.get("final_score") or {}).get("away"),
        )
        row_eligible = total_goals is not None
        if row_eligible:
            prior_eligible += 1
        else:
            reasons["PRIOR_SCORE_UNAVAILABLE"] = reasons.get("PRIOR_SCORE_UNAVAILABLE", 0) + 1
        key = physical_event_key(kickoff, home_team, away_team)
        prepared.append({
            "match_id": mid,
            "evaluation_id": str(row.get("evaluation_id") or ""),
            "league": str(league),
            "home_team": str(home_team),
            "away_team": str(away_team),
            "prediction_generated_at": row.get("prediction_generated_at"),
            "prediction_generated_at_utc": gen,
            "settled_at": row.get("settled_at"),
            "settled_at_utc": settled,
            "kickoff_at": row.get("kickoff_at"),
            "kickoff_at_utc": kickoff,
            "lambda_home": lam_h_v,
            "lambda_away": lam_a_v,
            "total_goals": total_goals,
            "prior_eligible": row_eligible,
            "physical_event_key": key,
            "actual_outcome": row.get("actual_outcome"),
            "v1_probabilities": {c: v / total_p for c, v in zip(classes, values)},
        })

    diagnostics = {
        "exclusion_reasons": reasons,
        "excluded_rows": sum(reasons.get(k, 0) for k in reasons if k != "PRIOR_SCORE_UNAVAILABLE"),
        "scorable_rows": len(prepared),
        "prior_eligible_rows": prior_eligible,
    }
    return prepared, diagnostics


def walk_forward_v2(eval_rows: Sequence[dict]) -> tuple[list[dict], dict]:
    """
    严格时序走查（UTC 归一后的 datetime 比较，绝不比较 ISO 字符串）。

    因果与贡献者契约（违反即失败关闭，见模块 docstring）：

    - 先验只来自 ``settled_at_utc < 当前行 prediction_generated_at_utc`` 的
      **真实全场比分**（行自身 ``final_score``；不接受调用方注入的总进球）；
    - 贡献者满足完整时序链 ``prediction < kickoff < settled < 目标截点``
      （目标行与贡献者共用 ``validate_contributor_row`` 同一契约）；
    - 当前行自身的物理事件（含重复 Canonical 孪生）绝不进入自己的先验；
    - 去重/冲突**按目标截点可得证据评估**（结算池按时间增量推进）：同物理
      事件先到者贡献；总进球一致只计一次；不一致 → 从冲突被发现的时刻起该键
      全部排除——**绝不**因更晚才出现的冲突记录回溯压制更早的合法贡献；
    - 输入顺序无关（内部按 (UTC 预测时刻, match_id) 确定性排序）；
    - ``league_environment_prior`` 内部再次强制因果边界（防御纵深）。

    返回 ``(逐行走查结果, diagnostics)``；``diagnostics`` 含
    ``exclusion_reasons`` / ``excluded_rows`` / ``scorable_rows`` /
    ``prior_eligible_rows`` / ``contributor_keys_conflicted`` /
    ``contributor_rows_suppressed_by_conflict`` /
    ``duplicate_physical_contributions_suppressed`` / ``unique_canonical_rows`` /
    ``unique_physical_events``。
    """
    prepared, diagnostics = prepare_walk_forward_rows(eval_rows)
    ordered = sorted(prepared, key=lambda r: (r["prediction_generated_at_utc"], r["match_id"]))

    # 结算池：(settled_dt, match_id, entry)；按时间增量推进（截点可得性语义）。
    settled_pool: list[tuple[datetime, str, dict]] = []
    available: list[dict] = []
    pool_totals: dict[tuple, float] = {}
    conflicted_keys: set[tuple] = set()
    results: list[dict] = []
    duplicate_suppressed = 0
    conflicted_entries = 0

    for row in ordered:
        gen = row["prediction_generated_at_utc"]
        # 推进已结算池：settled_at < gen 严格（datetime 比较，UTC 归一）
        while settled_pool and settled_pool[0][0] < gen:
            _, _, entry = settled_pool.pop(0)
            key = entry["physical_event_key"]
            previous = pool_totals.get(key)
            if previous is None:
                pool_totals[key] = entry["total_goals"]
                available.append(entry)
            elif previous == entry["total_goals"]:
                duplicate_suppressed += 1
            else:
                # 冲突在目标截点**之后**才被发现：只影响此后目标的先验，
                # 不回溯压制更早目标已作出的合法贡献。
                conflicted_keys.add(key)
                removed = [h for h in available if h["physical_event_key"] == key]
                available = [h for h in available if h["physical_event_key"] != key]
                conflicted_entries += 1 + len(removed)
        # 目标自身物理事件（含其孪生）与已冲突键绝不进入自己的先验
        history_for_target = [
            h for h in available
            if h["physical_event_key"] != row["physical_event_key"]
            and h["physical_event_key"] not in conflicted_keys
        ]
        prior = league_environment_prior(history_for_target, row["league"], as_of=gen)
        v2 = predict_v2_probabilities(row["lambda_home"], row["lambda_away"],
                                      prior["smoothed_prior_total_goals"])
        results.append({
            "match_id": row["match_id"],
            "league": row["league"],
            "prediction_generated_at": row["prediction_generated_at"],
            "prior_observed_matches": prior["observed_matches"],
            "prior_contributor_ids": prior["contributor_ids"],
            "prior_total_goals": prior["smoothed_prior_total_goals"],
            "v1_probabilities": row["v1_probabilities"],
            "v2_probabilities": {"home_win": v2["home_win"], "draw": v2["draw"],
                                 "away_win": v2["away_win"]},
            "scale_factor": v2["scale_factor"],
            "ratio_preserved": v2["ratio_preserved"],
            "actual_outcome": row["actual_outcome"],
        })
        # 当前行结算后可入池（真实比分；缺有效比分 → 不入；去重/冲突在推进时评估）
        if not row["prior_eligible"]:
            continue
        entry = {
            "match_id": row["match_id"],
            "evaluation_id": row.get("evaluation_id") or "",
            "league": row["league"],
            "physical_event_key": row["physical_event_key"],
            "total_goals": row["total_goals"],
            "settled_at": row["settled_at"],
        }
        bisect.insort(settled_pool, (row["settled_at_utc"], row["match_id"], entry),
                      key=lambda item: (item[0], item[1]))

    unique_keys = {r["physical_event_key"] for r in prepared}
    diagnostics.update({
        "contributor_keys_conflicted": len(conflicted_keys),
        "contributor_rows_suppressed_by_conflict": conflicted_entries,
        "duplicate_physical_contributions_suppressed": duplicate_suppressed,
        "unique_canonical_rows": len({r["match_id"] for r in prepared}),
        "unique_physical_events": len(unique_keys),
        "boundary_rule": "settled_at_utc < prediction_generated_at_utc (strict, UTC-normalized datetimes)",
        "contributor_contract": "prediction < kickoff < settled < target cutoff (as-of evidence)",
    })
    return results, diagnostics
