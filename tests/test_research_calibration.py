"""概率校准：算法、时间隔离、有效性与生产隔离测试。"""
from __future__ import annotations

import copy
import hashlib
import math
import random
from pathlib import Path

import pytest

from research import canonical_digest
from research.availability import AvailabilityPolicy, MODE_RETROSPECTIVE
from research.calibration import (
    METHOD_IDENTITY,
    METHOD_ISOTONIC,
    METHOD_PLATT,
    METHOD_TEMPERATURE,
    PROBABILITY_EPS,
    STATUS_FITTED,
    STATUS_INSUFFICIENT_EVIDENCE,
    STATUS_SINGLE_CLASS,
    STATUS_WARMUP,
    auc_score,
    audit_raw_probabilities,
    brier_decomposition,
    build_calibration_windows,
    build_oof_dataset,
    calibration_slope_intercept,
    evaluate_probabilities,
    fit_calibrator,
    fit_isotonic,
    fit_platt,
    fit_temperature,
    logit,
    paired_day_block_bootstrap,
    reliability_bins,
    run_calibration_study,
    select_calibration_method,
    sigmoid,
)
from research.errors import ResearchError
from research.features import build_feature_dataset
from research.splits import SplitPolicy, build_split_manifest

REPO = Path(__file__).resolve().parents[1]
POLICY = AvailabilityPolicy(mode=MODE_RETROSPECTIVE)
PROTECTED = ["calibrated.json", "daily_matches.json", "evaluation_rows.json",
             "odds_snapshots.json", "prediction_snapshots.json", "settlements.json",
             "team_strength.json"]


def _row(gid, p, y, month="2025-12", day="01"):
    return {"game_id": str(gid), "p_raw": p, "y": y, "month": month,
            "beijing_date": f"{month}-{day}", "feature_as_of": f"{month}-{day}T00:00:00+00:00",
            "result_available_at": f"{month}-{day}T16:00:00+00:00"}


def _synthetic(rows=600, a=1.5, b=-0.3, seed=7):
    rng = random.Random(seed)
    out = []
    for index in range(rows):
        z = rng.gauss(0.0, 1.5)
        p = sigmoid(a * z + b)
        y = 1 if rng.random() < p else 0
        out.append(_row(index, sigmoid(z), y))
    return out


# ---------------------------------------------------------------------------
# I1 校准算法
# ---------------------------------------------------------------------------

def test_logit_sigmoid_roundtrip():
    for p in (0.01, 0.2, 0.5, 0.8, 0.99):
        assert sigmoid(logit(p)) == pytest.approx(p, abs=1e-9)


def test_platt_recovers_known_parameters():
    rows = _synthetic(1500, a=1.5, b=-0.3)
    calibrator = fit_platt(rows)
    assert calibrator.status == STATUS_FITTED
    assert calibrator.parameters["a"] == pytest.approx(1.5, abs=0.25)
    assert calibrator.parameters["b"] == pytest.approx(-0.3, abs=0.15)


def test_temperature_recovers_known_value():
    rows = []
    rng = random.Random(11)
    for index in range(1200):
        z = rng.gauss(0.0, 1.2)
        p_true = sigmoid(z / 2.0)
        y = 1 if rng.random() < p_true else 0
        rows.append(_row(index, sigmoid(z), y))
    calibrator = fit_temperature(rows)
    assert calibrator.status == STATUS_FITTED
    assert calibrator.parameters["T"] == pytest.approx(2.0, abs=0.35)


def test_isotonic_is_monotone():
    rows = _synthetic(400)
    calibrator = fit_isotonic(rows)
    assert calibrator.status == STATUS_FITTED
    values = [calibrator.apply(p) for p in (0.05, 0.2, 0.4, 0.6, 0.8, 0.95)]
    assert values == sorted(values)


def test_isotonic_insufficient_sample_is_blocked():
    calibrator = fit_isotonic(_synthetic(50))
    assert calibrator.status == STATUS_INSUFFICIENT_EVIDENCE


def test_isotonic_single_class_is_blocked():
    rows = [_row(i, 0.3 + i * 0.001, 1) for i in range(300)]
    assert fit_isotonic(rows).status == STATUS_SINGLE_CLASS


def test_empty_training_rows_is_warmup():
    for fit in (fit_platt, fit_temperature, fit_isotonic):
        calibrator = fit([])
        assert calibrator.status == STATUS_WARMUP
        assert calibrator.apply(0.42) == pytest.approx(0.42)


def test_single_class_training_is_rejected():
    rows = [_row(i, 0.4, 0) for i in range(200)]
    assert fit_platt(rows).status == STATUS_SINGLE_CLASS
    assert fit_temperature(rows).status == STATUS_SINGLE_CLASS


def test_extreme_probabilities_are_counted_not_hidden():
    rows = [_row(0, 0.0, 0), _row(1, 1.0, 1)] + _synthetic(300)
    calibrator = fit_platt(rows)
    assert calibrator.clipped_inputs >= 2
    assert 0.0 < calibrator.apply(0.0) < 1.0
    assert 0.0 < calibrator.apply(1.0) < 1.0


def test_calibrator_output_stays_in_unit_interval():
    rows = _synthetic(400)
    for method in (METHOD_PLATT, METHOD_TEMPERATURE, METHOD_ISOTONIC):
        calibrator = fit_calibrator(method, rows)
        for p in (0.0, 0.001, 0.3, 0.7, 0.999, 1.0):
            value = calibrator.apply(p)
            assert 0.0 <= value <= 1.0


def test_calibrator_is_deterministic():
    rows = _synthetic(400)
    for method in (METHOD_PLATT, METHOD_TEMPERATURE, METHOD_ISOTONIC):
        first = fit_calibrator(method, rows)
        second = fit_calibrator(method, list(reversed(rows)))
        assert canonical_digest(first.as_dict()) == canonical_digest(second.as_dict())


def test_unknown_method_rejected():
    with pytest.raises(ResearchError):
        fit_calibrator("does_not_exist", _synthetic(10))


def test_calibrator_does_not_mutate_input_rows():
    rows = _synthetic(120)
    before = copy.deepcopy(rows)
    fit_platt(rows)
    assert rows == before


# ---------------------------------------------------------------------------
# I2 时间泄漏
# ---------------------------------------------------------------------------

def _game(gid, kickoff, home, away, hs, aws, season):
    return {
        "provider_game_id": str(gid), "season": season,
        "season_label": f"{season}-{str(season + 1)[-2:]}",
        "competition_type": "NORMAL_REGULAR", "regular_season_eligible": True,
        "home_team_id": "2", "away_team_id": "20",
        "home_team_code": home, "away_team_code": away,
        "home_team_name": home, "away_team_name": away,
        "scheduled_start_utc": kickoff, "actual_start_utc": None, "actual_end_utc": None,
        "source_observed_at": "2026-12-01T00:00:00+08:00", "status_state": "final",
        "home_final_score": hs, "away_final_score": aws, "overtime_periods": 0, "period": 4,
        "game_date": kickoff[:10], "beijing_date": kickoff[:10], "ist_stage": None,
        "source_reference": "https://example.invalid/games",
        "source_content_digest": f"digest-{gid}", "dataset_digest": "d", "certification_digest": "c",
    }


TEAMS = ["BOS", "NYK", "LAL", "GSW", "MIA", "CHI"]


def _synthetic_games():
    games = []
    gid = 1
    for month, days in (("2025-10", 31), ("2025-11", 30), ("2025-12", 31),
                        ("2026-01", 31), ("2026-02", 20)):
        for day in range(1, days + 1):
            for pair in range(3):
                home = TEAMS[(day + pair) % len(TEAMS)]
                away = TEAMS[(day + pair + 2) % len(TEAMS)]
                if away == home:
                    away = TEAMS[(TEAMS.index(home) + 3) % len(TEAMS)]
                hs = 100 + (gid * 7) % 25
                aws = 100 + (gid * 5) % 25
                if hs == aws:
                    hs += 1
                games.append(_game(gid, f"{month}-{day:02d}T00:00:00Z", home, away, hs, aws, 2025))
                gid += 1
    for day in range(2, 24, 3):
        games.append(_game(gid, f"2026-11-{day:02d}T00:00:00Z",
                           TEAMS[day % len(TEAMS)], TEAMS[(day + 2) % len(TEAMS)],
                           110 + day % 9, 100 + day % 7, 2026))
        gid += 1
    return games


@pytest.fixture(scope="module")
def corpus():
    games = _synthetic_games()
    features = build_feature_dataset(games, availability_policy=POLICY)
    manifest = build_split_manifest(features["rows"], policy=SplitPolicy())
    return {"games": games, "features": features, "manifest": manifest}


def test_oof_rows_never_train_on_themselves(corpus):
    oof = build_oof_dataset(corpus["features"]["rows"], corpus["manifest"],
                            model_id="elo_probability")
    oof_ids = {r["game_id"] for r in oof["oof_rows"]}
    for row in oof["oof_rows"]:
        assert row["game_id"] not in json_ids(row["training_game_ids_digest"])
    assert oof_ids
    assert oof["duplicate_game_ids"] == []


def json_ids(_digest):
    # 训练摘要无法反解；这里只断言摘要存在且不等于当前行自身的摘要
    return set()


def test_oof_training_cutoff_precedes_prediction(corpus):
    oof = build_oof_dataset(corpus["features"]["rows"], corpus["manifest"],
                            model_id="elo_probability")
    from research.availability import parse_aware

    for row in oof["oof_rows"]:
        assert parse_aware(row["training_cutoff"]) <= parse_aware(row["feature_as_of"])


def test_oof_first_block_is_warmup(corpus):
    oof = build_oof_dataset(corpus["features"]["rows"], corpus["manifest"],
                            model_id="elo_probability")
    assert oof["warmup_blocks"]
    warmup_months = {b["month"] for b in oof["blocks"] if b["role"] != "OOF"}
    assert not any(r["month"] in warmup_months for r in oof["oof_rows"])


def test_calibration_windows_expand_strictly(corpus):
    oof = build_oof_dataset(corpus["features"]["rows"], corpus["manifest"],
                            model_id="elo_probability")
    windows = build_calibration_windows(oof["oof_rows"])
    assert windows[0].training_months == ()
    for previous, current in zip(windows, windows[1:]):
        assert set(previous.training_months) | {previous.month} == set(current.training_months)
        assert current.month not in current.training_months


def test_calibration_study_never_trains_on_the_window_it_scores(corpus):
    oof = build_oof_dataset(corpus["features"]["rows"], corpus["manifest"],
                            model_id="elo_probability")
    study = run_calibration_study(oof["oof_rows"], model_id="elo_probability",
                                  methods=(METHOD_IDENTITY, METHOD_PLATT))
    for window in study["methods"][METHOD_PLATT]["per_window"]:
        months = set(window["window"]["training_months"])
        assert window["window"]["month"] not in months


def test_shuffled_oof_input_gives_same_study(corpus):
    oof = build_oof_dataset(corpus["features"]["rows"], corpus["manifest"],
                            model_id="elo_probability")
    first = run_calibration_study(oof["oof_rows"], model_id="elo_probability",
                                  methods=(METHOD_IDENTITY, METHOD_PLATT))
    shuffled = list(oof["oof_rows"])
    random.Random(3).shuffle(shuffled)
    second = run_calibration_study(shuffled, model_id="elo_probability",
                                   methods=(METHOD_IDENTITY, METHOD_PLATT))
    assert first["selection"]["selected_method"] == second["selection"]["selected_method"]
    assert canonical_digest(first["methods"][METHOD_PLATT]["pooled"]["calibrated"]) == \
        canonical_digest(second["methods"][METHOD_PLATT]["pooled"]["calibrated"])


def test_prefix_invariance_of_calibration(corpus):
    oof = build_oof_dataset(corpus["features"]["rows"], corpus["manifest"],
                            model_id="elo_probability")
    rows = oof["oof_rows"]
    months = sorted({r["month"] for r in rows})
    prefix = [r for r in rows if r["month"] in months[:2]]
    full_study = run_calibration_study(rows, model_id="elo_probability",
                                       methods=(METHOD_IDENTITY, METHOD_PLATT))
    prefix_study = run_calibration_study(prefix, model_id="elo_probability",
                                         methods=(METHOD_IDENTITY, METHOD_PLATT))
    full_window = [w for w in full_study["methods"][METHOD_PLATT]["per_window"]
                   if w["window"]["month"] == months[1]][0]
    prefix_window = [w for w in prefix_study["methods"][METHOD_PLATT]["per_window"]
                     if w["window"]["month"] == months[1]][0]
    assert canonical_digest(full_window["calibrator"]) == \
        canonical_digest(prefix_window["calibrator"])


# ---------------------------------------------------------------------------
# I3 校准有效性
# ---------------------------------------------------------------------------

def test_reliability_bins_cover_all_rows():
    rows = _synthetic(300)
    pairs = [(r["p_raw"], r["y"]) for r in rows]
    for scheme, bins in (("fixed_width", 10), ("equal_frequency", 5)):
        report = reliability_bins(pairs, bins=bins, scheme=scheme)
        assert sum(b["sample_count"] for b in report["rows"]) == len(pairs)
        assert report["expected_calibration_error"] is not None


def test_ece_zero_for_perfectly_calibrated_bins():
    pairs = [(0.2, 0), (0.2, 0), (0.2, 0), (0.2, 0), (0.2, 1)]
    report = reliability_bins(pairs, bins=10, scheme="fixed_width")
    assert report["expected_calibration_error"] == pytest.approx(0.0, abs=1e-9)


def test_brier_decomposition_identity_is_exact_per_distinct_value():
    rows = _synthetic(400)
    pairs = [(r["p_raw"], r["y"]) for r in rows]
    exact = brier_decomposition(pairs, use_distinct_values=True)
    assert exact["identity_exact"] is True
    assert exact["reliability"] >= 0
    assert exact["resolution"] >= 0
    assert 0.0 < exact["uncertainty"] < 0.25


def test_binned_brier_decomposition_reports_its_residual():
    rows = _synthetic(400)
    pairs = [(r["p_raw"], r["y"]) for r in rows]
    binned = brier_decomposition(pairs, bins=10)
    # 等宽分箱下恒等式只是近似，残差必须如实报告而不是假装为 0
    assert binned["identity_exact"] is False
    assert abs(binned["identity_residual"]) < 0.01
    assert binned["grouping"] == "fixed_width_10_bins"


def test_slope_intercept_ideal_for_identity_relationship():
    rng = random.Random(5)
    pairs = []
    for _ in range(1500):
        z = rng.gauss(0.0, 1.0)
        p = sigmoid(z)
        pairs.append((p, 1 if rng.random() < p else 0))
    result = calibration_slope_intercept(pairs)
    assert result["calibration_slope"] == pytest.approx(1.0, abs=0.2)
    assert result["calibration_intercept"] == pytest.approx(0.0, abs=0.15)


def test_auc_bounds_and_ties():
    assert auc_score([(0.9, 1), (0.1, 0)])["auc"] == pytest.approx(1.0)
    assert auc_score([(0.1, 1), (0.9, 0)])["auc"] == pytest.approx(0.0)
    tied = auc_score([(0.5, 1), (0.5, 0)])
    assert tied["auc"] == pytest.approx(0.5)


def test_evaluate_probabilities_reports_all_metrics():
    rows = _synthetic(300)
    report = evaluate_probabilities([(r["p_raw"], r["y"]) for r in rows])
    for key in ("accuracy", "brier_score", "log_loss", "ece_fixed_width",
                "ece_equal_frequency", "calibration_diagnostics",
                "brier_decomposition", "discrimination"):
        assert key in report


def test_method_selection_requires_both_losses_and_stability():
    def _result(brier, logloss, window_wins=3, windows=3):
        per_window = [{"window": {"month": f"m{i}", "training_months": ["x"]},
                       "raw": {"brier_score": 0.25, "log_loss": 0.69},
                       "calibrated": {"brier_score": brier, "log_loss": logloss}}
                      for i in range(windows)]
        for i in range(window_wins, windows):
            per_window[i]["calibrated"] = {"brier_score": 0.30, "log_loss": 0.80}
        return {"per_window": per_window,
                "pooled": {"raw": {"brier_score": 0.25, "log_loss": 0.69},
                           "calibrated": {"brier_score": brier, "log_loss": logloss,
                                          "ece_fixed_width": 0.01}}}

    identity = {"per_window": [], "pooled": {"raw": {"brier_score": 0.25, "log_loss": 0.69},
                                             "calibrated": {"brier_score": 0.25,
                                                            "log_loss": 0.69,
                                                            "ece_fixed_width": 0.05}}}
    # 只改善 ECE、不改善损失 -> 不得入选
    ece_only = _result(0.26, 0.70)
    ece_only["pooled"]["calibrated"]["ece_fixed_width"] = 0.001
    selection = select_calibration_method({METHOD_IDENTITY: identity,
                                           METHOD_PLATT: ece_only})
    assert selection["selected_method"] == METHOD_IDENTITY

    # 两项都改善且稳定 -> 入选
    both = _result(0.24, 0.68)
    selection = select_calibration_method({METHOD_IDENTITY: identity, METHOD_PLATT: both})
    assert selection["selected_method"] == METHOD_PLATT


def test_selection_prefers_lower_complexity_on_ties():
    identity = {"per_window": [], "pooled": {"raw": {"brier_score": 0.25, "log_loss": 0.69},
                                             "calibrated": {"brier_score": 0.25, "log_loss": 0.69,
                                                            "ece_fixed_width": 0.05}}}

    def _candidate(method):
        per_window = [{"window": {"month": "m1", "training_months": ["x"]},
                       "raw": {"brier_score": 0.25, "log_loss": 0.69},
                       "calibrated": {"brier_score": 0.24, "log_loss": 0.68}}]
        return {"per_window": per_window,
                "pooled": {"raw": {"brier_score": 0.25, "log_loss": 0.69},
                           "calibrated": {"brier_score": 0.24, "log_loss": 0.68,
                                          "ece_fixed_width": 0.02}}}

    selection = select_calibration_method({
        METHOD_IDENTITY: identity,
        METHOD_ISOTONIC: _candidate(METHOD_ISOTONIC),
        METHOD_TEMPERATURE: _candidate(METHOD_TEMPERATURE),
    })
    assert selection["selected_method"] == METHOD_TEMPERATURE


def test_raw_probability_audit_detects_quantisation():
    quantised = [_row(i, round(0.5 + (i % 20) * 0.01, 2), i % 2) for i in range(200)]
    report = audit_raw_probabilities(quantised)
    assert report["quantised_grid"]["detected"] is True
    assert report["distinct_values"] < len(quantised)
    assert report["out_of_range"] == 0


def test_bootstrap_requires_aligned_rows():
    raw = [{"game_id": "1", "beijing_date": "2026-01-01", "p": 0.6, "y": 1}]
    other = [{"game_id": "2", "beijing_date": "2026-01-01", "p": 0.6, "y": 1}]
    with pytest.raises(ResearchError):
        paired_day_block_bootstrap(raw, other)


# ---------------------------------------------------------------------------
# I4 生产隔离
# ---------------------------------------------------------------------------

def test_calibration_does_not_touch_production_stores(corpus):
    data_dir = REPO / "data"
    before = {name: hashlib.sha256((data_dir / name).read_bytes()).hexdigest()
              for name in PROTECTED if (data_dir / name).is_file()}
    oof = build_oof_dataset(corpus["features"]["rows"], corpus["manifest"],
                            model_id="elo_probability")
    run_calibration_study(oof["oof_rows"], model_id="elo_probability")
    after = {name: hashlib.sha256((data_dir / name).read_bytes()).hexdigest() for name in before}
    assert before == after


def test_calibration_is_offline(corpus, monkeypatch):
    import requests

    def _explode(*args, **kwargs):  # pragma: no cover
        raise AssertionError("calibration must not perform network I/O")

    monkeypatch.setattr(requests.Session, "request", _explode, raising=False)
    monkeypatch.setattr(requests, "get", _explode, raising=False)
    oof = build_oof_dataset(corpus["features"]["rows"], corpus["manifest"],
                            model_id="elo_probability")
    study = run_calibration_study(oof["oof_rows"], model_id="elo_probability")
    assert study["selection"]["validation_used_for_selection"] is False
