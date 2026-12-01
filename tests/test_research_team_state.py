"""球队状态引擎测试（Workstream D / I3）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from research.availability import MODE_RETROSPECTIVE, AvailabilityPolicy, resolve_all
from research.team_state import (
    SEASON_SHRINK_CARRY_ROLLING,
    SEASON_SHRINK_RESET_ROLLING,
    ChronologicalTeamStateEngine,
    StatePolicy,
    build_event_stream,
    run_state_replay,
)
from utils.nba_team_strength import compute_team_strength

OPEN_DAY = AvailabilityPolicy(mode=MODE_RETROSPECTIVE, closed_day_block=False)
CLOSED_DAY = AvailabilityPolicy(mode=MODE_RETROSPECTIVE, closed_day_block=True)


def _game(gid, kickoff, home="BOS", away="NYK", hs=110, aws=100, season=2026):
    return {
        "provider_game_id": gid,
        "scheduled_start_utc": kickoff,
        "home_team_code": home,
        "away_team_code": away,
        # 兼容既有 compute_team_strength 的字段名，便于在同一份输入上做一致性对照
        "home_code": home,
        "away_code": away,
        "home_final_score": hs,
        "away_final_score": aws,
        "overtime_periods": 0,
        "season": season,
        "status_state": "final",
        "regular_season_eligible": True,
        "source_observed_at": "2026-12-01T00:00:00+08:00",
    }


def _drive(games, as_of, policy=OPEN_DAY, state_policy=None):
    availability = resolve_all(games, policy)
    engine = ChronologicalTeamStateEngine(state_policy)
    for event in build_event_stream(games, availability):
        if event[0] < as_of:
            engine.apply_result(event[3], event[4])
    return engine


# ---------------------------------------------------------------------------
# Elo 与既有实现一致
# ---------------------------------------------------------------------------

def test_elo_matches_existing_strength_engine():
    """引擎的 Elo 必须与 compute_team_strength 在同一 as_of 上完全一致。"""
    games = [
        _game("1", "2026-11-02T00:00:00Z", hs=110, aws=100),
        _game("2", "2026-11-04T00:00:00Z", home="LAL", away="BOS", hs=99, aws=105),
        _game("3", "2026-11-06T00:00:00Z", home="BOS", away="LAL", hs=120, aws=118),
        _game("4", "2026-11-08T00:00:00Z", home="NYK", away="GSW", hs=90, aws=101),
    ]
    for as_of in (datetime(2026, 11, 3, tzinfo=timezone.utc),
                  datetime(2026, 11, 7, tzinfo=timezone.utc),
                  datetime(2026, 11, 20, tzinfo=timezone.utc)):
        engine = _drive(games, as_of)
        reference = compute_team_strength(games, as_of=as_of)
        for code in ("BOS", "NYK", "LAL", "GSW"):
            assert engine.snapshot(code, as_of=as_of)["elo"] == pytest.approx(
                reference["teams"][code]["historical_elo"], abs=1e-3)


def test_elo_prior_when_no_history():
    games = [_game("1", "2026-11-02T00:00:00Z")]
    engine = _drive(games, datetime(2026, 11, 2, tzinfo=timezone.utc))
    snapshot = engine.snapshot("BOS", as_of=datetime(2026, 11, 2, tzinfo=timezone.utc))
    assert snapshot["elo"] == 1500.0
    assert snapshot["elo_is_prior_default"] is True
    assert snapshot["data_coverage"] == "NO_GAMES_BEFORE_CUTOFF"


# ---------------------------------------------------------------------------
# 滚动窗口与记录
# ---------------------------------------------------------------------------

def test_rolling_window_sizes_and_sample_counts():
    games = []
    for index in range(12):
        games.append(_game(f"w{index}", f"2026-11-{index + 2:02d}T00:00:00Z", hs=110, aws=100))
    as_of = datetime(2026, 11, 20, tzinfo=timezone.utc)
    engine = _drive(games, as_of)
    snapshot = engine.snapshot("BOS", as_of=as_of)
    assert snapshot["windows"]["recent_5"]["games"] == 5
    assert snapshot["windows"]["recent_10"]["games"] == 10
    assert snapshot["windows"]["recent_10"]["win_pct"] == 1.0
    assert snapshot["games_played"] == 12


def test_rolling_window_empty_when_cold_start():
    games = [_game("1", "2026-11-02T00:00:00Z")]
    as_of = datetime(2026, 11, 2, tzinfo=timezone.utc)
    snapshot = _drive(games, as_of).snapshot("BOS", as_of=as_of)
    assert snapshot["windows"]["recent_10"]["games"] == 0
    assert snapshot["windows"]["recent_10"]["win_pct"] is None
    assert snapshot["win_pct"] is None


def test_home_and_away_records_tracked_separately():
    games = [
        _game("1", "2026-11-02T00:00:00Z", home="BOS", away="NYK", hs=110, aws=100),
        _game("2", "2026-11-04T00:00:00Z", home="LAL", away="BOS", hs=99, aws=105),
        _game("3", "2026-11-06T00:00:00Z", home="BOS", away="GSW", hs=95, aws=101),
    ]
    as_of = datetime(2026, 11, 10, tzinfo=timezone.utc)
    snapshot = _drive(games, as_of).snapshot("BOS", as_of=as_of)
    assert snapshot["home_games"] == 2 and snapshot["home_wins"] == 1
    assert snapshot["away_games"] == 1 and snapshot["away_wins"] == 1
    assert snapshot["games_played"] == 3


def test_points_totals_and_margin():
    games = [
        _game("1", "2026-11-02T00:00:00Z", hs=110, aws=100),
        _game("2", "2026-11-04T00:00:00Z", hs=100, aws=90),
    ]
    as_of = datetime(2026, 11, 10, tzinfo=timezone.utc)
    snapshot = _drive(games, as_of).snapshot("BOS", as_of=as_of)
    assert snapshot["avg_points_for"] == pytest.approx(105.0)
    assert snapshot["avg_points_against"] == pytest.approx(95.0)
    assert snapshot["avg_margin"] == pytest.approx(10.0)


# ---------------------------------------------------------------------------
# 休息与赛程语义
# ---------------------------------------------------------------------------

def test_rest_semantics_are_named_as_assumed_end():
    games = [_game("1", "2026-11-02T00:00:00Z")]
    as_of = datetime(2026, 11, 4, 0, 0, tzinfo=timezone.utc)
    snapshot = _drive(games, as_of).snapshot("BOS", as_of=as_of)
    assert snapshot["rest_basis"] == "ASSUMED_END_NOT_ACTUAL_END"
    assert snapshot["hours_since_previous_scheduled_start"] == pytest.approx(48.0)
    assert snapshot["days_since_last_assumed_end"] is not None


def test_back_to_back_detection():
    games = [
        _game("1", "2026-11-02T00:00:00Z"),
        _game("2", "2026-11-03T00:00:00Z", home="BOS", away="LAL"),
    ]
    as_of = datetime(2026, 11, 3, tzinfo=timezone.utc)
    snapshot = _drive(games, as_of).snapshot("BOS", as_of=as_of)
    assert snapshot["back_to_back"] is True


def test_density_window_counts_recent_games_only():
    games = [
        _game("1", "2026-10-01T00:00:00Z"),
        _game("2", "2026-11-02T00:00:00Z"),
        _game("3", "2026-11-04T00:00:00Z"),
    ]
    as_of = datetime(2026, 11, 6, tzinfo=timezone.utc)
    snapshot = _drive(games, as_of).snapshot("BOS", as_of=as_of)
    assert snapshot["games_in_density_window"] == 2


# ---------------------------------------------------------------------------
# 赛季过渡
# ---------------------------------------------------------------------------

def _two_season_games():
    first = [_game(f"a{i}", f"2025-11-{i + 2:02d}T00:00:00Z", hs=115, aws=100, season=2025)
             for i in range(10)]
    second = [_game(f"b{i}", f"2026-11-{i + 2:02d}T00:00:00Z", hs=100, aws=110, season=2026)
              for i in range(3)]
    return first + second


def test_season_transition_resets_rolling_windows():
    games = _two_season_games()
    # 取新赛季第一场开赛之前：此时状态仍属上一赛季
    as_of = datetime(2026, 11, 1, tzinfo=timezone.utc)
    snapshot = _drive(games, as_of, state_policy=StatePolicy(
        season_transition_policy=SEASON_SHRINK_RESET_ROLLING)).snapshot(
        "BOS", as_of=as_of, target_season=2026)
    assert snapshot["rolling_reset_for_new_season"] is True
    assert snapshot["windows"]["recent_10"]["games"] == 0
    assert snapshot["season_games_played"] == 0
    assert snapshot["games_played"] == 10           # 生涯场次保留
    assert snapshot["first_season"] == 2025


def test_season_transition_carry_keeps_rolling_windows():
    games = _two_season_games()
    as_of = datetime(2026, 11, 1, tzinfo=timezone.utc)
    snapshot = _drive(games, as_of, state_policy=StatePolicy(
        season_transition_policy=SEASON_SHRINK_CARRY_ROLLING)).snapshot(
        "BOS", as_of=as_of, target_season=2026)
    assert snapshot["rolling_reset_for_new_season"] is False
    assert snapshot["windows"]["recent_10"]["games"] == 10


def test_season_transition_shrinks_elo_toward_prior():
    games = _two_season_games()
    before = _drive(games, datetime(2026, 10, 1, tzinfo=timezone.utc)).snapshot(
        "BOS", as_of=datetime(2026, 10, 1, tzinfo=timezone.utc))["elo"]
    after = _drive(games, datetime(2026, 11, 3, tzinfo=timezone.utc)).snapshot(
        "BOS", as_of=datetime(2026, 11, 3, tzinfo=timezone.utc))["elo"]
    assert before > 1500.0
    assert 1500.0 < after < before


# ---------------------------------------------------------------------------
# 时间与顺序语义
# ---------------------------------------------------------------------------

def test_availability_delay_changes_state_update():
    games = [
        _game("1", "2026-11-02T00:00:00Z", hs=130, aws=100),
        _game("2", "2026-11-02T20:00:00Z", home="BOS", away="LAL"),
    ]
    # 北京 11-02 20:00：第一场（北京 08:00 开赛、10:30 结束）的封闭日边界是北京 11-03 00:00
    as_of = datetime(2026, 11, 2, 12, tzinfo=timezone.utc)
    closed = _drive(games, as_of, policy=CLOSED_DAY).snapshot("BOS", as_of=as_of)
    opened = _drive(games, as_of, policy=OPEN_DAY).snapshot("BOS", as_of=as_of)
    assert closed["games_played"] == 0      # 同一比赛日的结果被封闭日规则挡住
    assert opened["games_played"] == 1


def test_target_never_uses_its_own_result():
    games = [_game("1", "2026-11-02T00:00:00Z", hs=150, aws=80)]
    replay = run_state_replay(games, resolve_all(games, CLOSED_DAY))
    snapshot = replay["snapshots"]["1"]
    assert snapshot["home"]["games_played"] == 0
    assert snapshot["away"]["games_played"] == 0


def test_same_kickoff_events_are_deterministic():
    games = [
        _game("b", "2026-11-02T00:00:00Z", home="BOS", away="NYK", hs=100, aws=101),
        _game("a", "2026-11-02T00:00:00Z", home="LAL", away="GSW", hs=120, aws=99),
    ]
    as_of = datetime(2026, 11, 5, tzinfo=timezone.utc)
    first = _drive(games, as_of).snapshot_all(as_of=as_of)
    second = _drive(list(reversed(games)), as_of=as_of).snapshot_all(as_of=as_of)
    assert first == second


def test_input_order_does_not_change_state():
    games = [_game(f"g{i}", f"2026-11-{i + 2:02d}T00:00:00Z",
                   home="BOS" if i % 2 == 0 else "NYK",
                   away="NYK" if i % 2 == 0 else "BOS",
                   hs=100 + i, aws=95 + i) for i in range(8)]
    as_of = datetime(2026, 11, 20, tzinfo=timezone.utc)
    forward = _drive(games, as_of).snapshot_all(as_of=as_of)
    backward = _drive(list(reversed(games)), as_of=as_of).snapshot_all(as_of=as_of)
    assert forward == backward


def test_duplicate_application_is_idempotent():
    games = [_game("1", "2026-11-02T00:00:00Z")]
    availability = resolve_all(games, OPEN_DAY)
    engine = ChronologicalTeamStateEngine()
    engine.apply_result(games[0], availability["1"])
    before = engine.snapshot("BOS", as_of=datetime(2026, 11, 5, tzinfo=timezone.utc))
    engine.apply_result(games[0], availability["1"])
    after = engine.snapshot("BOS", as_of=datetime(2026, 11, 5, tzinfo=timezone.utc))
    assert before == after


def test_utc_and_local_timezones_are_equivalent():
    utc_game = [_game("1", "2026-11-02T00:00:00Z")]
    local_game = [_game("1", "2026-11-02T08:00:00+08:00")]
    as_of = datetime(2026, 11, 6, tzinfo=timezone.utc)
    assert (_drive(utc_game, as_of).snapshot_all(as_of=as_of)
            == _drive(local_game, as_of).snapshot_all(as_of=as_of))
