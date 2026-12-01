"""时间切分、指标接口与研究/生产隔离测试（Workstream F / I4）。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from research import cli
from research.availability import MODE_RETROSPECTIVE, AvailabilityPolicy
from research.errors import ResearchError
from research.features import build_feature_dataset
from research.metrics import (
    baseline_probabilities,
    calibration_curve,
    evaluate_predictions,
    margin_errors,
)
from research.splits import (
    EVAL_WINDOW_PREVIOUSLY_INSPECTED,
    ROLE_DEVELOPMENT,
    ROLE_EMBARGO,
    ROLE_EVALUATION,
    ROLE_VALIDATION,
    SCHEME_ROLLING,
    SplitPolicy,
    build_split_manifest,
)

REPO = Path(__file__).resolve().parents[1]
RESEARCH_SOURCES = sorted((REPO / "research").glob("*.py"))


def _game(gid, kickoff, home="BOS", away="NYK", hs=110, aws=100, season=2026):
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


def _two_season_rows():
    games = []
    for index in range(20):
        day = index + 2
        games.append(_game(f"h{index:02d}", f"2025-11-{day:02d}T00:00:00Z",
                           home="BOS" if index % 2 else "NYK",
                           away="NYK" if index % 2 else "LAL", season=2025))
    for index in range(6):
        day = index + 2
        games.append(_game(f"e{index:02d}", f"2026-11-{day:02d}T00:00:00Z",
                           home="LAL" if index % 2 else "BOS",
                           away="GSW" if index % 2 else "NYK", season=2026))
    return build_feature_dataset(games, availability_policy=AvailabilityPolicy(mode=MODE_RETROSPECTIVE))["rows"]


# ---------------------------------------------------------------------------
# 时间切分
# ---------------------------------------------------------------------------

def test_split_windows_are_chronological_and_disjoint():
    manifest = build_split_manifest(_two_season_rows(), policy=SplitPolicy(embargo_days=3))
    roles = {w["window_id"]: w["role"] for w in manifest["windows"]}
    assert roles["development"] == ROLE_DEVELOPMENT
    assert roles["embargo"] == ROLE_EMBARGO
    assert roles["validation"] == ROLE_VALIDATION
    assert roles["temporal_evaluation"] == ROLE_EVALUATION
    assert manifest["constraints"]["window_overlap_rows"] == []
    assert manifest["constraints"]["strictly_chronological"] is True
    assert manifest["constraints"]["random_shuffle"] is False
    assert manifest["window_order"][0] == "development"
    assert manifest["window_order"][-1] == "temporal_evaluation"


def test_split_marks_evaluation_window_as_previously_inspected():
    manifest = build_split_manifest(_two_season_rows())
    assert manifest["temporal_evaluation_window_classification"] == EVAL_WINDOW_PREVIOUSLY_INSPECTED
    assert manifest["untouched_holdout_available"] is False
    assert "untouched holdout" in manifest["untouched_holdout_note"]
    assert manifest["formal_model_backtest_executed"] is False
    assert manifest["model_tuning_executed"] is False


def test_split_embargo_band_excludes_rows_from_both_sides():
    rows = _two_season_rows()
    manifest = build_split_manifest(rows, policy=SplitPolicy(embargo_days=5))
    total = sum(w["row_count"] for w in manifest["windows"])
    assert total == len(rows)
    embargo = [w for w in manifest["windows"] if w["role"] == ROLE_EMBARGO][0]
    assert embargo["row_count"] >= 1


def test_split_manifest_is_deterministic():
    rows = _two_season_rows()
    first = build_split_manifest(rows)
    second = build_split_manifest(list(reversed(rows)))
    assert first["split_manifest_digest"] == second["split_manifest_digest"]


def test_split_policy_validation():
    with pytest.raises(ResearchError):
        SplitPolicy(dev_fraction=1.5)
    with pytest.raises(ResearchError):
        SplitPolicy(embargo_days=-1)
    with pytest.raises(ResearchError) as exc:
        SplitPolicy(scheme=SCHEME_ROLLING)
    assert exc.value.reason == "rolling_scheme_requires_window_days"


def test_split_requires_history_season():
    rows = [r for r in _two_season_rows() if r["game"]["season"] == 2026]
    with pytest.raises(ResearchError) as exc:
        build_split_manifest(rows)
    assert exc.value.reason == "no_history_season_rows"


# ---------------------------------------------------------------------------
# 指标接口
# ---------------------------------------------------------------------------

def test_evaluate_predictions_reuses_core_metrics():
    rows = [{"p_home": 0.7, "y": 1}, {"p_home": 0.3, "y": 0},
            {"p_home": 0.6, "y": 1}, {"p_home": 0.4, "y": 1}]
    result = evaluate_predictions(rows)
    assert result["sample_count"] == 4
    assert result["direction_accuracy"] == 0.75
    assert result["binary_brier_score"] is not None
    assert result["calibration"]["sample_count"] == 4
    assert result["statistical_limitation"] is not None


def test_margin_errors_not_fabricated():
    rows = [{"p_home": 0.7, "y": 1}]
    assert margin_errors(rows)["available"] is False
    with_margin = [{"p_home": 0.7, "y": 1, "predicted_margin": 5.0, "actual_margin": 8.0}]
    result = margin_errors(with_margin)
    assert result["available"] is True
    assert result["margin_mae"] == pytest.approx(3.0)
    assert result["margin_rmse"] == pytest.approx(3.0)


def test_calibration_curve_bins_and_ece():
    rows = [{"p_home": 0.05, "y": 0}, {"p_home": 0.95, "y": 1}]
    curve = calibration_curve(rows, bins=10)
    assert len(curve["curve"]) == 10
    assert curve["curve"][0]["sample_count"] == 1
    assert curve["curve"][-1]["sample_count"] == 1
    assert curve["expected_calibration_error"] == pytest.approx(0.05, abs=1e-6)


def test_baseline_probability_interface():
    assert baseline_probabilities("CONSTANT_HALF") == 0.5
    assert baseline_probabilities("HISTORICAL_HOME_RATE", home_win_rate=0.55) == 0.55
    assert baseline_probabilities("ELO") is None
    with pytest.raises(ResearchError):
        baseline_probabilities("HISTORICAL_HOME_RATE")
    with pytest.raises(ResearchError):
        baseline_probabilities("NOPE")


# ---------------------------------------------------------------------------
# 隔离：输出路径、网络、生产存储
# ---------------------------------------------------------------------------

def test_output_path_guard_rejects_escape(tmp_path):
    root = tmp_path / "research-root"
    root.mkdir()
    with pytest.raises(ResearchError) as exc:
        cli.guard_output_path(tmp_path / "outside", root=root)
    assert exc.value.reason == "output_path_outside_research_root"


def test_output_path_guard_rejects_production_data():
    with pytest.raises(ResearchError) as exc:
        cli.guard_output_path(REPO / "data" / "anything", root=REPO)
    assert exc.value.reason == "output_path_targets_production_data"


def test_output_path_guard_accepts_nested_research_dir(tmp_path):
    root = tmp_path / "root"
    resolved = cli.guard_output_path(root / "a" / "b", root=root)
    assert resolved == (root / "a" / "b").resolve()


def test_research_sources_do_not_import_http_clients():
    forbidden = ("requests.", "urllib.request", "httpx.", "socket.")
    for source in RESEARCH_SOURCES:
        text = source.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in text, f"{source.name} references {token}"


def test_build_cli_is_offline_and_writes_only_under_out(tmp_path, monkeypatch,
                                                        make_nba_game, certified_pair):
    import requests

    def _explode(*args, **kwargs):   # pragma: no cover - 一旦被调用即失败
        raise AssertionError("research build must not perform network I/O")

    monkeypatch.setattr(requests.Session, "request", _explode, raising=False)
    monkeypatch.setattr(requests, "get", _explode, raising=False)

    p2025 = certified_pair(
        [make_nba_game("6001", kickoff="2025-11-02T00:00:00.000Z", season=2025),
         make_nba_game("6002", home="LAL", away="GSW",
                       kickoff="2025-11-04T00:00:00.000Z", season=2025)],
        season=2025, name="s2025")
    p2026 = certified_pair(
        [make_nba_game("7001", kickoff="2026-11-02T00:00:00.000Z"),
         make_nba_game("7002", home="LAL", away="GSW", kickoff="2026-11-04T00:00:00.000Z")],
        season=2026, name="s2026")

    out_root = tmp_path / "root"
    out = out_root / "research"
    code = cli.main([
        "build",
        "--dataset", str(p2025[0]), "--certification", str(p2025[1]),
        "--dataset", str(p2026[0]), "--certification", str(p2026[1]),
        "--out", str(out), "--out-root", str(out_root), "--repeat", "2",
    ])
    assert code == 0
    written = sorted(p.name for p in out.iterdir())
    assert "features.json" in written and "build-summary.json" in written
    summary = json.loads((out / "build-summary.json").read_text(encoding="utf-8"))
    assert summary["sports_data_network_requests"] == 0
    assert summary["production_store_write"] is False
    assert summary["determinism"]["repeat_identical"] is True
    # 输出目录之外不应产生任何研究产物
    assert sorted(p.name for p in tmp_path.iterdir() if p.is_dir()) == ["root"]


def test_build_cli_blocks_unsafe_output(tmp_path, make_nba_game, certified_pair):
    games = [make_nba_game("7001")]
    dataset_path, cert_path = certified_pair(games)
    code = cli.main([
        "build", "--dataset", str(dataset_path), "--certification", str(cert_path),
        "--out", str(REPO / "data" / "research"), "--out-root", str(REPO),
    ])
    assert code == 2
    assert not (REPO / "data" / "research").exists()


def test_protected_stores_untouched_by_build(tmp_path, make_nba_game, certified_pair):
    data_dir = REPO / "data"
    protected = ["calibrated.json", "daily_matches.json", "evaluation_rows.json",
                 "odds_snapshots.json", "prediction_snapshots.json", "settlements.json",
                 "team_strength.json"]
    before = {name: hashlib.sha256((data_dir / name).read_bytes()).hexdigest()
              for name in protected if (data_dir / name).is_file()}

    p2025 = certified_pair(
        [make_nba_game("6001", kickoff="2025-11-02T00:00:00.000Z", season=2025),
         make_nba_game("6002", home="LAL", away="GSW",
                       kickoff="2025-11-04T00:00:00.000Z", season=2025)],
        season=2025, name="s2025")
    p2026 = certified_pair(
        [make_nba_game("7001", kickoff="2026-11-02T00:00:00.000Z"),
         make_nba_game("7002", home="LAL", away="GSW", kickoff="2026-11-04T00:00:00.000Z")],
        season=2026, name="s2026")
    out_root = tmp_path / "root"
    assert cli.main(["build",
                     "--dataset", str(p2025[0]), "--certification", str(p2025[1]),
                     "--dataset", str(p2026[0]), "--certification", str(p2026[1]),
                     "--out", str(out_root / "r"), "--out-root", str(out_root)]) == 0

    after = {name: hashlib.sha256((data_dir / name).read_bytes()).hexdigest()
             for name in before}
    assert before == after
