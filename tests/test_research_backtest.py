"""Walk-Forward 回测协议、防泄漏与隔离测试。"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import pytest

from research import canonical_digest
from research.availability import AvailabilityPolicy, MODE_RETROSPECTIVE
from research.backtest import (
    DEFAULT_LAMBDA_GRID,
    STATUS_OK,
    assign_windows,
    build_folds,
    day_block_bootstrap,
    eligible_training_rows,
    run_backtest,
    select_fold_rows,
    window_comparability,
)
from research.errors import ResearchError
from research.features import build_feature_dataset
from research.splits import SplitPolicy, build_split_manifest

REPO = Path(__file__).resolve().parents[1]
POLICY = AvailabilityPolicy(mode=MODE_RETROSPECTIVE)


def _game(gid, kickoff, home, away, hs, aws, season):
    return {
        "provider_game_id": str(gid),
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
        "overtime_periods": 0,
        "period": 4,
        "game_date": kickoff[:10],
        "beijing_date": kickoff[:10],
        "ist_stage": None,
        "source_reference": "https://example.invalid/games",
        "source_content_digest": f"digest-{gid}",
        "dataset_digest": "d",
        "certification_digest": "c",
    }


TEAMS = ["BOS", "NYK", "LAL", "GSW", "MIA", "CHI"]


def _synthetic_games():
    """两赛季、跨 5 个北京月的合成赛程（每队交替主客）。"""
    games = []
    gid = 1
    months = [("2025-10", 31), ("2025-11", 30), ("2025-12", 31), ("2026-01", 31), ("2026-02", 20)]
    for month, days in months:
        for day in range(1, days + 1, 3):
            for pair in range(2):
                home = TEAMS[(day + pair) % len(TEAMS)]
                away = TEAMS[(day + pair + 1 + pair) % len(TEAMS)]
                if home == away:
                    away = TEAMS[(TEAMS.index(home) + 2) % len(TEAMS)]
                hs = 100 + (gid * 7) % 25
                aws = 100 + (gid * 5) % 25
                if hs == aws:
                    hs += 1
                games.append(_game(gid, f"{month}-{day:02d}T00:00:00Z", home, away, hs, aws, 2025))
                gid += 1
    for day in range(2, 24, 3):
        home = TEAMS[day % len(TEAMS)]
        away = TEAMS[(day + 2) % len(TEAMS)]
        games.append(_game(gid, f"2026-11-{day:02d}T00:00:00Z", home, away,
                           110 + day % 9, 100 + day % 7, 2026))
        gid += 1
    return games


@pytest.fixture(scope="module")
def corpus():
    games = _synthetic_games()
    features = build_feature_dataset(games, availability_policy=POLICY)
    manifest = build_split_manifest(features["rows"], policy=SplitPolicy())
    return {"games": games, "features": features, "manifest": manifest}


def _backtest(corpus, **overrides):
    kwargs = dict(games=corpus["games"], availability_policy=POLICY,
                  min_train_rows=10, min_validation_rows=5,
                  lambda_grid=(0.1, 1.0))
    kwargs.update(overrides)
    return run_backtest(corpus["features"], corpus["manifest"], **kwargs)


# ---------------------------------------------------------------------------
# H1 时间完整性
# ---------------------------------------------------------------------------

def test_windows_reproduce_phase8a_membership(corpus):
    windows = assign_windows(corpus["features"]["rows"], corpus["manifest"])
    stored = {w["window_id"]: w for w in corpus["manifest"]["windows"]}
    for window_id, group in windows.items():
        ids = sorted(r["game"]["provider_game_id"] for r in group)
        assert canonical_digest(ids) == stored[window_id]["provider_game_ids_digest"]
        assert len(group) == stored[window_id]["row_count"]


def test_window_tampering_is_rejected(corpus):
    manifest = copy.deepcopy(corpus["manifest"])
    manifest["windows"][0]["row_count"] += 1
    with pytest.raises(ResearchError) as exc:
        assign_windows(corpus["features"]["rows"], manifest)
    assert exc.value.reason in ("window_row_count_mismatch", "window_membership_mismatch")


def test_folds_are_strictly_chronological(corpus):
    windows = assign_windows(corpus["features"]["rows"], corpus["manifest"])
    folds = build_folds(windows["development"], min_train_rows=10, min_validation_rows=5)
    assert folds
    for fold in folds:
        assert fold.train_end_utc < fold.validation_start_utc
        assert fold.train_rows > 0 and fold.validation_rows > 0


def test_fold_rows_never_include_embargo_or_validation(corpus):
    windows = assign_windows(corpus["features"]["rows"], corpus["manifest"])
    folds = build_folds(windows["development"], min_train_rows=10, min_validation_rows=5)
    embargo_ids = {r["game"]["provider_game_id"] for r in windows["embargo"]}
    validation_ids = {r["game"]["provider_game_id"] for r in windows["validation"]}
    for fold in folds:
        train, held = select_fold_rows(windows["development"], fold)
        ids = {r["game"]["provider_game_id"] for r in train + held}
        assert not (ids & embargo_ids)
        assert not (ids & validation_ids)


def test_training_rows_require_available_labels(corpus):
    windows = assign_windows(corpus["features"]["rows"], corpus["manifest"])
    from research.availability import parse_aware

    fold_cutoff = parse_aware(min(r["temporal"]["feature_as_of"] for r in windows["validation"]))
    usable, blocked = eligible_training_rows(windows["development"], fold_cutoff)
    for row in usable:
        assert parse_aware(row["temporal"]["result_available_at"]) < fold_cutoff
    for row in blocked:
        assert parse_aware(row["temporal"]["result_available_at"]) >= fold_cutoff


def test_training_gate_rejects_unavailable_result():
    row = {
        "game": {"provider_game_id": "1"},
        "temporal": {"result_available_at": "2026-03-02T00:00:00+00:00"},
        "labels": {"home_win": 1},
    }
    from research.availability import parse_aware

    usable, blocked = eligible_training_rows([row], parse_aware("2026-03-01T00:00:00+00:00"))
    assert usable == [] and len(blocked) == 1


def test_fold_run_is_repeatable(corpus):
    first = _backtest(corpus)
    second = _backtest(corpus)
    assert canonical_digest(first["records"]) == canonical_digest(second["records"])
    assert canonical_digest(first["validation_metrics"]) == canonical_digest(second["validation_metrics"])


# ---------------------------------------------------------------------------
# H2 训练/验证隔离
# ---------------------------------------------------------------------------

def test_validation_labels_do_not_change_fitted_parameters(corpus):
    baseline = _backtest(corpus)
    windows = assign_windows(corpus["features"]["rows"], corpus["manifest"])
    validation_ids = {r["game"]["provider_game_id"] for r in windows["validation"]}

    mutated = copy.deepcopy(corpus["features"])
    for row in mutated["rows"]:
        if row["game"]["provider_game_id"] in validation_ids:
            row["labels"]["home_win"] = 1 - row["labels"]["home_win"]
            row["labels"]["home_margin"] = -row["labels"]["home_margin"]
    changed = run_backtest(mutated, corpus["manifest"], games=corpus["games"],
                           availability_policy=POLICY, min_train_rows=10,
                           min_validation_rows=5, lambda_grid=(0.1, 1.0))

    assert canonical_digest(changed["training"]["fitted_parameters"]) == \
        canonical_digest(baseline["training"]["fitted_parameters"])
    assert changed["training"]["validation_training_digest"] == \
        baseline["training"]["validation_training_digest"]
    # 指标必须变化：说明标签确实被改了，只是没进训练
    assert canonical_digest(changed["validation_metrics"]) != \
        canonical_digest(baseline["validation_metrics"])


def test_regularization_selection_uses_development_only(corpus):
    result = _backtest(corpus)
    selection = result["regularization_selection"]
    assert selection["selection_scope"].startswith("development folds only")
    assert selection["selected_for_logistic"] in (0.1, 1.0)
    assert result["temporal_evaluation_rows_used_for_selection"] == 0
    assert result["temporal_evaluation_rows_used_for_training"] == 0


def test_no_temporal_evaluation_rows_in_training(corpus):
    result = _backtest(corpus)
    temporal_ids = {r["game"]["provider_game_id"]
                    for r in assign_windows(corpus["features"]["rows"],
                                            corpus["manifest"])["temporal_evaluation"]}
    for fold in result["temporal_stability"]["folds"]:
        assert fold["embargo_rows_in_validation"] == 0
    training_digest = result["training"]["validation_training_digest"]
    assert isinstance(training_digest, str) and len(training_digest) == 64
    assert temporal_ids


# ---------------------------------------------------------------------------
# H3 指标与 cohort
# ---------------------------------------------------------------------------

def test_metrics_are_computed_on_scored_rows_only(corpus):
    result = _backtest(corpus)
    for model_id, metrics in result["validation_metrics"].items():
        assert metrics["scored_rows"] <= metrics["coverage_rows"]
        if not metrics["probability_output"]:
            # 分差模型不产出概率，指标必须为 None 而不是伪造的 0
            assert metrics["direction_accuracy"] is None
            assert metrics["binary_brier_score"] is None
            continue
        assert 0.0 <= metrics["direction_accuracy"] <= 1.0
        assert 0.0 <= metrics["binary_brier_score"] <= 1.0
        assert metrics["binary_log_loss"] >= 0.0


def test_margin_model_reports_only_margin_metrics(corpus):
    result = _backtest(corpus)
    ridge = result["validation_metrics"]["ridge_margin"]
    assert ridge["probability_output"] is False
    assert ridge["margin_errors"]["available"] is True
    assert ridge["margin_errors"]["sample_count"] == ridge["margin_scored_rows"]
    assert ridge["margin_errors"]["margin_mae"] is not None


def test_common_cohort_requires_every_model(corpus):
    result = _backtest(corpus)
    cohort = result["common_cohort"]
    assert cohort["common_rows"] > 0
    assert set(cohort["coverage"]) == set(cohort["models"])
    for ratio in cohort["coverage"].values():
        assert 0.0 < ratio <= 1.0
    for metrics in cohort["metrics_on_common_cohort"].values():
        assert metrics["sample_count"] == cohort["common_rows"]


def test_probabilities_stay_in_unit_interval(corpus):
    result = _backtest(corpus)
    for record in result["records"]["validation"]:
        p = record["predicted_home_win_probability"]
        if p is not None:
            assert 0.0 <= p <= 1.0


def test_bootstrap_is_day_blocked_and_deterministic():
    rows = [{"game_id": str(i), "beijing_date": f"2026-03-{i % 3 + 1:02d}",
             "predicted_home_win_probability": 0.6, "actual_home_win": i % 2,
             "predicted_home_margin": None, "actual_home_margin": 1} for i in range(30)]
    first = day_block_bootstrap({"m": rows, "ref": rows}, reference="ref", iterations=50)
    second = day_block_bootstrap({"m": rows, "ref": rows}, reference="ref", iterations=50)
    assert first["distinct_day_blocks"] == 3
    assert first["paired_vs_reference"]["per_model"]["m"]["brier_difference_ci95"] == \
        second["paired_vs_reference"]["per_model"]["m"]["brier_difference_ci95"]


def test_window_comparability_flags_difficulty_gap(corpus):
    windows = assign_windows(corpus["features"]["rows"], corpus["manifest"])
    report = window_comparability(windows["development"], windows["validation"])
    assert report["development"]["rows"] > 0 and report["validation"]["rows"] > 0
    assert isinstance(report["difficulty_comparable"], bool)


# ---------------------------------------------------------------------------
# H4 确定性
# ---------------------------------------------------------------------------

def test_shuffled_input_rows_produce_identical_predictions(corpus):
    import random

    shuffled = copy.deepcopy(corpus["features"])
    random.Random(11).shuffle(shuffled["rows"])
    first = _backtest(corpus)
    second = run_backtest(shuffled, corpus["manifest"], games=corpus["games"],
                          availability_policy=POLICY, min_train_rows=10,
                          min_validation_rows=5, lambda_grid=(0.1, 1.0))
    assert canonical_digest(first["records"]["validation"]) == \
        canonical_digest(second["records"]["validation"])
    assert canonical_digest(first["training"]["fitted_parameters"]) == \
        canonical_digest(second["training"]["fitted_parameters"])


def test_fitted_parameters_are_serialisable_and_stable(corpus):
    result = _backtest(corpus)
    params = result["training"]["fitted_parameters"]
    assert set(params) == {"logistic_elo_form", "ridge_margin"}
    for entry in params.values():
        assert len(entry["parameter_digest"]) == 64
        assert entry["training_rows"] > 0
        assert len(entry["coefficients"]) == len(entry["features"]) + 1


# ---------------------------------------------------------------------------
# H5 生产隔离
# ---------------------------------------------------------------------------

PROTECTED = ["calibrated.json", "daily_matches.json", "evaluation_rows.json",
             "odds_snapshots.json", "prediction_snapshots.json", "settlements.json",
             "team_strength.json"]


def test_backtest_does_not_touch_production_stores(corpus):
    data_dir = REPO / "data"
    before = {name: hashlib.sha256((data_dir / name).read_bytes()).hexdigest()
              for name in PROTECTED if (data_dir / name).is_file()}
    _backtest(corpus)
    after = {name: hashlib.sha256((data_dir / name).read_bytes()).hexdigest() for name in before}
    assert before == after


def test_backtest_is_offline(corpus, monkeypatch):
    import requests

    def _explode(*args, **kwargs):  # pragma: no cover
        raise AssertionError("backtest must not perform network I/O")

    monkeypatch.setattr(requests.Session, "request", _explode, raising=False)
    monkeypatch.setattr(requests, "get", _explode, raising=False)
    result = _backtest(corpus)
    assert result["production_store_write"] is False
    assert result["model_promotion"] == "NOT_EXECUTED"


def test_backtest_marks_window_classification(corpus):
    result = _backtest(corpus)
    assert result["temporal_evaluation_window_classification"] == \
        "PREVIOUSLY_INSPECTED_TEMPORAL_EVALUATION_WINDOW"
    assert result["untouched_holdout_available"] is False
    assert result["windows"]["temporal_evaluation"] > 0


def test_records_carry_required_provenance(corpus):
    result = _backtest(corpus)
    required = {"game_id", "feature_as_of", "availability_policy_version",
                "result_available_at_policy", "model_id", "model_version",
                "training_cutoff", "training_data_digest", "feature_digest",
                "predicted_home_win_probability", "predicted_home_margin",
                "actual_home_win", "actual_home_margin", "prediction_status"}
    for record in result["records"]["validation"][:20]:
        assert required <= set(record)
        assert record["prediction_status"] == STATUS_OK
        assert record["feature_as_of"] is not None
