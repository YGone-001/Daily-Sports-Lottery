"""时间点可用性契约测试（Workstream C / I2 的时间部分）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from research.availability import (
    BASIS_CLOSED_DAY,
    BASIS_SAFETY_DELAY,
    BASIS_SOURCE_OBSERVED,
    MODE_RETROSPECTIVE,
    MODE_STRICT,
    QUALITY_ASSUMED_DURATION,
    QUALITY_REAL_OBSERVATION,
    UNAVAILABLE_INVALID_KICKOFF,
    UNAVAILABLE_NO_OBSERVATION,
    UNAVAILABLE_NOT_FINAL,
    UNAVAILABLE_NOT_REGULAR,
    UNAVAILABLE_POSTPONED,
    AvailabilityPolicy,
    feature_as_of,
    policy_summary,
    resolve_all,
    resolve_availability,
)
from research.errors import ResearchError
from utils.nba_schedule import BEIJING_TZ

KICKOFF = "2026-11-02T00:00:00.000Z"          # 北京 2026-11-02 08:00
ASSUMED_END = datetime(2026, 11, 2, 2, 30, tzinfo=timezone.utc)
CLOSED_DAY = datetime(2026, 11, 2, 16, 0, tzinfo=timezone.utc)   # 北京 11-03 00:00


def _game(**overrides):
    game = {
        "provider_game_id": "9001",
        "scheduled_start_utc": KICKOFF,
        "status_state": "final",
        "home_final_score": 110,
        "away_final_score": 100,
        "overtime_periods": 0,
        "regular_season_eligible": True,
        "source_observed_at": "2026-12-01T00:00:00+08:00",
    }
    game.update(overrides)
    return game


# ---------------------------------------------------------------------------
# 策略校验
# ---------------------------------------------------------------------------

def test_unknown_mode_rejected():
    with pytest.raises(ResearchError) as exc:
        AvailabilityPolicy(mode="SOMETHING_ELSE")
    assert exc.value.reason == "invalid_availability_mode"


def test_negative_delay_rejected():
    with pytest.raises(ResearchError) as exc:
        AvailabilityPolicy(mode=MODE_RETROSPECTIVE, safety_delay_minutes=-1)
    assert exc.value.reason == "invalid_safety_delay"


def test_policy_description_never_claims_real_observability():
    described = AvailabilityPolicy(mode=MODE_RETROSPECTIVE).describe()
    assert described["retrospective_only"] is True
    assert described["claims_real_historical_observability"] is False
    assert described["boundary_rule"] == "result_available_at < feature_as_of"


# ---------------------------------------------------------------------------
# 回溯保守模式
# ---------------------------------------------------------------------------

def test_retrospective_closed_day_boundary():
    record = resolve_availability(_game(), AvailabilityPolicy(mode=MODE_RETROSPECTIVE))
    assert record.usable is True
    assert record.basis == BASIS_CLOSED_DAY
    assert record.evidence_quality == QUALITY_ASSUMED_DURATION
    assert record.retrospective_only is True
    assert record.assumed_end_at == ASSUMED_END
    assert record.available_at == CLOSED_DAY


def test_overtime_pushes_assumed_end_later():
    base = resolve_availability(_game(), AvailabilityPolicy(mode=MODE_RETROSPECTIVE))
    overtime = resolve_availability(_game(overtime_periods=1),
                                    AvailabilityPolicy(mode=MODE_RETROSPECTIVE))
    assert overtime.assumed_end_at == base.assumed_end_at + timedelta(minutes=15)


def test_safety_delay_policy_shifts_availability():
    policy = AvailabilityPolicy(mode=MODE_RETROSPECTIVE, closed_day_block=False,
                                safety_delay_minutes=120)
    record = resolve_availability(_game(), policy)
    assert record.basis == BASIS_SAFETY_DELAY
    assert record.available_at == ASSUMED_END + timedelta(minutes=120)


def test_safety_delay_can_dominate_closed_day():
    policy = AvailabilityPolicy(mode=MODE_RETROSPECTIVE, closed_day_block=True,
                                safety_delay_minutes=24 * 60)
    record = resolve_availability(_game(), policy)
    assert record.available_at == ASSUMED_END + timedelta(minutes=24 * 60)


def test_boundary_is_strictly_less_than():
    record = resolve_availability(_game(), AvailabilityPolicy(mode=MODE_RETROSPECTIVE))
    assert record.is_available_for(CLOSED_DAY) is False
    assert record.is_available_for(CLOSED_DAY + timedelta(seconds=1)) is True


def test_same_day_game_is_blocked_by_closed_day_policy():
    earlier = resolve_availability(_game(), AvailabilityPolicy(mode=MODE_RETROSPECTIVE))
    later_kickoff = datetime(2026, 11, 2, 3, 30, tzinfo=timezone.utc)   # 同日较晚开赛
    assert earlier.is_available_for(later_kickoff) is False


# ---------------------------------------------------------------------------
# 严格观测模式
# ---------------------------------------------------------------------------

def test_strict_mode_uses_observed_timestamp():
    observed = "2026-12-01T00:21:20+08:00"
    record = resolve_availability(_game(source_observed_at=observed),
                                  AvailabilityPolicy(mode=MODE_STRICT))
    assert record.usable is True
    assert record.basis == BASIS_SOURCE_OBSERVED
    assert record.evidence_quality == QUALITY_REAL_OBSERVATION
    assert record.retrospective_only is False
    assert record.available_at == datetime.fromisoformat(observed).astimezone(timezone.utc)


def test_strict_mode_requires_observation():
    record = resolve_availability(_game(source_observed_at=None),
                                  AvailabilityPolicy(mode=MODE_STRICT))
    assert record.usable is False
    assert record.blocked_reason == UNAVAILABLE_NO_OBSERVATION


def test_strict_mode_never_uses_kickoff_as_availability():
    record = resolve_availability(_game(), AvailabilityPolicy(mode=MODE_STRICT))
    assert record.available_at > datetime(2026, 11, 30, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# 不可用情形
# ---------------------------------------------------------------------------

def test_invalid_kickoff_blocked():
    record = resolve_availability(_game(scheduled_start_utc="garbage"),
                                  AvailabilityPolicy(mode=MODE_RETROSPECTIVE))
    assert record.blocked_reason == UNAVAILABLE_INVALID_KICKOFF


def test_not_final_blocked():
    record = resolve_availability(_game(status_state="scheduled"),
                                  AvailabilityPolicy(mode=MODE_RETROSPECTIVE))
    assert record.blocked_reason == UNAVAILABLE_NOT_FINAL


def test_postponed_blocked():
    record = resolve_availability(_game(postponed=True),
                                  AvailabilityPolicy(mode=MODE_RETROSPECTIVE))
    assert record.blocked_reason == UNAVAILABLE_POSTPONED


def test_non_regular_blocked():
    record = resolve_availability(_game(regular_season_eligible=False),
                                  AvailabilityPolicy(mode=MODE_RETROSPECTIVE))
    assert record.blocked_reason == UNAVAILABLE_NOT_REGULAR


def test_negative_score_blocked():
    record = resolve_availability(_game(home_final_score=-1),
                                  AvailabilityPolicy(mode=MODE_RETROSPECTIVE))
    assert record.blocked_reason == UNAVAILABLE_NOT_FINAL


# ---------------------------------------------------------------------------
# 批量与摘要
# ---------------------------------------------------------------------------

def test_duplicate_id_fails_closed():
    games = [_game(), _game()]
    with pytest.raises(ResearchError) as exc:
        resolve_all(games, AvailabilityPolicy(mode=MODE_RETROSPECTIVE))
    assert exc.value.reason == "duplicate_game_id"


def test_summary_reports_no_real_end_time():
    games = [_game(), _game(provider_game_id="9002")]
    summary = policy_summary(resolve_all(games, AvailabilityPolicy(mode=MODE_RETROSPECTIVE)))
    assert summary["record_count"] == 2
    assert summary["usable_count"] == 2
    assert summary["actual_end_time_available"] is False
    assert summary["real_observation_count"] == 0
    assert summary["retrospective_only_count"] == 2


def test_feature_as_of_is_scheduled_start():
    assert feature_as_of(_game()) == datetime(2026, 11, 2, tzinfo=timezone.utc)


def test_beijing_day_boundary_uses_beijing_timezone():
    # 北京 21:00 开赛，假定 23:30 结束 -> 可用时间落在次日北京 00:00
    game = _game(scheduled_start_utc="2026-11-02T13:00:00.000Z")
    record = resolve_availability(game, AvailabilityPolicy(mode=MODE_RETROSPECTIVE))
    local = record.available_at.astimezone(BEIJING_TZ)
    assert (local.hour, local.minute, local.second) == (0, 0, 0)
    assert local.date().isoformat() == "2026-11-03"


def test_cross_midnight_end_moves_to_the_following_day_boundary():
    # 北京 23:30 开赛，假定结束已跨到 11-03 02:00 -> 封闭日规则推到 11-04 00:00
    game = _game(scheduled_start_utc="2026-11-02T15:30:00.000Z")
    record = resolve_availability(game, AvailabilityPolicy(mode=MODE_RETROSPECTIVE))
    local = record.available_at.astimezone(BEIJING_TZ)
    assert (local.hour, local.minute) == (0, 0)
    assert local.date().isoformat() == "2026-11-04"
