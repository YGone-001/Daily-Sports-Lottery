"""赛前研究特征数据集（Pregame Research Feature Dataset）。

输出结构（四段严格分离）
------------------------
``game``        身份：谁打谁、哪个赛季、哪类赛事
``temporal``    时间：计划开赛、特征截止、结果可用时间、观测时间、证据质量
``features``    赛前特征：只允许包含在 ``feature_as_of`` 之前可用的信息
``labels``      结果标签：``home_win`` / 比分 / 分差 / 总分

标签**不进入**特征计算输入。特征生成只读取
``research.team_state`` 的状态快照，快照本身由可用时间契约驱动。

每个特征都带显式规格（见 ``FEATURE_SPECS``）：语义、来源、可用性规则、
缺失处理、取值范围、最小样本要求、是否仅回溯可得。规格进产物，供人工审阅。

冷启动
------
球队无历史样本时，Elo 取 documented 先验，并显式标记 ``*_elo_is_prior_default``；
滚动窗口无样本时输出 ``None`` 而不是 ``0.0``。绝不把默认值伪装成观测统计。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Iterable

from research import FEATURE_POLICY_VERSION, RESEARCH_SCHEMA_VERSION, canonical_digest
from research.availability import AvailabilityPolicy, AvailabilityRecord, policy_summary, resolve_all
from research.errors import ResearchError
from research.team_state import (
    COVERAGE_NO_GAMES,
    StatePolicy,
    build_event_stream,
    build_target_stream,
    run_state_replay,
)

DISPOSITION_INCLUDED = "INCLUDED"
DISPOSITION_COLD_START = "COLD_START_INCLUDED"
DISPOSITION_EXCLUDED = "EXCLUDED_WITH_REASON"
DISPOSITION_BLOCKED = "BLOCKED_BY_AVAILABILITY"
DISPOSITION_INVALID = "INVALID_INPUT"

LABEL_FIELDS = ("home_win", "home_score", "away_score", "home_margin", "total_score")


@dataclass(frozen=True)
class FeatureSpec:
    name: str
    definition: str
    source: str
    availability_rule: str
    null_handling: str
    valid_range: str
    min_sample: int
    retrospective_only: bool = False

    def as_dict(self) -> dict:
        return {
            "feature_name": self.name,
            "semantic_definition": self.definition,
            "data_source": self.source,
            "availability_rule": self.availability_rule,
            "null_handling": self.null_handling,
            "valid_range": self.valid_range,
            "minimum_sample_requirement": self.min_sample,
            "retrospective_only": self.retrospective_only,
        }


_AVAIL = "only results whose result_available_at < feature_as_of"
_PREGAME = "target game's own kickoff (feature_as_of); own result never enters"

FEATURE_SPECS: tuple[FeatureSpec, ...] = (
    # 1. 球队实力
    FeatureSpec("home_elo", "home team Elo before kickoff", "team_state.elo", _AVAIL,
                "prior Elo when no history, flagged elo_is_prior_default", "unbounded", 0),
    FeatureSpec("away_elo", "away team Elo before kickoff", "team_state.elo", _AVAIL,
                "prior Elo when no history, flagged elo_is_prior_default", "unbounded", 0),
    FeatureSpec("elo_diff", "home_elo - away_elo", "derived", _AVAIL, "never null (both sides defaulted)",
                "unbounded", 0),
    FeatureSpec("elo_home_win_probability", "documented Elo home-win expectation incl. home advantage",
                "utils.nba_team_strength.expected_home_win", _AVAIL, "never null", "[0, 1]", 0),
    FeatureSpec("home_games_played", "home team completed games applied so far", "team_state.games",
                _AVAIL, "0 when cold start", ">= 0", 0),
    FeatureSpec("away_games_played", "away team completed games applied so far", "team_state.games",
                _AVAIL, "0 when cold start", ">= 0", 0),
    FeatureSpec("home_win_pct", "home team win rate over applied history", "team_state",
                _AVAIL, "null when games_played == 0", "[0, 1]", 1),
    FeatureSpec("away_win_pct", "away team win rate over applied history", "team_state",
                _AVAIL, "null when games_played == 0", "[0, 1]", 1),
    # 2. 主客场
    FeatureSpec("home_home_win_pct", "home team win rate in its own home games", "team_state",
                _AVAIL, "null when home_games == 0", "[0, 1]", 1),
    FeatureSpec("away_away_win_pct", "away team win rate in its own away games", "team_state",
                _AVAIL, "null when away_games == 0", "[0, 1]", 1),
    FeatureSpec("home_home_games", "home team home games applied", "team_state", _AVAIL, "0 when cold start",
                ">= 0", 0),
    FeatureSpec("away_away_games", "away team away games applied", "team_state", _AVAIL, "0 when cold start",
                ">= 0", 0),
    # 3. 滚动状态
    FeatureSpec("home_recent5_win_pct", "win rate over last 5 applied results by kickoff", "team_state.windows",
                _AVAIL, "null when window has no games", "[0, 1]", 1),
    FeatureSpec("away_recent5_win_pct", "win rate over last 5 applied results by kickoff", "team_state.windows",
                _AVAIL, "null when window has no games", "[0, 1]", 1),
    FeatureSpec("home_recent10_win_pct", "win rate over last 10 applied results", "team_state.windows",
                _AVAIL, "null when window has no games", "[0, 1]", 1),
    FeatureSpec("away_recent10_win_pct", "win rate over last 10 applied results", "team_state.windows",
                _AVAIL, "null when window has no games", "[0, 1]", 1),
    FeatureSpec("home_recent10_margin", "mean scoring margin over last 10 applied results",
                "team_state.windows", _AVAIL, "null when window has no games", "unbounded", 1),
    FeatureSpec("away_recent10_margin", "mean scoring margin over last 10 applied results",
                "team_state.windows", _AVAIL, "null when window has no games", "unbounded", 1),
    FeatureSpec("home_recent10_points_for", "mean points scored over last 10 applied results",
                "team_state.windows", _AVAIL, "null when window has no games", ">= 0", 1),
    FeatureSpec("away_recent10_points_for", "mean points scored over last 10 applied results",
                "team_state.windows", _AVAIL, "null when window has no games", ">= 0", 1),
    FeatureSpec("home_recent10_points_against", "mean points allowed over last 10 applied results",
                "team_state.windows", _AVAIL, "null when window has no games", ">= 0", 1),
    FeatureSpec("away_recent10_points_against", "mean points allowed over last 10 applied results",
                "team_state.windows", _AVAIL, "null when window has no games", ">= 0", 1),
    FeatureSpec("home_recent10_games", "actual sample size of the home recent-10 window", "team_state.windows",
                _AVAIL, "0 when cold start", "0..10", 0),
    FeatureSpec("away_recent10_games", "actual sample size of the away recent-10 window", "team_state.windows",
                _AVAIL, "0 when cold start", "0..10", 0),
    # 4. 比分与分差统计
    FeatureSpec("home_avg_points_for", "career mean points scored over applied history", "team_state",
                _AVAIL, "null when games_played == 0", ">= 0", 1),
    FeatureSpec("away_avg_points_for", "career mean points scored over applied history", "team_state",
                _AVAIL, "null when games_played == 0", ">= 0", 1),
    FeatureSpec("home_avg_points_against", "career mean points allowed over applied history", "team_state",
                _AVAIL, "null when games_played == 0", ">= 0", 1),
    FeatureSpec("away_avg_points_against", "career mean points allowed over applied history", "team_state",
                _AVAIL, "null when games_played == 0", ">= 0", 1),
    FeatureSpec("home_avg_margin", "career mean scoring margin", "team_state", _AVAIL,
                "null when games_played == 0", "unbounded", 1),
    FeatureSpec("away_avg_margin", "career mean scoring margin", "team_state", _AVAIL,
                "null when games_played == 0", "unbounded", 1),
    # 5. 赛程与休息
    FeatureSpec("home_days_since_last_assumed_end",
                "days between feature_as_of and last ASSUMED end (never an actual end)",
                "team_state", _AVAIL + " ; basis is an assumed end, not a real whistle",
                "null when no prior game", ">= 0", 1, retrospective_only=True),
    FeatureSpec("away_days_since_last_assumed_end",
                "days between feature_as_of and last ASSUMED end", "team_state",
                _AVAIL, "null when no prior game", ">= 0", 1, retrospective_only=True),
    FeatureSpec("home_hours_since_previous_scheduled_start",
                "hours between feature_as_of and previous SCHEDULED start", "team_state",
                _AVAIL, "null when no prior game", ">= 0", 1),
    FeatureSpec("away_hours_since_previous_scheduled_start",
                "hours between feature_as_of and previous SCHEDULED start", "team_state",
                _AVAIL, "null when no prior game", ">= 0", 1),
    FeatureSpec("home_back_to_back", "1 when days_since_last_assumed_end <= 1", "derived",
                _AVAIL, "false when no prior game", "{0,1}", 1, retrospective_only=True),
    FeatureSpec("away_back_to_back", "1 when days_since_last_assumed_end <= 1", "derived",
                _AVAIL, "false when no prior game", "{0,1}", 1, retrospective_only=True),
    FeatureSpec("home_games_in_density_window", "applied games in the trailing 7 days", "team_state",
                _AVAIL, "0 when cold start", ">= 0", 0),
    FeatureSpec("away_games_in_density_window", "applied games in the trailing 7 days", "team_state",
                _AVAIL, "0 when cold start", ">= 0", 0),
    # 6. 样本充足性
    FeatureSpec("home_history_sample_count", "applied games available for the home team", "team_state",
                _AVAIL, "0 when cold start", ">= 0", 0),
    FeatureSpec("away_history_sample_count", "applied games available for the away team", "team_state",
                _AVAIL, "0 when cold start", ">= 0", 0),
    FeatureSpec("min_history_sample_count", "min(home, away) sample count", "derived", _AVAIL,
                "never null", ">= 0", 0),
    FeatureSpec("home_data_coverage", "coverage bucket for home team", "team_state", _AVAIL,
                "NO_GAMES_BEFORE_CUTOFF when cold start", "enum", 0),
    FeatureSpec("away_data_coverage", "coverage bucket for away team", "team_state", _AVAIL,
                "NO_GAMES_BEFORE_CUTOFF when cold start", "enum", 0),
    FeatureSpec("home_elo_is_prior_default", "1 when home Elo is still the documented prior", "derived",
                _AVAIL, "never null", "{0,1}", 0),
    FeatureSpec("away_elo_is_prior_default", "1 when away Elo is still the documented prior", "derived",
                _AVAIL, "never null", "{0,1}", 0),
    # 7. 跨赛季状态
    FeatureSpec("home_season_games_played", "home games applied in the current season only", "team_state",
                _AVAIL, "0 when no game this season", ">= 0", 0),
    FeatureSpec("away_season_games_played", "away games applied in the current season only", "team_state",
                _AVAIL, "0 when no game this season", ">= 0", 0),
    FeatureSpec("home_has_prior_season_history", "1 when home team has applied games from an earlier season",
                "derived", _AVAIL, "0 when first season", "{0,1}", 0),
    FeatureSpec("away_has_prior_season_history", "1 when away team has applied games from an earlier season",
                "derived", _AVAIL, "0 when first season", "{0,1}", 0),
    FeatureSpec("season_is_second_or_later", "1 when the target season is not the first season in the dataset",
                "derived", _PREGAME, "never null", "{0,1}", 0),
    FeatureSpec("home_rolling_reset_for_new_season",
                "1 when the home team's rolling windows are reset because its applied history is still "
                "from the previous season", "derived", _AVAIL, "never null", "{0,1}", 0),
    FeatureSpec("away_rolling_reset_for_new_season",
                "1 when the away team's rolling windows are reset because its applied history is still "
                "from the previous season", "derived", _AVAIL, "never null", "{0,1}", 0),
    # 8. 缺失与质量
    FeatureSpec("feature_missing_count", "number of null feature values in this row", "derived", _PREGAME,
                "never null", ">= 0", 0),
    FeatureSpec("feature_missing_ratio", "feature_missing_count / feature_count", "derived", _PREGAME,
                "never null", "[0, 1]", 0),
)

FEATURE_NAMES: tuple[str, ...] = tuple(spec.name for spec in FEATURE_SPECS)
NON_NULL_FEATURES = frozenset({"home_elo", "away_elo", "elo_diff", "elo_home_win_probability",
                               "home_games_played", "away_games_played",
                               "home_home_games", "away_away_games",
                               "home_recent10_games", "away_recent10_games",
                               "home_games_in_density_window", "away_games_in_density_window",
                               "home_history_sample_count", "away_history_sample_count",
                               "min_history_sample_count", "home_data_coverage", "away_data_coverage",
                               "home_elo_is_prior_default", "away_elo_is_prior_default",
                               "home_season_games_played", "away_season_games_played",
                               "home_has_prior_season_history", "away_has_prior_season_history",
                               "season_is_second_or_later",
                               "home_rolling_reset_for_new_season", "away_rolling_reset_for_new_season",
                               "feature_missing_count", "feature_missing_ratio"})


def _elo_home_probability(home_elo: float, away_elo: float, state_policy: StatePolicy) -> float:
    from utils.nba_team_strength import expected_home_win

    return round(expected_home_win(home_elo, away_elo, state_policy.elo_params()), 6)


def _build_feature_row(
    game: dict,
    snapshot: dict,
    record: AvailabilityRecord,
    *,
    state_policy: StatePolicy,
    first_season: int,
) -> dict:
    home, away = snapshot["home"], snapshot["away"]
    home_window = home["windows"]["recent_10"]
    away_window = away["windows"]["recent_10"]
    home5 = home["windows"]["recent_5"]
    away5 = away["windows"]["recent_5"]

    features = {
        "home_elo": home["elo"],
        "away_elo": away["elo"],
        "elo_diff": round(home["elo"] - away["elo"], 6),
        "elo_home_win_probability": _elo_home_probability(home["elo"], away["elo"], state_policy),
        "home_games_played": home["games_played"],
        "away_games_played": away["games_played"],
        "home_win_pct": home["win_pct"],
        "away_win_pct": away["win_pct"],
        "home_home_win_pct": home["home_win_pct"],
        "away_away_win_pct": away["away_win_pct"],
        "home_home_games": home["home_games"],
        "away_away_games": away["away_games"],
        "home_recent5_win_pct": home5["win_pct"],
        "away_recent5_win_pct": away5["win_pct"],
        "home_recent10_win_pct": home_window["win_pct"],
        "away_recent10_win_pct": away_window["win_pct"],
        "home_recent10_margin": home_window["margin"],
        "away_recent10_margin": away_window["margin"],
        "home_recent10_points_for": home_window["points_for"],
        "away_recent10_points_for": away_window["points_for"],
        "home_recent10_points_against": home_window["points_against"],
        "away_recent10_points_against": away_window["points_against"],
        "home_recent10_games": home_window["games"],
        "away_recent10_games": away_window["games"],
        "home_avg_points_for": home["avg_points_for"],
        "away_avg_points_for": away["avg_points_for"],
        "home_avg_points_against": home["avg_points_against"],
        "away_avg_points_against": away["avg_points_against"],
        "home_avg_margin": home["avg_margin"],
        "away_avg_margin": away["avg_margin"],
        "home_days_since_last_assumed_end": home["days_since_last_assumed_end"],
        "away_days_since_last_assumed_end": away["days_since_last_assumed_end"],
        "home_hours_since_previous_scheduled_start": home["hours_since_previous_scheduled_start"],
        "away_hours_since_previous_scheduled_start": away["hours_since_previous_scheduled_start"],
        "home_back_to_back": int(bool(home["back_to_back"])),
        "away_back_to_back": int(bool(away["back_to_back"])),
        "home_games_in_density_window": home["games_in_density_window"],
        "away_games_in_density_window": away["games_in_density_window"],
        "home_history_sample_count": home["history_sample_count"],
        "away_history_sample_count": away["history_sample_count"],
        "min_history_sample_count": min(home["history_sample_count"], away["history_sample_count"]),
        "home_data_coverage": home["data_coverage"],
        "away_data_coverage": away["data_coverage"],
        "home_elo_is_prior_default": int(bool(home["elo_is_prior_default"])),
        "away_elo_is_prior_default": int(bool(away["elo_is_prior_default"])),
        "home_season_games_played": home["season_games_played"],
        "away_season_games_played": away["season_games_played"],
        "home_has_prior_season_history": int(bool(home["first_season"] is not None
                                                 and home["first_season"] < game["season"])),
        "away_has_prior_season_history": int(bool(away["first_season"] is not None
                                                 and away["first_season"] < game["season"])),
        "season_is_second_or_later": int(game["season"] != first_season),
        "home_rolling_reset_for_new_season": int(bool(home["rolling_reset_for_new_season"])),
        "away_rolling_reset_for_new_season": int(bool(away["rolling_reset_for_new_season"])),
    }
    missing = [name for name in FEATURE_NAMES if name in features and features[name] is None]
    features["feature_missing_count"] = len(missing)
    features["feature_missing_ratio"] = round(len(missing) / len(FEATURE_NAMES), 6)

    home_score, away_score = int(game["home_final_score"]), int(game["away_final_score"])
    labels = {
        "home_win": 1 if home_score > away_score else 0,
        "home_score": home_score,
        "away_score": away_score,
        "home_margin": home_score - away_score,
        "total_score": home_score + away_score,
    }

    cold_start = home["history_sample_count"] == 0 or away["history_sample_count"] == 0
    flags = []
    if cold_start:
        flags.append("COLD_START")
    if home["data_coverage"] == COVERAGE_NO_GAMES or away["data_coverage"] == COVERAGE_NO_GAMES:
        flags.append("NO_HISTORY_FOR_TEAM")
    if home["rolling_reset_for_new_season"] or away["rolling_reset_for_new_season"]:
        flags.append("ROLLING_WINDOW_RESET_FOR_NEW_SEASON")
    if missing:
        flags.append("MISSING_FEATURES")
    if record.retrospective_only:
        flags.append("RETROSPECTIVE_AVAILABILITY_ASSUMPTION")

    return {
        "game": {
            "provider_game_id": game["provider_game_id"],
            "season": game["season"],
            "season_label": game["season_label"],
            "competition_type": game["competition_type"],
            "regular_season_eligible": game["regular_season_eligible"],
            "home_team_id": game["home_team_id"],
            "away_team_id": game["away_team_id"],
            "home_team_code": game["home_team_code"],
            "away_team_code": game["away_team_code"],
            "game_date": game["game_date"],
            "beijing_date": game["beijing_date"],
            "ist_stage": game.get("ist_stage"),
        },
        "temporal": {
            "scheduled_start_utc": game["scheduled_start_utc"],
            "actual_start_utc": game["actual_start_utc"],
            "actual_end_utc": game["actual_end_utc"],
            "feature_as_of": snapshot["feature_as_of"],
            "result_available_at": record.available_at.isoformat() if record.available_at else None,
            "assumed_end_at": record.assumed_end_at.isoformat() if record.assumed_end_at else None,
            "source_observed_at": game["source_observed_at"],
            "availability_basis": record.basis,
            "evidence_quality": record.evidence_quality,
            "retrospective_only": record.retrospective_only,
            "availability_policy_version": record.as_dict()["availability_policy_version"],
        },
        "features": {name: features[name] for name in FEATURE_NAMES},
        "labels": labels,
        "quality": {
            "disposition": DISPOSITION_COLD_START if cold_start else DISPOSITION_INCLUDED,
            "cold_start": cold_start,
            "home_cold_start": home["history_sample_count"] == 0,
            "away_cold_start": away["history_sample_count"] == 0,
            "missing_feature_names": missing,
            "data_quality_flags": flags,
            "global_applied_result_count": snapshot["global_applied_result_count"],
        },
        "provenance": {
            "dataset_digest": game["dataset_digest"],
            "certification_digest": game["certification_digest"],
            "source_content_digest": game["source_content_digest"],
            "source_reference": game["source_reference"],
            "feature_policy_version": FEATURE_POLICY_VERSION,
            "state_policy_version": state_policy.policy_version,
            "research_schema_version": RESEARCH_SCHEMA_VERSION,
        },
    }


def build_feature_dataset(
    games: Iterable[dict],
    *,
    availability_policy: AvailabilityPolicy,
    state_policy: StatePolicy | None = None,
) -> dict:
    """基于真实认证比赛生成研究特征数据集（纯离线、确定性）。"""
    games = list(games)
    if not games:
        raise ResearchError("no_games_to_featurize")
    state_policy = state_policy or StatePolicy()
    availability = resolve_all(games, availability_policy)
    summary = policy_summary(availability)

    events = build_event_stream(games, availability)
    targets = build_target_stream(games)
    replay = run_state_replay(games, availability, policy=state_policy)
    snapshots = replay["snapshots"]
    first_season = min(game["season"] for game in games)

    rows: list[dict] = []
    dispositions: dict[str, int] = {}
    for _as_of, gid, game in targets:
        record = availability[gid]
        if not record.usable:
            dispositions[DISPOSITION_BLOCKED] = dispositions.get(DISPOSITION_BLOCKED, 0) + 1
            continue
        row = _build_feature_row(game, snapshots[gid], record,
                                 state_policy=state_policy, first_season=first_season)
        dispositions[row["quality"]["disposition"]] = dispositions.get(
            row["quality"]["disposition"], 0) + 1
        rows.append(row)

    rows.sort(key=lambda r: (r["temporal"]["feature_as_of"], r["game"]["provider_game_id"]))

    missing_counts: dict[str, int] = {name: 0 for name in FEATURE_NAMES}
    for row in rows:
        for name in row["quality"]["missing_feature_names"]:
            missing_counts[name] = missing_counts.get(name, 0) + 1
    total = len(rows) or 1
    missingness = {
        name: {"missing": count, "ratio": round(count / total, 6)}
        for name, count in sorted(missing_counts.items())
    }

    digest = canonical_digest([
        {"game": row["game"], "temporal": row["temporal"], "features": row["features"],
         "labels": row["labels"], "quality": row["quality"], "provenance": row["provenance"]}
        for row in rows
    ])

    return {
        "dataset_kind": "BASKETBALL_PREGAME_RESEARCH_FEATURES",
        "research_schema_version": RESEARCH_SCHEMA_VERSION,
        "feature_policy_version": FEATURE_POLICY_VERSION,
        "feature_count": len(FEATURE_NAMES),
        "feature_names": list(FEATURE_NAMES),
        "row_count": len(rows),
        "input_game_count": len(games),
        "disposition_counts": dict(sorted(dispositions.items())),
        "cold_start_rows": dispositions.get(DISPOSITION_COLD_START, 0),
        "included_rows": dispositions.get(DISPOSITION_INCLUDED, 0),
        "blocked_rows": dispositions.get(DISPOSITION_BLOCKED, 0),
        "excluded_rows": dispositions.get(DISPOSITION_EXCLUDED, 0),
        "invalid_rows": dispositions.get(DISPOSITION_INVALID, 0),
        "feature_missingness": missingness,
        "availability_policy": availability_policy.describe(),
        "availability_summary": summary,
        "state_policy": state_policy.describe(),
        "rows_by_season": _count(rows, lambda r: str(r["game"]["season"])),
        "rows_by_season_label": _count(rows, lambda r: str(r["game"]["season_label"])),
        "label_fields": list(LABEL_FIELDS),
        "labels_excluded_from_features": True,
        "production_store_write": False,
        "research_feature_dataset_digest": digest,
        "rows": rows,
    }


def _count(rows: Iterable[dict], key) -> dict:
    counts: dict[str, int] = {}
    for row in rows:
        value = key(row)
        counts[value] = counts.get(value, 0) + 1
    return dict(sorted(counts.items()))


def feature_schema_document() -> dict:
    """特征规格文档（进产物，供人工审阅与后续冻结）。"""
    return {
        "research_schema_version": RESEARCH_SCHEMA_VERSION,
        "feature_policy_version": FEATURE_POLICY_VERSION,
        "feature_count": len(FEATURE_SPECS),
        "features": [spec.as_dict() for spec in FEATURE_SPECS],
        "label_fields": list(LABEL_FIELDS),
        "feature_label_separation": (
            "labels are produced from the target game's own final score and are never read by the "
            "feature builder; the builder only consumes team-state snapshots gated by availability"
        ),
        "not_available_note": (
            "offensive rating, defensive rating and pace are NOT provided: the certified payload has "
            "no possession counts and no box score, so point differential is never relabelled as an "
            "efficiency metric"
        ),
    }
