"""赛前特征数据集与时间泄漏对抗测试（Workstream E / I2）。"""
from __future__ import annotations

import copy

import pytest

from research.availability import MODE_RETROSPECTIVE, MODE_STRICT, AvailabilityPolicy
from research.errors import ResearchError
from research.features import (
    FEATURE_NAMES,
    LABEL_FIELDS,
    build_feature_dataset,
    feature_schema_document,
)

CLOSED_DAY = AvailabilityPolicy(mode=MODE_RETROSPECTIVE)
OPEN_DAY = AvailabilityPolicy(mode=MODE_RETROSPECTIVE, closed_day_block=False)


def _game(gid, kickoff, home="BOS", away="NYK", hs=110, aws=100, season=2026, ot=0):
    return {
        "provider_game_id": gid,
        "season": season,
        "season_label": f"{season}-{str(season + 1)[-2:]}",
        "competition_type": "NORMAL_REGULAR",
        "regular_season_eligible": True,
        "home_team_id": "2",
        "away_team_id": "20",
        "home_team_code": home,
        "away_team_code": away,
        "home_team_name": home,
        "away_team_name": away,
        "scheduled_start_utc": kickoff,
        "actual_start_utc": None,
        "actual_end_utc": None,
        "source_observed_at": "2026-12-01T00:00:00+08:00",
        "status_state": "final",
        "home_final_score": hs,
        "away_final_score": aws,
        "overtime_periods": ot,
        "period": 4,
        "game_date": kickoff[:10],
        "beijing_date": kickoff[:10],
        "ist_stage": None,
        "source_reference": "https://example.invalid/games",
        "source_content_digest": f"digest-{gid}",
        "dataset_digest": "dataset-digest",
        "certification_digest": "cert-digest",
    }


def _season_games():
    """三支球队、跨 8 天的小型合成赛季。"""
    plan = [
        ("1", "2026-11-02T00:00:00Z", "BOS", "NYK", 110, 100),
        ("2", "2026-11-03T00:00:00Z", "LAL", "GSW", 99, 105),
        ("3", "2026-11-04T00:00:00Z", "BOS", "LAL", 120, 118),
        ("4", "2026-11-05T00:00:00Z", "NYK", "GSW", 90, 101),
        ("5", "2026-11-06T00:00:00Z", "BOS", "GSW", 95, 112),
        ("6", "2026-11-07T00:00:00Z", "LAL", "NYK", 130, 128),
    ]
    return [_game(*item) for item in plan]


def _rows_by_id(dataset):
    return {row["game"]["provider_game_id"]: row for row in dataset["rows"]}


# ---------------------------------------------------------------------------
# 结构与特征/标签隔离
# ---------------------------------------------------------------------------

def test_dataset_structure_and_separation():
    dataset = build_feature_dataset(_season_games(), availability_policy=CLOSED_DAY)
    assert dataset["row_count"] == 6
    assert dataset["feature_count"] == len(FEATURE_NAMES)
    assert dataset["production_store_write"] is False
    row = dataset["rows"][0]
    assert set(row) == {"game", "temporal", "features", "labels", "quality", "provenance"}
    assert set(row["features"]) == set(FEATURE_NAMES)
    assert set(row["labels"]) == set(LABEL_FIELDS)
    assert not (set(FEATURE_NAMES) & set(LABEL_FIELDS))
    assert row["temporal"]["actual_start_utc"] is None
    assert row["temporal"]["actual_end_utc"] is None
    assert row["temporal"]["retrospective_only"] is True


def test_feature_schema_documents_every_feature():
    document = feature_schema_document()
    assert document["feature_count"] == len(FEATURE_NAMES)
    names = [f["feature_name"] for f in document["features"]]
    assert names == list(FEATURE_NAMES)
    for spec in document["features"]:
        assert spec["semantic_definition"] and spec["availability_rule"]
        assert spec["null_handling"] and spec["valid_range"]
        assert isinstance(spec["minimum_sample_requirement"], int)
    assert "NOT provided" in document["not_available_note"] or "NOT" in document["not_available_note"]


def test_labels_never_feed_features():
    """同一场比赛改标签不应改变它自己的任何赛前特征。"""
    games = _season_games()
    baseline = _rows_by_id(build_feature_dataset(games, availability_policy=CLOSED_DAY))

    tampered = copy.deepcopy(games)
    for game in tampered:
        if game["provider_game_id"] == "4":
            game["home_final_score"], game["away_final_score"] = 200, 60
    changed = _rows_by_id(build_feature_dataset(tampered, availability_policy=CLOSED_DAY))

    assert changed["4"]["features"] == baseline["4"]["features"]
    assert changed["4"]["labels"]["home_win"] != baseline["4"]["labels"]["home_win"]


def test_future_results_do_not_change_past_features():
    games = _season_games()
    baseline = _rows_by_id(build_feature_dataset(games, availability_policy=CLOSED_DAY))

    tampered = copy.deepcopy(games)
    for game in tampered:
        if game["provider_game_id"] == "6":
            game["home_final_score"], game["away_final_score"] = 60, 200
    changed = _rows_by_id(build_feature_dataset(tampered, availability_policy=CLOSED_DAY))

    for gid in ("1", "2", "3", "4", "5"):
        assert changed[gid]["features"] == baseline[gid]["features"]
        assert changed[gid]["labels"] == baseline[gid]["labels"]


def test_overlapping_game_does_not_pollute_middle_game():
    """较早开赛但很晚结束的比赛，不得进入中间比赛的赛前特征。"""
    games = [
        _game("A", "2026-11-02T00:00:00Z", "BOS", "NYK", 150, 80, ot=5),   # 加时 5 个，结束很晚
        _game("B", "2026-11-02T03:00:00Z", "LAL", "GSW", 99, 105),
        _game("C", "2026-11-02T06:00:00Z", "BOS", "LAL", 110, 100),
    ]
    rows = _rows_by_id(build_feature_dataset(games, availability_policy=OPEN_DAY))
    # A 假定结束于 03:45Z：晚于 B 的 03:00Z 开赛 -> 不得进入 B
    assert rows["B"]["features"]["home_games_played"] == 0
    assert rows["B"]["features"]["away_games_played"] == 0
    assert rows["B"]["features"]["min_history_sample_count"] == 0
    # 但 A 确实早于 C 的 06:00Z 开赛结束 -> 对 C 合法可用，且只计 1 场
    assert rows["C"]["features"]["home_games_played"] == 1
    assert rows["C"]["features"]["home_history_sample_count"] == 1


def test_prefix_invariance():
    """在历史前缀上生成特征，再附加后续比赛，相同目标的赛前特征必须一致。"""
    games = _season_games()
    prefix = build_feature_dataset(games[:4], availability_policy=CLOSED_DAY)
    full = build_feature_dataset(games, availability_policy=CLOSED_DAY)
    prefix_rows = _rows_by_id(prefix)
    full_rows = _rows_by_id(full)
    assert set(prefix_rows) <= set(full_rows)
    for gid, row in prefix_rows.items():
        assert full_rows[gid]["features"] == row["features"]
        assert full_rows[gid]["temporal"] == row["temporal"]


def test_shuffled_input_is_deterministic():
    import random

    games = _season_games()
    first = build_feature_dataset(games, availability_policy=CLOSED_DAY)
    shuffled = list(games)
    random.Random(7).shuffle(shuffled)
    second = build_feature_dataset(shuffled, availability_policy=CLOSED_DAY)
    assert first["research_feature_dataset_digest"] == second["research_feature_dataset_digest"]
    assert [r["game"]["provider_game_id"] for r in first["rows"]] == \
           [r["game"]["provider_game_id"] for r in second["rows"]]


def test_repeated_build_is_identical():
    games = _season_games()
    first = build_feature_dataset(games, availability_policy=CLOSED_DAY)
    second = build_feature_dataset(list(reversed(games)), availability_policy=CLOSED_DAY)
    assert first["research_feature_dataset_digest"] == second["research_feature_dataset_digest"]


# ---------------------------------------------------------------------------
# 冷启动与缺失
# ---------------------------------------------------------------------------

def test_cold_start_rows_are_flagged_not_faked():
    dataset = build_feature_dataset(_season_games(), availability_policy=CLOSED_DAY)
    first = _rows_by_id(dataset)["1"]
    assert first["quality"]["disposition"] == "COLD_START_INCLUDED"
    assert first["quality"]["cold_start"] is True
    assert first["features"]["home_elo"] == 1500.0
    assert first["features"]["home_elo_is_prior_default"] == 1
    assert first["features"]["home_recent10_win_pct"] is None
    assert first["features"]["home_win_pct"] is None
    assert first["features"]["feature_missing_count"] > 0
    assert "COLD_START" in first["quality"]["data_quality_flags"]


def test_missingness_ratio_matches_missing_count():
    dataset = build_feature_dataset(_season_games(), availability_policy=CLOSED_DAY)
    for row in dataset["rows"]:
        expected = row["features"]["feature_missing_count"] / dataset["feature_count"]
        assert row["features"]["feature_missing_ratio"] == pytest.approx(expected, abs=1e-6)


def test_missingness_summary_covers_every_feature():
    dataset = build_feature_dataset(_season_games(), availability_policy=CLOSED_DAY)
    assert set(dataset["feature_missingness"]) == set(FEATURE_NAMES)


def test_availability_limited_rows_are_reported():
    dataset = build_feature_dataset(_season_games(), availability_policy=CLOSED_DAY)
    assert dataset["cold_start_rows"] + dataset["included_rows"] == dataset["row_count"]
    assert dataset["blocked_rows"] == 0
    assert dataset["availability_summary"]["retrospective_only_count"] == dataset["row_count"]


# ---------------------------------------------------------------------------
# 两种模式互不冒充
# ---------------------------------------------------------------------------

def test_strict_mode_yields_no_history_for_post_hoc_collection():
    """真实数据的观测时刻晚于所有比赛，严格模式下历史样本应为 0。"""
    dataset = build_feature_dataset(_season_games(), availability_policy=AvailabilityPolicy(mode=MODE_STRICT))
    assert dataset["row_count"] == 6
    for row in dataset["rows"]:
        assert row["features"]["home_history_sample_count"] == 0
        assert row["features"]["away_history_sample_count"] == 0
        assert row["temporal"]["retrospective_only"] is False
        assert row["quality"]["disposition"] == "COLD_START_INCLUDED"


def test_retrospective_mode_never_claims_real_observation():
    dataset = build_feature_dataset(_season_games(), availability_policy=CLOSED_DAY)
    assert dataset["availability_summary"]["real_observation_count"] == 0
    assert dataset["availability_summary"]["actual_end_time_available"] is False
    for row in dataset["rows"]:
        assert row["temporal"]["evidence_quality"] == "ASSUMED_DURATION_NO_ACTUAL_END"
        assert "RETROSPECTIVE_AVAILABILITY_ASSUMPTION" in row["quality"]["data_quality_flags"]


def test_empty_input_fails_closed():
    with pytest.raises(ResearchError) as exc:
        build_feature_dataset([], availability_policy=CLOSED_DAY)
    assert exc.value.reason == "no_games_to_featurize"
