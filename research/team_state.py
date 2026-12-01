"""按事件时间推进的球队状态引擎（Chronological Team State Engine）。

为什么不是「再写一个 Elo」
--------------------------
Elo 的更新公式、主场加成、先验、赛季收缩系数全部**取自**
``utils.nba_team_strength``（``NBA_STRENGTH_PARAMS`` / ``expected_home_win``），
本模块不复制这些常数，也不另立一套公式。新增的只是既有
``compute_team_strength`` 不具备的一项能力：

    compute_team_strength(games, as_of=T)   -> 在 T 时刻**从头重算**一次状态（O(n) per call）
    ChronologicalTeamStateEngine.run(...)   -> 沿**结果可用时间**单趟推进，为每场比赛产出赛前快照

两者的一致性由测试固定：在同一 ``as_of`` 边界上，引擎的 Elo 必须等于
``compute_team_strength`` 的输出。

推进顺序（关键）
----------------
状态更新只由「结果可用时间」驱动，不由开赛时间驱动：

    for target in targets (按 feature_as_of 升序):
        while events[ptr].result_available_at < target.feature_as_of:
            apply(events[ptr]); ptr += 1
        snapshot(home), snapshot(away)

因此：
- 目标比赛自身的结果恒不可用（其可用时间必然晚于自身开赛时刻）；
- 较早开赛但较晚结束的比赛，其可用时间也晚，不会污染中间比赛；
- 同一时刻的事件按 ``(available_at, kickoff, game_id)`` 确定性排序，与输入顺序无关；
- 边界严格小于：``available_at == feature_as_of`` 时**不**可用。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Iterable

from research import STATE_POLICY_VERSION
from research.availability import AvailabilityRecord, parse_aware
from research.errors import ResearchError
from utils.nba_team_strength import (
    ALL_NBA_CODES,
    NBA_STRENGTH_PARAMS,
    expected_home_win,
)

SEASON_SHRINK_RESET_ROLLING = "SHRINK_ELO_RESET_ROLLING_WINDOWS"
SEASON_SHRINK_CARRY_ROLLING = "SHRINK_ELO_CARRY_ROLLING_WINDOWS"
SUPPORTED_SEASON_POLICIES = (SEASON_SHRINK_RESET_ROLLING, SEASON_SHRINK_CARRY_ROLLING)

COVERAGE_NO_GAMES = "NO_GAMES_BEFORE_CUTOFF"
COVERAGE_SMALL_SAMPLE = "SMALL_SAMPLE"
COVERAGE_SUPPORTED = "SUPPORTED"


@dataclass(frozen=True)
class StatePolicy:
    """显式、可序列化、可复现的状态推进策略。"""

    policy_version: str = STATE_POLICY_VERSION
    season_transition_policy: str = SEASON_SHRINK_RESET_ROLLING
    rolling_windows: tuple[int, ...] = (5, 10)
    density_window_days: int = 7
    min_games_stable: int = int(NBA_STRENGTH_PARAMS["min_games_stable"])
    prior_elo: float = float(NBA_STRENGTH_PARAMS["prior_elo"])
    k_factor: float = float(NBA_STRENGTH_PARAMS["k_factor"])
    home_advantage_elo: float = float(NBA_STRENGTH_PARAMS["home_advantage_elo"])
    elo_scale: float = float(NBA_STRENGTH_PARAMS["elo_scale"])
    season_shrinkage: float = float(NBA_STRENGTH_PARAMS["season_shrinkage"])

    def __post_init__(self) -> None:
        if self.season_transition_policy not in SUPPORTED_SEASON_POLICIES:
            raise ResearchError("invalid_season_transition_policy",
                                detail=self.season_transition_policy)
        if not self.rolling_windows or any(w <= 0 for w in self.rolling_windows):
            raise ResearchError("invalid_rolling_windows", detail=str(self.rolling_windows))

    def elo_params(self) -> dict:
        """喂给 ``expected_home_win`` 的参数视图（与生产同一口径）。"""
        return {
            "prior_elo": self.prior_elo,
            "k_factor": self.k_factor,
            "home_advantage_elo": self.home_advantage_elo,
            "elo_scale": self.elo_scale,
            "season_shrinkage": self.season_shrinkage,
        }

    def describe(self) -> dict:
        return {
            "policy_version": self.policy_version,
            "season_transition_policy": self.season_transition_policy,
            "rolling_windows": list(self.rolling_windows),
            "density_window_days": self.density_window_days,
            "min_games_stable": self.min_games_stable,
            "elo_parameters": self.elo_params(),
            "elo_parameter_source": "utils.nba_team_strength.NBA_STRENGTH_PARAMS (unchanged)",
            "elo_update_rule": "delta = k_factor * (actual - expected_home_win(home, away))",
        }


@dataclass
class TeamState:
    """单支球队的可重建状态（只由已可用结果驱动）。"""

    code: str
    elo: float
    games: int = 0
    wins: int = 0
    losses: int = 0
    home_games: int = 0
    home_wins: int = 0
    away_games: int = 0
    away_wins: int = 0
    points_for: int = 0
    points_against: int = 0
    season: int | None = None
    season_games: int = 0
    last_assumed_end: datetime | None = None
    last_kickoff: datetime | None = None
    first_season: int | None = None
    results: list[dict] = field(default_factory=list)

    def copy(self) -> "TeamState":
        return TeamState(
            code=self.code, elo=self.elo, games=self.games, wins=self.wins, losses=self.losses,
            home_games=self.home_games, home_wins=self.home_wins, away_games=self.away_games,
            away_wins=self.away_wins, points_for=self.points_for, points_against=self.points_against,
            season=self.season, season_games=self.season_games,
            last_assumed_end=self.last_assumed_end, last_kickoff=self.last_kickoff,
            first_season=self.first_season, results=list(self.results),
        )


def _ratio(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 6) if denominator else None


def _mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 6) if values else None


def _window(results: list[dict], size: int) -> list[dict]:
    """按 (开赛时刻, game_id) 取最近 ``size`` 场。

    ``results`` 已按可用时间推进顺序追加，但「最近 N 场」在语义上应按**开赛时刻**排序，
    因此这里显式重排，避免可用时间与开赛顺序不一致时产生歧义。
    """
    ordered = sorted(results, key=lambda r: (r["kickoff"], r["game_id"]))
    return ordered[-size:] if size < len(ordered) else ordered


def summarize_team(
    state: TeamState,
    *,
    as_of: datetime,
    policy: StatePolicy,
    target_season: int | None = None,
) -> dict:
    """把状态压成赛前特征视图（纯函数，不做任何结果更新）。

    ``target_season`` 是**目标比赛**的赛季。当策略为「赛季切换重置滚动窗口」且球队已应用
    的比赛仍属于上一赛季时，滚动窗口按空处理——否则开季前几场会拿上一个赛季（乃至上赛季
    季后赛）的「最近 10 场」当状态，这是跨越休赛期的伪状态。Elo 仍按 documented 收缩系数
    跨季继承，不做重置。
    """
    n = state.games
    if n == 0:
        coverage = COVERAGE_NO_GAMES
    elif n < policy.min_games_stable:
        coverage = COVERAGE_SMALL_SAMPLE
    else:
        coverage = COVERAGE_SUPPORTED

    reset_for_new_season = bool(
        policy.season_transition_policy == SEASON_SHRINK_RESET_ROLLING
        and target_season is not None
        and state.season is not None
        and state.season != target_season
    )

    windows: dict[str, dict] = {}
    for size in policy.rolling_windows:
        subset = [] if reset_for_new_season else _window(state.results, size)
        wins = sum(1 for r in subset if r["win"])
        windows[f"recent_{size}"] = {
            "games": len(subset),
            "wins": wins,
            "losses": len(subset) - wins,
            "win_pct": _ratio(wins, len(subset)),
            "points_for": _mean([r["points_for"] for r in subset]),
            "points_against": _mean([r["points_against"] for r in subset]),
            "margin": _mean([r["points_for"] - r["points_against"] for r in subset]),
        }

    recent_density = [
        r for r in ([] if reset_for_new_season else state.results)
        if r["kickoff"] > as_of - timedelta(days=policy.density_window_days)
    ]
    days_since_assumed_end = (
        round((as_of - state.last_assumed_end).total_seconds() / 86400.0, 4)
        if state.last_assumed_end is not None else None
    )
    hours_since_prev_start = (
        round((as_of - state.last_kickoff).total_seconds() / 3600.0, 4)
        if state.last_kickoff is not None else None
    )

    return {
        "team_code": state.code,
        "elo": round(state.elo, 6),
        "elo_is_prior_default": n == 0,
        "games_played": n,
        "wins": state.wins,
        "losses": state.losses,
        "win_pct": _ratio(state.wins, n),
        "home_games": state.home_games,
        "home_wins": state.home_wins,
        "home_win_pct": _ratio(state.home_wins, state.home_games),
        "away_games": state.away_games,
        "away_wins": state.away_wins,
        "away_win_pct": _ratio(state.away_wins, state.away_games),
        "avg_points_for": round(state.points_for / n, 6) if n else None,
        "avg_points_against": round(state.points_against / n, 6) if n else None,
        "avg_margin": round((state.points_for - state.points_against) / n, 6) if n else None,
        "season_games_played": 0 if reset_for_new_season else state.season_games,
        "rolling_reset_for_new_season": reset_for_new_season,
        "season_index": state.season,
        "first_season": state.first_season,
        "windows": windows,
        "days_since_last_assumed_end": days_since_assumed_end,
        "hours_since_previous_scheduled_start": hours_since_prev_start,
        "back_to_back": (days_since_assumed_end is not None and days_since_assumed_end <= 1.0),
        "games_in_density_window": len(recent_density),
        "density_window_days": policy.density_window_days,
        "history_sample_count": n,
        "data_coverage": coverage,
        "rest_basis": "ASSUMED_END_NOT_ACTUAL_END",
    }


class ChronologicalTeamStateEngine:
    """单趟事件推进器：按结果可用时间更新，按目标开赛时间取快照。"""

    def __init__(self, policy: StatePolicy | None = None) -> None:
        self.policy = policy or StatePolicy()
        self._teams: dict[str, TeamState] = {
            code: TeamState(code=code, elo=self.policy.prior_elo) for code in ALL_NBA_CODES
        }
        self._current_season: int | None = None
        self._applied: set[str] = set()
        self._season_transitions = 0

    # -- 状态推进 ---------------------------------------------------------
    def _apply_season_transition(self, season: int) -> None:
        if self._current_season is None:
            self._current_season = season
            return
        if season == self._current_season:
            return
        shrink = 1.0 - self.policy.season_shrinkage
        for state in self._teams.values():
            state.elo = self.policy.prior_elo + (state.elo - self.policy.prior_elo) * shrink
            state.season_games = 0
            if self.policy.season_transition_policy == SEASON_SHRINK_RESET_ROLLING:
                state.results = []
                state.last_assumed_end = None
                state.last_kickoff = None
        self._current_season = season
        self._season_transitions += 1

    def apply_result(self, game: dict, record: AvailabilityRecord) -> None:
        """把一场已可用比赛的结果并入状态。同一 ID 只应用一次。"""
        gid = str(game["provider_game_id"])
        if gid in self._applied:
            return
        season = game.get("season")
        if type(season) is int:
            self._apply_season_transition(season)

        home, away = game["home_team_code"], game["away_team_code"]
        hs, as_ = int(game["home_final_score"]), int(game["away_final_score"])
        kickoff = parse_aware(game["scheduled_start_utc"])
        if kickoff is None:
            raise ResearchError("applied_game_without_kickoff", detail=gid)

        home_state, away_state = self._teams[home], self._teams[away]
        expected_home = expected_home_win(home_state.elo, away_state.elo, self.policy.elo_params())
        actual_home = 1.0 if hs > as_ else 0.0
        delta = self.policy.k_factor * (actual_home - expected_home)
        home_state.elo += delta
        away_state.elo -= delta

        assumed_end = record.assumed_end_at
        for state, venue, opp, pf, pa in (
            (home_state, "home", away, hs, as_),
            (away_state, "away", home, as_, hs),
        ):
            state.games += 1
            state.season_games += 1
            state.points_for += pf
            state.points_against += pa
            if pf > pa:
                state.wins += 1
            else:
                state.losses += 1
            if venue == "home":
                state.home_games += 1
                state.home_wins += 1 if pf > pa else 0
            else:
                state.away_games += 1
                state.away_wins += 1 if pf > pa else 0
            if state.first_season is None and type(season) is int:
                state.first_season = season
            state.season = season if type(season) is int else state.season
            if assumed_end is not None and (state.last_assumed_end is None
                                            or assumed_end > state.last_assumed_end):
                state.last_assumed_end = assumed_end
            if state.last_kickoff is None or kickoff > state.last_kickoff:
                state.last_kickoff = kickoff
            state.results.append({
                "game_id": gid,
                "kickoff": kickoff,
                "venue": venue,
                "opponent": opp,
                "points_for": pf,
                "points_against": pa,
                "win": pf > pa,
                "season": season,
            })
        self._applied.add(gid)

    # -- 快照 -------------------------------------------------------------
    def snapshot(self, code: str, *, as_of: datetime, target_season: int | None = None) -> dict:
        state = self._teams.get(code)
        if state is None:
            raise ResearchError("unknown_team_code", detail=code)
        return summarize_team(state, as_of=as_of, policy=self.policy, target_season=target_season)

    def snapshot_all(self, *, as_of: datetime, target_season: int | None = None) -> dict[str, dict]:
        return {code: self.snapshot(code, as_of=as_of, target_season=target_season)
                for code in sorted(self._teams)}

    @property
    def season_transitions(self) -> int:
        return self._season_transitions

    @property
    def applied_count(self) -> int:
        return len(self._applied)


def build_event_stream(
    games: Iterable[dict],
    availability: dict[str, AvailabilityRecord],
) -> list[tuple[datetime, datetime, str, dict, AvailabilityRecord]]:
    """构造确定性事件流：只含可用记录，按 (可用时间, 开赛时刻, game_id) 排序。"""
    events = []
    for game in games:
        gid = str(game["provider_game_id"])
        record = availability.get(gid)
        if record is None or not record.usable:
            continue
        kickoff = parse_aware(game["scheduled_start_utc"])
        if kickoff is None:
            raise ResearchError("game_without_kickoff", detail=gid)
        events.append((record.available_at, kickoff, gid, game, record))
    events.sort(key=lambda item: (item[0], item[1], item[2]))
    return events


def build_target_stream(games: Iterable[dict]) -> list[tuple[datetime, str, dict]]:
    """构造目标流：按 (feature_as_of, game_id) 排序。"""
    targets = []
    for game in games:
        kickoff = parse_aware(game["scheduled_start_utc"])
        if kickoff is None:
            raise ResearchError("target_without_kickoff", detail=str(game.get("provider_game_id")))
        targets.append((kickoff, str(game["provider_game_id"]), game))
    targets.sort(key=lambda item: (item[0], item[1]))
    return targets


def run_state_replay(
    games: Iterable[dict],
    availability: dict[str, AvailabilityRecord],
    *,
    policy: StatePolicy | None = None,
) -> dict:
    """为每场目标比赛生成赛前球队状态。

    返回 ``{"snapshots": {game_id: {"home": ..., "away": ..., "feature_as_of": iso,
    "history_games_available": n}}, "engine": {...}}``。
    """
    policy = policy or StatePolicy()
    games = list(games)
    events = build_event_stream(games, availability)
    targets = build_target_stream(games)
    engine = ChronologicalTeamStateEngine(policy)

    snapshots: dict[str, dict] = {}
    pointer = 0
    for as_of, gid, game in targets:
        while pointer < len(events) and events[pointer][0] < as_of:
            _available_at, _kickoff, event_id, event_game, event_record = events[pointer]
            engine.apply_result(event_game, event_record)
            pointer += 1
        snapshots[gid] = {
            "feature_as_of": as_of.isoformat(),
            "global_applied_result_count": engine.applied_count,
            "home": engine.snapshot(game["home_team_code"], as_of=as_of,
                                    target_season=game["season"]),
            "away": engine.snapshot(game["away_team_code"], as_of=as_of,
                                    target_season=game["season"]),
        }
    return {
        "snapshots": snapshots,
        "engine": {
            "policy": policy.describe(),
            "event_count": len(events),
            "target_count": len(targets),
            "season_transitions": engine.season_transitions,
            "applied_result_count": engine.applied_count,
        },
    }
