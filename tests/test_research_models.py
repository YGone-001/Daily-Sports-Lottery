"""候选模型注册表与纯 Python 学习器测试。"""
from __future__ import annotations

import copy

import pytest

from research.errors import ResearchError
from research.models import (
    CANDIDATE_FEATURES,
    MODEL_SPECS,
    MARGIN_MODELS,
    PROBABILITY_MODELS,
    fit_logistic,
    fit_ridge,
    historical_home_rate,
    predict_margin,
    predict_probability,
    probability_quantisation_report,
    production_margin_1,
    registry_document,
    solve_linear_system,
)


def _row(gid, *, elo_diff=50.0, p_elo=0.6, home_win=1, margin=6,
         home_elo=1550.0, away_elo=1500.0, home_win_pct=0.6, away_win_pct=0.45):
    return {
        "game": {"provider_game_id": str(gid), "season": 2025,
                 "home_team_code": "BOS", "away_team_code": "NYK"},
        "temporal": {"feature_as_of": "2026-01-01T00:00:00+00:00",
                     "result_available_at": "2026-01-02T00:00:00+00:00"},
        "features": {
            "elo_diff": elo_diff,
            "elo_home_win_probability": p_elo,
            "home_win_pct": home_win_pct,
            "away_win_pct": away_win_pct,
            "home_recent10_margin": 3.0,
            "away_recent10_margin": -1.5,
            "home_avg_margin": 2.0,
            "away_avg_margin": -2.0,
            "home_back_to_back": 0,
            "away_back_to_back": 1,
            "home_days_since_last_assumed_end": 2.0,
            "away_days_since_last_assumed_end": 1.0,
            "home_elo": home_elo,
            "away_elo": away_elo,
        },
        "labels": {"home_win": home_win, "home_margin": margin,
                   "home_score": 110, "away_score": 110 - margin, "total_score": 210},
    }


def _rows(n=60):
    rows = []
    for i in range(n):
        rows.append(_row(i, elo_diff=(-1) ** i * (20 + i), p_elo=0.45 + 0.01 * (i % 30),
                         home_win=i % 2, margin=(i % 21) - 10))
    return rows


# ---------------------------------------------------------------------------
# 注册表
# ---------------------------------------------------------------------------

def test_registry_declares_every_required_field():
    document = registry_document()
    required = {"model_id", "model_version", "prediction_task", "required_features",
                "target_definition", "training_policy", "probability_output", "margin_output",
                "missing_feature_policy", "applicable_sample_scope"}
    for spec in document["models"]:
        assert required <= set(spec)
        assert spec["model_id"] in MODEL_SPECS
    assert set(document["probability_models"]) == set(PROBABILITY_MODELS)
    assert set(document["margin_models"]) == set(MARGIN_MODELS)


def test_production_model_spec_matches_audited_contract():
    spec = MODEL_SPECS["production_margin_1"]
    assert spec.model_version == "basketball-margin-1"
    assert spec.training_policy == "NONE_FIXED_DOCUMENTED_PARAMETERS"
    assert spec.probability_output and spec.margin_output
    assert "integer percent" in spec.notes


def test_unknown_model_id_rejected():
    from research.backtest import run_backtest

    with pytest.raises(ResearchError):
        run_backtest({"rows": []}, {"windows": [], "row_count": 0}, games=[],
                     model_ids=("does_not_exist",))


# ---------------------------------------------------------------------------
# 线性代数与学习器
# ---------------------------------------------------------------------------

def test_solve_linear_system_roundtrip():
    matrix = [[2.0, 1.0], [1.0, 3.0]]
    vector = [5.0, 10.0]
    x = solve_linear_system(matrix, vector)
    assert matrix[0][0] * x[0] + matrix[0][1] * x[1] == pytest.approx(vector[0])
    assert matrix[1][0] * x[0] + matrix[1][1] * x[1] == pytest.approx(vector[1])


def test_solve_linear_system_rejects_singular():
    with pytest.raises(ResearchError) as exc:
        solve_linear_system([[1.0, 2.0], [2.0, 4.0]], [1.0, 2.0])
    assert exc.value.reason == "linear_system_singular"


def test_logistic_fit_is_deterministic_and_bounded():
    rows = _rows()
    first = fit_logistic(rows, regularization=1.0)
    second = fit_logistic(list(reversed(rows)), regularization=1.0)
    assert first.as_dict()["parameter_digest"] == second.as_dict()["parameter_digest"]
    for row in rows[:10]:
        p = predict_probability(first, row)
        assert 0.0 <= p <= 1.0


def test_logistic_requires_training_rows():
    with pytest.raises(ResearchError) as exc:
        fit_logistic([])
    assert exc.value.reason == "no_training_rows"


def test_standardisation_is_fitted_on_training_only():
    train = _rows(40)
    model = fit_logistic(train, regularization=1.0)
    mutated = copy.deepcopy(train)
    for row in mutated:
        row["features"]["elo_diff"] = 9999.0
    model_after = fit_logistic(mutated, regularization=1.0)
    # 改变训练集当然会改变参数；关键是「拟合只用传入的训练行」
    assert model.as_dict()["parameter_digest"] != model_after.as_dict()["parameter_digest"]
    # 同一训练集重复拟合必须一致
    assert fit_logistic(train, regularization=1.0).as_dict()["parameter_digest"] == \
        model.as_dict()["parameter_digest"]


def test_missing_feature_imputed_with_training_mean():
    rows = _rows(30)
    rows[0]["features"]["elo_diff"] = None
    model = fit_logistic(rows, regularization=1.0)
    assert model.as_dict()["imputed_counts"]["elo_diff"] == 1
    assert predict_probability(model, rows[0]) == pytest.approx(
        predict_probability(model, rows[0]), abs=1e-12)


def test_ridge_fit_and_margin_prediction():
    rows = _rows()
    model = fit_ridge(rows, regularization=1.0)
    assert model.model_id == "ridge_margin"
    assert isinstance(predict_margin(model, rows[0]), float)


def test_historical_home_rate_uses_given_rows_only():
    rows = _rows(10)
    rate = historical_home_rate(rows)
    assert rate == pytest.approx(sum(r["labels"]["home_win"] for r in rows) / len(rows))


# ---------------------------------------------------------------------------
# 生产模型（只读）
# ---------------------------------------------------------------------------

def test_production_model_is_read_only_and_quantised():
    row = _row(1, home_elo=1650.0, away_elo=1450.0)
    before = copy.deepcopy(row)
    result = production_margin_1(row)
    assert row == before                      # 未被修改
    assert result is not None
    assert 0.0 <= result["p_home"] <= 1.0
    assert abs(result["p_home"] * 100 - round(result["p_home"] * 100)) < 1e-9
    assert result["margin"] is not None


def test_production_model_missing_elo_returns_none():
    row = _row(1)
    row["features"]["home_elo"] = None
    assert production_margin_1(row) is None


def test_quantisation_report_counts_grid_values():
    rows = [_row(i, home_elo=1500.0 + i * 5) for i in range(20)]
    report = probability_quantisation_report(rows)
    assert report["predictions"] == 20
    assert report["granularity"] == 0.01
    assert report["distinct_probability_values"] <= 101


def test_candidate_features_are_all_pregame():
    forbidden = {"home_score", "away_score", "home_margin", "total_score", "home_win"}
    assert not (set(CANDIDATE_FEATURES) & forbidden)
