"""时间点可用性契约（Point-in-Time Availability Contract）。

这是本包最重要的模块。它回答一个问题：

    在生成某场比赛的**赛前**特征时，另一场比赛的终场结果，
    凭什么可以被认为「当时已经可用」？

七个时间概念（严格区分，不得互相替代）
--------------------------------------
``scheduled_start_at``   计划开赛时间（提供方给出，带明确 UTC 偏移）
``actual_start_at``      实际开赛时间（当前数据源**不提供**，恒为缺失）
``actual_end_at``        实际结束时间（当前数据源**不提供**，恒为缺失）
``source_observed_at``   本应用实际观测到该记录的时间（页级接收时刻，真实证据）
``result_available_at``  在本契约下允许使用该结果的时间（由策略推导）
``feature_as_of``        目标比赛生成赛前特征的截止时间（= 其计划开赛时刻）
``research_generated_at`` 执行离线研究的挂钟时间（不进入确定性摘要）

两种模式
--------
``STRICT_OBSERVED_AS_OF``
    只承认真实观测证据：``result_available_at = max(source_observed_at, assumed_end)``。
    没有 ``source_observed_at`` 的记录直接不可用（不猜）。
    **注意**：本仓库的两个认证数据集都是「事后批量采集」，同一批页面的接收时刻
    远晚于其中所有比赛的开赛时刻。因此严格模式下这些历史结果对任何历史目标比赛
    都不可用——这是真实结论，不是实现缺陷。

``RETROSPECTIVE_CONSERVATIVE_REPLAY``
    用于历史结果回放：显式、可配置、可复现的保守假设。
    默认策略是**封闭比赛日**：结果在其假定结束时刻所在北京日的**次日 00:00**
    才可用。由此同一天的任何后续比赛都不可能用到当天早些时候的结果，
    与 ``utils.nba_model_evaluation.walk_forward_backtest`` 的日块口径一致。
    该模式产出的记录一律标记 ``retrospective_only = True``。

红线
----
- 不得把「开赛时间 + 固定两小时」当作真实终场时间对外声明；本契约把它明确标注为
  ``ASSUMED_DURATION_NO_ACTUAL_END``。
- 不得因为严格模式可用样本太少就静默切换到回溯模式；模式由调用方显式选择并写入产物。
- 时间边界一律**严格小于**：``result_available_at < feature_as_of`` 才可用。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from research import AVAILABILITY_POLICY_VERSION
from research.errors import ResearchError
from utils.nba_schedule import BEIJING_TZ
from utils.nba_team_strength import NBA_STRENGTH_PARAMS

MODE_STRICT = "STRICT_OBSERVED_AS_OF"
MODE_RETROSPECTIVE = "RETROSPECTIVE_CONSERVATIVE_REPLAY"
SUPPORTED_MODES = (MODE_STRICT, MODE_RETROSPECTIVE)

BASIS_SOURCE_OBSERVED = "SOURCE_OBSERVED_AT"
BASIS_CLOSED_DAY = "ASSUMED_END_PLUS_CLOSED_MATCH_DAY"
BASIS_SAFETY_DELAY = "ASSUMED_END_PLUS_SAFETY_DELAY"

QUALITY_REAL_OBSERVATION = "REAL_OBSERVATION_TIMESTAMP"
QUALITY_ASSUMED_DURATION = "ASSUMED_DURATION_NO_ACTUAL_END"
QUALITY_NONE = "NO_EVIDENCE"

# 记录级不可用原因（全部 fail closed，不做静默降级）
UNAVAILABLE_INVALID_KICKOFF = "INVALID_SCHEDULED_START"
UNAVAILABLE_NOT_FINAL = "GAME_NOT_CONFIRMED_FINAL"
UNAVAILABLE_POSTPONED = "GAME_POSTPONED_OR_CANCELED"
UNAVAILABLE_NO_OBSERVATION = "STRICT_MODE_REQUIRES_SOURCE_OBSERVED_AT"
UNAVAILABLE_INCONSISTENT_TIME = "INCONSISTENT_TIME_EVIDENCE"
UNAVAILABLE_NOT_REGULAR = "NOT_REGULAR_SEASON_ELIGIBLE"


def parse_aware(value: Any) -> datetime | None:
    """解析带时区的 ISO 时间；缺失、朴素时间、非法值一律返回 ``None``。"""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


@dataclass(frozen=True)
class AvailabilityPolicy:
    """显式、可序列化、可复现的可用性策略。

    ``closed_day_block`` 与 ``safety_delay_minutes`` 只在回溯模式生效。
    """

    mode: str = MODE_RETROSPECTIVE
    policy_version: str = AVAILABILITY_POLICY_VERSION
    closed_day_block: bool = True
    safety_delay_minutes: int = 0
    assumed_duration_minutes: int = int(NBA_STRENGTH_PARAMS["game_duration_minutes"])
    overtime_increment_minutes: int = int(NBA_STRENGTH_PARAMS["overtime_increment_minutes"])

    def __post_init__(self) -> None:
        if self.mode not in SUPPORTED_MODES:
            raise ResearchError("invalid_availability_mode", detail=str(self.mode))
        if self.safety_delay_minutes < 0:
            raise ResearchError("invalid_safety_delay", detail=str(self.safety_delay_minutes))
        if self.assumed_duration_minutes <= 0:
            raise ResearchError("invalid_assumed_duration", detail=str(self.assumed_duration_minutes))

    def describe(self) -> dict:
        return {
            "mode": self.mode,
            "policy_version": self.policy_version,
            "closed_day_block": self.closed_day_block,
            "safety_delay_minutes": self.safety_delay_minutes,
            "assumed_duration_minutes": self.assumed_duration_minutes,
            "overtime_increment_minutes": self.overtime_increment_minutes,
            "boundary_rule": "result_available_at < feature_as_of",
            "retrospective_only": self.mode == MODE_RETROSPECTIVE,
            "claims_real_historical_observability": False,
        }


@dataclass(frozen=True)
class AvailabilityRecord:
    """单场比赛的结果可用性判定。"""

    game_id: str
    available_at: datetime | None
    basis: str
    evidence_quality: str
    retrospective_only: bool
    assumed_end_at: datetime | None
    source_observed_at: datetime | None
    blocked_reason: str | None = None
    notes: tuple[str, ...] = field(default_factory=tuple)

    @property
    def usable(self) -> bool:
        return self.available_at is not None and self.blocked_reason is None

    def is_available_for(self, feature_as_of: datetime) -> bool:
        """严格小于语义：恰好等于 ``feature_as_of`` 时**不**可用。"""
        if not self.usable:
            return False
        return self.available_at < feature_as_of

    def as_dict(self) -> dict:
        return {
            "game_id": self.game_id,
            "result_available_at": self.available_at.isoformat() if self.available_at else None,
            "availability_basis": self.basis,
            "availability_policy_version": AVAILABILITY_POLICY_VERSION,
            "evidence_quality": self.evidence_quality,
            "retrospective_only": self.retrospective_only,
            "assumed_end_at": self.assumed_end_at.isoformat() if self.assumed_end_at else None,
            "actual_observed_at": self.source_observed_at.isoformat() if self.source_observed_at else None,
            "blocked_reason": self.blocked_reason,
            "notes": list(self.notes),
        }


def assumed_end_at(game: dict, policy: AvailabilityPolicy) -> datetime | None:
    """按 documented 时长推算假定结束时刻。

    这是**显式假设**，不是真实终场时间。数据源不提供 actual_end_at。
    """
    kickoff = parse_aware(game.get("scheduled_start_utc"))
    if kickoff is None:
        return None
    overtime = game.get("overtime_periods")
    overtime = overtime if type(overtime) is int and overtime >= 0 else 0
    minutes = policy.assumed_duration_minutes + overtime * policy.overtime_increment_minutes
    return kickoff + timedelta(minutes=minutes)


def _next_beijing_midnight(moment: datetime) -> datetime:
    """返回严格晚于 ``moment`` 的下一个北京日 00:00（UTC 表示）。"""
    local = moment.astimezone(BEIJING_TZ)
    boundary_local = local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    return boundary_local.astimezone(timezone.utc)


def resolve_availability(game: dict, policy: AvailabilityPolicy) -> AvailabilityRecord:
    """按策略判定一场比赛的结果可用时间。纯函数、确定性、无 I/O。"""
    game_id = str(game.get("provider_game_id") or "")
    kickoff = parse_aware(game.get("scheduled_start_utc"))
    observed = parse_aware(game.get("source_observed_at"))
    notes: list[str] = []

    if kickoff is None:
        return AvailabilityRecord(game_id, None, "NONE", QUALITY_NONE, False, None, observed,
                                  blocked_reason=UNAVAILABLE_INVALID_KICKOFF)

    status = str(game.get("status_state") or game.get("game_status") or "").strip().lower()
    if game.get("postponed") is True or status in ("postponed", "canceled", "cancelled"):
        return AvailabilityRecord(game_id, None, "NONE", QUALITY_NONE, False, None, observed,
                                  blocked_reason=UNAVAILABLE_POSTPONED)
    if status != "final":
        return AvailabilityRecord(game_id, None, "NONE", QUALITY_NONE, False, None, observed,
                                  blocked_reason=UNAVAILABLE_NOT_FINAL)
    if game.get("regular_season_eligible") is False:
        return AvailabilityRecord(game_id, None, "NONE", QUALITY_NONE, False, None, observed,
                                  blocked_reason=UNAVAILABLE_NOT_REGULAR)

    home_score = game.get("home_final_score")
    away_score = game.get("away_final_score")
    if type(home_score) is not int or type(away_score) is not int or home_score < 0 or away_score < 0:
        return AvailabilityRecord(game_id, None, "NONE", QUALITY_NONE, False, None, observed,
                                  blocked_reason=UNAVAILABLE_NOT_FINAL)

    end = assumed_end_at(game, policy)
    if end is not None and end <= kickoff:
        return AvailabilityRecord(game_id, None, "NONE", QUALITY_NONE, False, end, observed,
                                  blocked_reason=UNAVAILABLE_INCONSISTENT_TIME,
                                  notes=("assumed end not after kickoff",))

    if policy.mode == MODE_STRICT:
        if observed is None:
            return AvailabilityRecord(game_id, None, "NONE", QUALITY_NONE, False, end, None,
                                      blocked_reason=UNAVAILABLE_NO_OBSERVATION)
        available = observed if end is None else max(observed, end)
        if available > observed:
            notes.append("assumed_end_later_than_observation")
        return AvailabilityRecord(game_id, available, BASIS_SOURCE_OBSERVED, QUALITY_REAL_OBSERVATION,
                                  False, end, observed, notes=tuple(notes))

    # RETROSPECTIVE_CONSERVATIVE_REPLAY
    if end is None:
        return AvailabilityRecord(game_id, None, "NONE", QUALITY_NONE, True, None, observed,
                                  blocked_reason=UNAVAILABLE_INVALID_KICKOFF)
    if policy.closed_day_block:
        available = _next_beijing_midnight(end)
        basis = BASIS_CLOSED_DAY
        notes.append("result_blocked_until_next_beijing_day_boundary")
    else:
        available = end + timedelta(minutes=policy.safety_delay_minutes)
        basis = BASIS_SAFETY_DELAY
    if policy.safety_delay_minutes > 0:
        delayed = end + timedelta(minutes=policy.safety_delay_minutes)
        if delayed > available:
            available = delayed
            notes.append("safety_delay_dominates")
    return AvailabilityRecord(game_id, available, basis, QUALITY_ASSUMED_DURATION, True, end, observed,
                              notes=tuple(notes))


def feature_as_of(game: dict) -> datetime | None:
    """目标比赛的赛前特征截止时刻 = 其计划开赛时刻。"""
    return parse_aware(game.get("scheduled_start_utc"))


def resolve_all(games, policy: AvailabilityPolicy) -> dict[str, AvailabilityRecord]:
    """批量判定，键为 ``provider_game_id``；重复 ID 直接失败（不静默覆盖）。"""
    records: dict[str, AvailabilityRecord] = {}
    for game in games:
        record = resolve_availability(game, policy)
        if record.game_id in records:
            raise ResearchError("duplicate_game_id", detail=record.game_id)
        records[record.game_id] = record
    return records


def policy_summary(records: dict[str, AvailabilityRecord]) -> dict:
    """可用性证据的聚合统计（进研究报告，不参与特征计算）。"""
    total = len(records)
    usable = [r for r in records.values() if r.usable]
    basis_counts: dict[str, int] = {}
    quality_counts: dict[str, int] = {}
    blocked_counts: dict[str, int] = {}
    for record in records.values():
        basis_counts[record.basis] = basis_counts.get(record.basis, 0) + 1
        quality_counts[record.evidence_quality] = quality_counts.get(record.evidence_quality, 0) + 1
        if record.blocked_reason:
            blocked_counts[record.blocked_reason] = blocked_counts.get(record.blocked_reason, 0) + 1
    return {
        "record_count": total,
        "usable_count": len(usable),
        "blocked_count": total - len(usable),
        "availability_basis_counts": dict(sorted(basis_counts.items())),
        "evidence_quality_counts": dict(sorted(quality_counts.items())),
        "blocked_reason_counts": dict(sorted(blocked_counts.items())),
        "retrospective_only_count": sum(1 for r in records.values() if r.retrospective_only),
        "real_observation_count": sum(
            1 for r in records.values() if r.evidence_quality == QUALITY_REAL_OBSERVATION),
        "actual_end_time_available": False,
        "note": (
            "no record carries a real actual_end_at or actual_start_at: the provider payload has "
            "neither field, so every availability timestamp is either a page-level observation "
            "timestamp or an explicit documented assumption"
        ),
    }
