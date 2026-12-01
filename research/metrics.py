"""研究评价指标接口（不训练、不调参、不排名）。

口径复用
--------
方向命中率、Brier、LogLoss、市场对照一律委托
``utils.nba_model_evaluation.evaluate_rows``，不另立一套公式。
本模块只补两件此前没有的东西：

1. 校准曲线（分箱）与期望校准误差；
2. 分差预测的 MAE / RMSE（**只在真的给了分差预测时才计算**）。

样本不足时明确标注统计限制，不给出「看起来更好」的结论。
"""
from __future__ import annotations

import math
from typing import Iterable

from research.errors import ResearchError
from utils.nba_model_evaluation import evaluate_rows as _evaluate_core

MIN_SAMPLE_FOR_REPORTING = 30


def calibration_curve(rows: Iterable[dict], *, bins: int = 10) -> dict:
    """按预测主胜概率分箱的校准曲线（等宽分箱，边界含左不含右，最后一箱含右端）。"""
    if bins <= 0:
        raise ResearchError("invalid_calibration_bins", detail=str(bins))
    rows = [r for r in rows if r.get("p_home") is not None and r.get("y") is not None]
    buckets = [[] for _ in range(bins)]
    for row in rows:
        p = float(row["p_home"])
        index = min(bins - 1, max(0, int(p * bins)))
        buckets[index].append(row)

    curve = []
    total = len(rows)
    ece = 0.0
    for index, bucket in enumerate(buckets):
        low, high = index / bins, (index + 1) / bins
        if bucket:
            mean_p = sum(float(r["p_home"]) for r in bucket) / len(bucket)
            observed = sum(int(r["y"]) for r in bucket) / len(bucket)
            curve.append({
                "bin_index": index,
                "bin_lower": round(low, 6),
                "bin_upper": round(high, 6),
                "sample_count": len(bucket),
                "mean_predicted_probability": round(mean_p, 6),
                "observed_home_win_rate": round(observed, 6),
                "calibration_gap": round(mean_p - observed, 6),
            })
            ece += abs(mean_p - observed) * len(bucket) / total if total else 0.0
        else:
            curve.append({
                "bin_index": index,
                "bin_lower": round(low, 6),
                "bin_upper": round(high, 6),
                "sample_count": 0,
                "mean_predicted_probability": None,
                "observed_home_win_rate": None,
                "calibration_gap": None,
            })
    return {
        "bins": bins,
        "sample_count": total,
        "expected_calibration_error": round(ece, 6) if total else None,
        "curve": curve,
        "note": "bins are equal-width on the predicted home-win probability; empty bins are reported as null",
    }


def margin_errors(rows: Iterable[dict]) -> dict:
    """分差预测误差；没有分差预测时返回不可用而不是 0。"""
    pairs = [(float(r["predicted_margin"]), float(r["actual_margin"]))
             for r in rows
             if r.get("predicted_margin") is not None and r.get("actual_margin") is not None]
    if not pairs:
        return {
            "available": False,
            "sample_count": 0,
            "margin_mae": None,
            "margin_rmse": None,
            "note": "no row carries a predicted margin; margin error is not fabricated",
        }
    n = len(pairs)
    mae = sum(abs(p - a) for p, a in pairs) / n
    rmse = math.sqrt(sum((p - a) ** 2 for p, a in pairs) / n)
    return {
        "available": True,
        "sample_count": n,
        "margin_mae": round(mae, 6),
        "margin_rmse": round(rmse, 6),
    }


def evaluate_predictions(rows: Iterable[dict], *, bins: int = 10) -> dict:
    """统一评价入口。``rows`` 需含 ``p_home`` / ``y``，可选 ``market_home`` / 分差。"""
    rows = list(rows)
    core = _evaluate_core(rows)
    calibration = calibration_curve(rows, bins=bins)
    margins = margin_errors(rows)
    sample = core.get("sample_count", 0)
    return {
        "metric_interface_version": "basketball-research-metrics-1",
        "sample_count": sample,
        "direction_accuracy": core.get("direction_accuracy"),
        "binary_brier_score": core.get("binary_brier_score"),
        "binary_log_loss": core.get("binary_log_loss"),
        "market_comparable_count": core.get("market_comparable_count"),
        "normalized_market_brier": core.get("normalized_market_brier"),
        "normalized_market_log_loss": core.get("normalized_market_log_loss"),
        "calibration": calibration,
        "margin_errors": margins,
        "statistical_limitation": (
            None if sample >= MIN_SAMPLE_FOR_REPORTING
            else f"sample_count={sample} < {MIN_SAMPLE_FOR_REPORTING}; treat metrics as indicative only"
        ),
        "baseline_comparison_allowed": core.get("market_comparable_count", 0) > 0,
        "note": "metrics are computed only on rows that carry both a prediction and a real label",
    }


def baseline_probabilities(kind: str, *, home_win_rate: float | None = None) -> float | None:
    """研究基线概率接口（不拟合、不调参）。

    - ``CONSTANT_HALF`` -> 0.5
    - ``HISTORICAL_HOME_RATE`` -> 调用方提供的**训练窗口内**主胜率
    - ``ELO`` -> 由特征行自带的 ``elo_home_win_probability`` 提供，不在此重复计算
    """
    if kind == "CONSTANT_HALF":
        return 0.5
    if kind == "HISTORICAL_HOME_RATE":
        if home_win_rate is None:
            raise ResearchError("home_win_rate_required_for_baseline")
        return float(home_win_rate)
    if kind == "ELO":
        return None
    raise ResearchError("unknown_baseline_kind", detail=kind)
