"""滚动回测（Walk-Forward Backtesting）引擎。

协议要点
--------
1. **冻结切分**：直接复现 Phase 8-A 的 development / embargo / validation /
   temporal_evaluation，并逐窗口核对 `provider_game_ids_digest`。
   切分不复现即 fail closed，绝不为了结果好看而调整。
2. **训练标签可用性**：训练样本的准入条件是
   ``result_available_at < training_cutoff``，而不是 ``scheduled_start_utc < cutoff``。
   只用开赛时间判断会让「还没打完的比赛」进入训练集。
3. **验证隔离**：validation 行永不参与拟合、标准化、特征筛选或超参数搜索。
4. **temporal_evaluation 保护**：296 场不参与任何训练、筛选或选择，
   只在市场对照里作为受控子集出现，并显式标注为已观察窗口。
5. **样本一致性**：所有概率模型在同一 cohort 上比较；覆盖率与共同 cohort 分开报告。
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass
from datetime import timedelta
from typing import Iterable, Sequence

from research import (
    AVAILABILITY_POLICY_VERSION,
    FEATURE_POLICY_VERSION,
    RESEARCH_SCHEMA_VERSION,
    canonical_digest,
)
from research.availability import (
    MODE_RETROSPECTIVE,
    AvailabilityPolicy,
    parse_aware,
)
from research.errors import ResearchError
from research.features import build_feature_dataset
from research.metrics import evaluate_predictions
from research.models import (
    MARGIN_MODELS,
    MODEL_SPECS,
    PROBABILITY_MODELS,
    fit_logistic,
    fit_ridge,
    historical_home_rate,
    predict_margin,
    predict_probability,
    production_margin_1,
    probability_quantisation_report,
)
from research.splits import ROLE_DEVELOPMENT, ROLE_EMBARGO, ROLE_EVALUATION, ROLE_VALIDATION

WINDOW_DEVELOPMENT = "development"
WINDOW_EMBARGO = "embargo"
WINDOW_VALIDATION = "validation"
WINDOW_TEMPORAL = "temporal_evaluation"

DEFAULT_DEV_FRACTION = 0.70
DEFAULT_EMBARGO_DAYS = 7
MIN_TRAIN_ROWS = 200
MIN_VALIDATION_ROWS = 100
DEFAULT_LAMBDA_GRID = (0.1, 1.0, 10.0)
BOOTSTRAP_ITERATIONS = 2000
BOOTSTRAP_SEED = 20261201

STATUS_OK = "OK"
STATUS_MISSING_FEATURES = "MISSING_REQUIRED_FEATURES"
STATUS_NOT_APPLICABLE = "NOT_APPLICABLE"


# ---------------------------------------------------------------------------
# 冻结切分复现
# ---------------------------------------------------------------------------

def _kickoff(row: dict):
    return parse_aware(row["temporal"]["feature_as_of"])


def assign_windows(rows: Sequence[dict], manifest: dict, *,
                   dev_fraction: float = DEFAULT_DEV_FRACTION,
                   embargo_days: int = DEFAULT_EMBARGO_DAYS) -> dict[str, list[dict]]:
    """复现 Phase 8-A 的窗口成员，并逐窗口核对摘要。"""
    ordered = sorted(rows, key=lambda r: (_kickoff(r), r["game"]["provider_game_id"]))
    evaluation_season = manifest["evaluation_season"]
    history = [r for r in ordered if r["game"]["season"] < evaluation_season]
    evaluation = [r for r in ordered if r["game"]["season"] == evaluation_season]
    if not history:
        raise ResearchError("no_history_rows")

    split_index = int(round(len(history) * dev_fraction))
    split_index = max(1, min(split_index, len(history) - 1))
    development = history[:split_index]
    tail = history[split_index:]
    embargo_cutoff = _kickoff(development[-1]) + timedelta(days=embargo_days)
    embargo = [r for r in tail if _kickoff(r) < embargo_cutoff]
    validation = [r for r in tail if _kickoff(r) >= embargo_cutoff]

    windows = {
        WINDOW_DEVELOPMENT: development,
        WINDOW_EMBARGO: embargo,
        WINDOW_VALIDATION: validation,
        WINDOW_TEMPORAL: evaluation,
    }
    stored = {w["window_id"]: w for w in manifest["windows"]}
    for window_id, group in windows.items():
        record = stored.get(window_id)
        if record is None:
            raise ResearchError("manifest_window_missing", detail=window_id)
        ids = sorted(r["game"]["provider_game_id"] for r in group)
        if len(group) != record["row_count"]:
            raise ResearchError("window_row_count_mismatch",
                                detail=f"{window_id}: {len(group)} != {record['row_count']}")
        if canonical_digest(ids) != record["provider_game_ids_digest"]:
            raise ResearchError("window_membership_mismatch", detail=window_id)
    return windows


# ---------------------------------------------------------------------------
# Fold 构造
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class FoldSpec:
    fold_id: str
    train_months: tuple[str, ...]
    validation_month: str
    train_rows: int
    validation_rows: int
    train_start_utc: str
    train_end_utc: str
    validation_start_utc: str
    validation_end_utc: str

    def as_dict(self) -> dict:
        return {
            "fold_id": self.fold_id,
            "train_months": list(self.train_months),
            "validation_month": self.validation_month,
            "train_rows": self.train_rows,
            "validation_rows": self.validation_rows,
            "train_start_utc": self.train_start_utc,
            "train_end_utc": self.train_end_utc,
            "validation_start_utc": self.validation_start_utc,
            "validation_end_utc": self.validation_end_utc,
        }


def build_folds(development: Sequence[dict], *, min_train_rows: int = MIN_TRAIN_ROWS,
                min_validation_rows: int = MIN_VALIDATION_ROWS) -> list[FoldSpec]:
    """按北京日历月分块、扩张训练窗。

    fold 数量由真实日期分布决定，不预设固定值：只有训练样本与验证样本都达到
    最小规模时，该月才成为一个验证块。
    """
    by_month: dict[str, list[dict]] = {}
    for row in development:
        month = str(row["game"]["beijing_date"])[:7]
        by_month.setdefault(month, []).append(row)
    months = sorted(by_month)
    if len(months) < 2:
        raise ResearchError("insufficient_months_for_folds")

    folds: list[FoldSpec] = []
    for index in range(1, len(months)):
        train_months = months[:index]
        validation_month = months[index]
        train_rows = [r for m in train_months for r in by_month[m]]
        validation_rows = by_month[validation_month]
        if len(train_rows) < min_train_rows or len(validation_rows) < min_validation_rows:
            continue
        folds.append(FoldSpec(
            fold_id=f"fold-{len(folds) + 1}",
            train_months=tuple(train_months),
            validation_month=validation_month,
            train_rows=len(train_rows),
            validation_rows=len(validation_rows),
            train_start_utc=min(_kickoff(r) for r in train_rows).isoformat(),
            train_end_utc=max(_kickoff(r) for r in train_rows).isoformat(),
            validation_start_utc=min(_kickoff(r) for r in validation_rows).isoformat(),
            validation_end_utc=max(_kickoff(r) for r in validation_rows).isoformat(),
        ))
    if not folds:
        raise ResearchError("no_eligible_fold")
    return folds


def select_fold_rows(development: Sequence[dict], fold: FoldSpec) -> tuple[list[dict], list[dict]]:
    train = [r for r in development if str(r["game"]["beijing_date"])[:7] in fold.train_months]
    validation = [r for r in development
                  if str(r["game"]["beijing_date"])[:7] == fold.validation_month]
    return train, validation


# ---------------------------------------------------------------------------
# 训练标签可用性
# ---------------------------------------------------------------------------

def eligible_training_rows(candidates: Iterable[dict], cutoff) -> tuple[list[dict], list[dict]]:
    """按 ``result_available_at < cutoff`` 划分可用 / 未可用训练样本。"""
    usable, blocked = [], []
    for row in candidates:
        available = parse_aware(row["temporal"]["result_available_at"])
        if available is None:
            blocked.append(row)
        elif available < cutoff:
            usable.append(row)
        else:
            blocked.append(row)
    return usable, blocked


# ---------------------------------------------------------------------------
# 预测记录
# ---------------------------------------------------------------------------

def _feature_digest(row: dict) -> str:
    return canonical_digest(row["features"])


def _base_record(row: dict, *, model_id: str, model_version: str, policy: AvailabilityPolicy,
                 training_cutoff, training_digest: str | None, scope: str) -> dict:
    return {
        "game_id": row["game"]["provider_game_id"],
        "season": row["game"]["season"],
        "beijing_date": row["game"]["beijing_date"],
        "feature_as_of": row["temporal"]["feature_as_of"],
        "availability_policy_version": policy.policy_version,
        "availability_mode": policy.mode,
        "result_available_at_policy": row["temporal"]["availability_basis"],
        "feature_digest": _feature_digest(row),
        "model_id": model_id,
        "model_version": model_version,
        "evaluation_scope": scope,
        "training_cutoff": training_cutoff.isoformat() if training_cutoff else None,
        "training_data_digest": training_digest,
        "predicted_home_win_probability": None,
        "predicted_home_margin": None,
        "actual_home_win": row["labels"]["home_win"],
        "actual_home_margin": row["labels"]["home_margin"],
        "prediction_status": STATUS_OK,
    }


def _predict_all(rows: Sequence[dict], *, model_ids: Sequence[str], fitted: dict,
                 training_cutoff, training_digest: str | None,
                 policy: AvailabilityPolicy, scope: str) -> list[dict]:
    records: list[dict] = []
    home_rate = None
    if "historical_home_rate" in model_ids and training_digest is not None:
        home_rate = fitted.get("historical_home_rate")
    for row in rows:
        for model_id in model_ids:
            spec = MODEL_SPECS[model_id]
            record = _base_record(row, model_id=model_id, model_version=spec.model_version,
                                  policy=policy, training_cutoff=training_cutoff,
                                  training_digest=training_digest, scope=scope)
            if model_id == "constant_half":
                record["predicted_home_win_probability"] = 0.5
            elif model_id == "historical_home_rate":
                if home_rate is None:
                    record["prediction_status"] = STATUS_NOT_APPLICABLE
                else:
                    record["predicted_home_win_probability"] = round(home_rate, 10)
            elif model_id == "elo_probability":
                value = row["features"].get("elo_home_win_probability")
                if value is None:
                    record["prediction_status"] = STATUS_MISSING_FEATURES
                else:
                    record["predicted_home_win_probability"] = float(value)
            elif model_id == "production_margin_1":
                result = production_margin_1(row)
                if result is None:
                    record["prediction_status"] = STATUS_MISSING_FEATURES
                else:
                    record["predicted_home_win_probability"] = result["p_home"]
                    record["predicted_home_margin"] = result["margin"]
                    record["production_probability_percent"] = result["p_home_percent"]
            elif model_id in ("logistic_elo_form", "ridge_margin"):
                model = fitted.get(model_id)
                if model is None:
                    record["prediction_status"] = STATUS_NOT_APPLICABLE
                elif model_id == "logistic_elo_form":
                    record["predicted_home_win_probability"] = round(predict_probability(model, row), 10)
                else:
                    record["predicted_home_margin"] = round(predict_margin(model, row), 6)
            else:  # pragma: no cover - registry guard
                raise ResearchError("unknown_model_id", detail=model_id)
            records.append(record)
    return records


def _prob_rows(records: Iterable[dict]) -> list[dict]:
    return [{"p_home": r["predicted_home_win_probability"], "y": r["actual_home_win"],
             "provider_game_id": r["game_id"], "beijing_date": r["beijing_date"],
             "predicted_margin": r["predicted_home_margin"],
             "actual_margin": r["actual_home_margin"]}
            for r in records
            if r["prediction_status"] == STATUS_OK
            and r["predicted_home_win_probability"] is not None]


# ---------------------------------------------------------------------------
# 超参数选择（只在 development 内部）
# ---------------------------------------------------------------------------

def select_regularization(folds: Sequence[FoldSpec], development: Sequence[dict], *,
                          grid: Sequence[float] = DEFAULT_LAMBDA_GRID) -> dict:
    """用 development 内部 folds 的验证块选择正则化强度。validation 不参与。"""
    table = []
    for lam in grid:
        logistic_losses, ridge_maes = [], []
        for fold in folds:
            train_rows, validation_rows = select_fold_rows(development, fold)
            cutoff = parse_aware(fold.validation_start_utc)
            usable, _blocked = eligible_training_rows(train_rows, cutoff)
            if not usable:
                continue
            logistic = fit_logistic(usable, regularization=lam)
            probs = [predict_probability(logistic, r) for r in validation_rows]
            logistic_losses.append(_mean_log_loss(probs, [r["labels"]["home_win"] for r in validation_rows]))
            ridge = fit_ridge(usable, regularization=lam)
            margins = [predict_margin(ridge, r) for r in validation_rows]
            ridge_maes.append(_mean_abs(margins, [r["labels"]["home_margin"] for r in validation_rows]))
        table.append({
            "regularization": lam,
            "mean_inner_log_loss": round(sum(logistic_losses) / len(logistic_losses), 6) if logistic_losses else None,
            "mean_inner_margin_mae": round(sum(ridge_maes) / len(ridge_maes), 6) if ridge_maes else None,
            "folds_used": len(logistic_losses),
        })
    usable_rows = [row for row in table if row["mean_inner_log_loss"] is not None]
    if not usable_rows:
        raise ResearchError("regularization_selection_failed")
    best_logistic = min(usable_rows, key=lambda r: (r["mean_inner_log_loss"], r["regularization"]))
    best_ridge = min([r for r in table if r["mean_inner_margin_mae"] is not None],
                     key=lambda r: (r["mean_inner_margin_mae"], r["regularization"]))
    return {
        "grid": list(grid),
        "table": table,
        "selected_for_logistic": best_logistic["regularization"],
        "selected_for_ridge": best_ridge["regularization"],
        "selection_scope": "development folds only (validation window never used)",
        "criterion": "mean inner-fold log loss (logistic) / mean inner-fold margin MAE (ridge)",
    }


def _mean_log_loss(probs: Sequence[float], labels: Sequence[int]) -> float:
    total = 0.0
    for p, y in zip(probs, labels):
        clipped = max(1e-15, min(1 - 1e-15, float(p)))
        total += -(y * math.log(clipped) + (1 - y) * math.log(1 - clipped))
    return total / len(probs) if probs else float("nan")


def _mean_abs(values: Sequence[float], targets: Sequence[float]) -> float:
    return sum(abs(v - t) for v, t in zip(values, targets)) / len(values) if values else float("nan")


# ---------------------------------------------------------------------------
# 不确定性（按比赛日分块自助法）
# ---------------------------------------------------------------------------

def day_block_bootstrap(records_by_model: dict[str, list[dict]], *,
                        reference: str = "elo_probability",
                        iterations: int = BOOTSTRAP_ITERATIONS,
                        seed: int = BOOTSTRAP_SEED) -> dict:
    """按北京比赛日整块重采样，避免把同日相关比赛当独立样本。"""
    days = sorted({r["beijing_date"] for rows in records_by_model.values() for r in rows})
    if not days:
        return {"iterations": 0, "note": "no rows"}
    index = {model: {} for model in records_by_model}
    for model, rows in records_by_model.items():
        for row in rows:
            index[model].setdefault(row["beijing_date"], []).append(row)

    rng = random.Random(seed)
    acc_samples: dict[str, list[float]] = {m: [] for m in records_by_model}
    brier_samples: dict[str, list[float]] = {m: [] for m in records_by_model}
    logloss_samples: dict[str, list[float]] = {m: [] for m in records_by_model}
    reference_available = reference in records_by_model
    other_models = [m for m in records_by_model if m != reference]
    paired_brier: dict[str, list[float]] = {m: [] for m in other_models}
    paired_logloss: dict[str, list[float]] = {m: [] for m in other_models}

    for _ in range(iterations):
        draw = [days[rng.randrange(len(days))] for _ in range(len(days))]
        totals = {m: {"n": 0, "hit": 0, "brier": 0.0, "ll": 0.0} for m in records_by_model}
        ref = {"n": 0, "brier": 0.0, "ll": 0.0}
        for day in draw:
            for model, rows in index.items():
                for row in rows.get(day, ()):  # type: ignore[arg-type]
                    p = row["predicted_home_win_probability"]
                    y = row["actual_home_win"]
                    clipped = max(1e-15, min(1 - 1e-15, p))
                    bucket = totals[model]
                    bucket["n"] += 1
                    bucket["hit"] += int((p > 0.5) == (y == 1))
                    bucket["brier"] += (p - y) ** 2
                    bucket["ll"] += -(y * math.log(clipped) + (1 - y) * math.log(1 - clipped))
                    if model == reference:
                        ref["n"] += 1
                        ref["brier"] += (p - y) ** 2
                        ref["ll"] += -(y * math.log(clipped) + (1 - y) * math.log(1 - clipped))
        for model, bucket in totals.items():
            if not bucket["n"]:
                continue
            acc_samples[model].append(bucket["hit"] / bucket["n"])
            brier_samples[model].append(bucket["brier"] / bucket["n"])
            logloss_samples[model].append(bucket["ll"] / bucket["n"])
        if reference_available and ref["n"]:
            for model in other_models:
                bucket = totals.get(model)
                if not bucket or not bucket["n"]:
                    continue
                paired_brier[model].append(bucket["brier"] / bucket["n"] - ref["brier"] / ref["n"])
                paired_logloss[model].append(bucket["ll"] / bucket["n"] - ref["ll"] / ref["n"])

    def _ci(values: list[float]) -> list[float] | None:
        if not values:
            return None
        ordered = sorted(values)
        return [round(ordered[int(0.025 * len(ordered))], 4),
                round(ordered[min(len(ordered) - 1, int(0.975 * len(ordered)))], 4)]

    return {
        "iterations": iterations,
        "seed": seed,
        "resampling_unit": "beijing_date_block",
        "distinct_day_blocks": len(days),
        "accuracy_ci95": {m: _ci(v) for m, v in acc_samples.items()},
        "brier_ci95": {m: _ci(v) for m, v in brier_samples.items()},
        "log_loss_ci95": {m: _ci(v) for m, v in logloss_samples.items()},
        "paired_vs_reference": {
            "reference_model": reference,
            "per_model": {
                model: {
                    "brier_difference_ci95": _ci(paired_brier[model]),
                    "log_loss_difference_ci95": _ci(paired_logloss[model]),
                }
                for model in other_models
            },
            "sign_convention": ("model minus reference; negative means the model scores better, "
                                "positive means it scores worse than the reference"),
            "note": "each model is paired against the reference on the same resampled day blocks",
        },
        "note": ("day-block resampling keeps same-day correlation inside a block; it does not make "
                 "the estimate independent of team-level correlation"),
    }


# ---------------------------------------------------------------------------
# 分组分析
# ---------------------------------------------------------------------------

def grouped_analysis(records: Sequence[dict], rows_by_id: dict[str, dict],
                     *, model_id: str) -> dict:
    """按实力差距、样本量、背靠背、冷启动等维度分组，并标注最小样本限制。

    只对**一个**模型分组，避免把多个模型的预测混进同一个桶而重复计数。
    """
    records = [r for r in records if r["model_id"] == model_id]
    groups: dict[str, dict[str, list[dict]]] = {
        "elo_gap_bucket": {},
        "history_sample_bucket": {},
        "back_to_back": {},
        "cold_start": {},
        "season_phase": {},
    }
    for record in records:
        row = rows_by_id.get(record["game_id"])
        if row is None:
            continue
        gap = abs(float(row["features"]["elo_diff"]))
        bucket = ("GAP_0_50" if gap < 50 else "GAP_50_100" if gap < 100
                  else "GAP_100_200" if gap < 200 else "GAP_200_PLUS")
        groups["elo_gap_bucket"].setdefault(bucket, []).append(record)

        sample = int(row["features"]["min_history_sample_count"])
        bucket = ("SAMPLE_0" if sample == 0 else "SAMPLE_1_9" if sample < 10
                  else "SAMPLE_10_29" if sample < 30 else "SAMPLE_30_PLUS")
        groups["history_sample_bucket"].setdefault(bucket, []).append(record)

        b2b = int(row["features"]["home_back_to_back"]) or int(row["features"]["away_back_to_back"])
        groups["back_to_back"].setdefault("HAS_B2B" if b2b else "NO_B2B", []).append(record)

        cold = "COLD_START" if row["quality"]["cold_start"] else "WARM"
        groups["cold_start"].setdefault(cold, []).append(record)

        month = str(record["beijing_date"])[:7]
        groups["season_phase"].setdefault(month, []).append(record)

    summary = {}
    for dimension, buckets in groups.items():
        summary[dimension] = {
            name: {"rows": len(items), **{k: v for k, v in evaluate_predictions(
                [{"p_home": r["predicted_home_win_probability"], "y": r["actual_home_win"]}
                 for r in items]).items()
                if k in ("direction_accuracy", "binary_brier_score", "binary_log_loss")},
                "sample_sufficient": len(items) >= 30}
            for name, items in sorted(buckets.items())
        }
    return {
        "model_id": model_id,
        "dimensions": summary,
        "minimum_group_size_for_conclusions": 30,
        "note": "groups below 30 rows are reported for completeness and must not drive conclusions",
    }


# ---------------------------------------------------------------------------
# 市场对照
# ---------------------------------------------------------------------------

def market_comparison(feature_rows: Sequence[dict], odds_store: str, *,
                      records: Sequence[dict]) -> dict:
    from research.market_readiness import STATUS_VERIFIED, audit_market_mapping

    audit = audit_market_mapping(feature_rows, odds_store_path=odds_store)
    verified = [m for m in audit["mappings"] if m["status"] == STATUS_VERIFIED]
    market_by_game: dict[str, dict] = {}
    for mapping in verified:
        game_id = mapping["provider_game_id"]
        if game_id is None:
            continue
        # 同场多快照：取捕获时刻最晚的一条（离赛前最近），规则显式且可复现
        current = market_by_game.get(game_id)
        if current is None or str(mapping["captured_at"]) > str(current["captured_at"]):
            market_by_game[game_id] = mapping

    odds_payload = _load_odds(odds_store)
    rows_by_game = {row["game"]["provider_game_id"]: row for row in feature_rows}
    cohort = []
    for game_id, mapping in sorted(market_by_game.items()):
        snapshot = odds_payload.get(mapping["snapshot_id"])
        if snapshot is None:
            continue
        implied = _implied_probabilities(snapshot.get("odds") or {})
        if implied is None:
            continue
        row = rows_by_game.get(game_id)
        if row is None:
            continue
        cohort.append({
            "game_id": game_id,
            "beijing_date": row["game"]["beijing_date"],
            "market_home": implied,
            "actual_home_win": row["labels"]["home_win"],
            "captured_at": mapping["captured_at"],
            "snapshot_id": mapping["snapshot_id"],
        })

    by_game_records: dict[str, dict] = {}
    for record in records:
        if record["prediction_status"] == STATUS_OK and record["predicted_home_win_probability"] is not None:
            by_game_records.setdefault(record["game_id"], {})[record["model_id"]] = record

    model_ids = sorted({mid for mapping in by_game_records.values() for mid in mapping})
    per_model = {}
    for model_id in model_ids:
        subset = [(c, by_game_records[c["game_id"]][model_id]) for c in cohort
                  if model_id in by_game_records.get(c["game_id"], {})]
        if not subset:
            per_model[model_id] = {"sample_count": 0}
            continue
        market_rows = [{"p_home": c["market_home"], "y": c["actual_home_win"]} for c, _ in subset]
        model_rows = [{"p_home": r["predicted_home_win_probability"], "y": r["actual_home_win"]}
                      for _, r in subset]
        market_metrics = evaluate_predictions(market_rows)
        model_metrics = evaluate_predictions(model_rows)
        gaps = [r["predicted_home_win_probability"] - c["market_home"] for c, r in subset]
        per_model[model_id] = {
            "sample_count": len(subset),
            "market_direction_accuracy": market_metrics["direction_accuracy"],
            "market_brier": market_metrics["binary_brier_score"],
            "market_log_loss": market_metrics["binary_log_loss"],
            "model_direction_accuracy": model_metrics["direction_accuracy"],
            "model_brier": model_metrics["binary_brier_score"],
            "model_log_loss": model_metrics["binary_log_loss"],
            "mean_model_minus_market": round(sum(gaps) / len(gaps), 6),
            "mean_absolute_model_minus_market": round(sum(abs(g) for g in gaps) / len(gaps), 6),
        }

    seasons = sorted({rows_by_game[c["game_id"]]["game"]["season"] for c in cohort})
    return {
        "snapshot_count": audit["snapshot_count"],
        "distinct_match_id_count": audit["distinct_match_id_count"],
        "status_counts": audit["status_counts"],
        "verified_snapshots": audit["verified_prematch_snapshot_count"],
        "verified_distinct_games": audit["verified_prematch_distinct_games"],
        "market_cohort_games": len(cohort),
        "market_cohort_seasons": seasons,
        "snapshot_selection_rule": "latest captured_at per game among VERIFIED_MAPPING",
        "cohort_note": (
            "the verified market subset lies inside the previously inspected 2026-27 window; it is "
            "reported as a descriptive market reference and is never used for model selection"
        ),
        "per_model": per_model,
        "roi_or_profitability_computed": False,
        "provider_game_id_binding_present": False,
        "covers_all_research_games": False,
        "production_store_write": False,
    }


def _load_odds(path: str) -> dict:
    import json
    from pathlib import Path

    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    return payload.get("snapshots") or {}


def _implied_probabilities(odds: dict) -> float | None:
    try:
        home = float(odds["home_win"])
        away = float(odds["away_win"])
    except (KeyError, TypeError, ValueError):
        return None
    if home <= 1.0 or away <= 1.0:
        return None
    ih, ia = 1.0 / home, 1.0 / away
    total = ih + ia
    if total <= 0:
        return None
    return ih / total


# ---------------------------------------------------------------------------
# 可用性敏感性
# ---------------------------------------------------------------------------

def availability_sensitivity(games: Sequence[dict], *, baseline_rows: Sequence[dict],
                             baseline_policy: AvailabilityPolicy,
                             variants: Sequence[AvailabilityPolicy],
                             model_ids: Sequence[str], fitted: dict,
                             validation_rows: Sequence[dict], training_cutoff) -> dict:
    """比较不同时间可用性假设下的特征、样本与预测变化。

    不修改任何既有研究数据：每个变体都在内存中重新生成特征。
    """
    baseline_by_id = {r["game"]["provider_game_id"]: r for r in baseline_rows}
    results = []
    for variant in variants:
        dataset = build_feature_dataset(games, availability_policy=variant)
        rows_by_id = {r["game"]["provider_game_id"]: r for r in dataset["rows"]}
        changed_features = 0
        changed_rows = 0
        for gid, row in rows_by_id.items():
            base = baseline_by_id.get(gid)
            if base is None:
                continue
            if row["features"] != base["features"]:
                changed_rows += 1
                changed_features += sum(1 for k in row["features"]
                                        if row["features"][k] != base["features"].get(k))
        validation_changed = sum(1 for r in validation_rows
                                 if rows_by_id.get(r["game"]["provider_game_id"], {}).get("features")
                                 != baseline_by_id[r["game"]["provider_game_id"]]["features"])
        metrics = {}
        for model_id in model_ids:
            if model_id not in ("elo_probability", "logistic_elo_form"):
                continue
            subset = [rows_by_id[r["game"]["provider_game_id"]] for r in validation_rows
                      if r["game"]["provider_game_id"] in rows_by_id]
            if model_id == "elo_probability":
                preds = [r["features"].get("elo_home_win_probability") for r in subset]
            else:
                model = fitted.get("logistic_elo_form")
                if model is None:
                    continue
                preds = [predict_probability(model, r) for r in subset]
            pairs = [{"p_home": p, "y": r["labels"]["home_win"]}
                     for p, r in zip(preds, subset) if p is not None]
            evaluated = evaluate_predictions(pairs)
            metrics[model_id] = {
                "sample_count": evaluated["sample_count"],
                "direction_accuracy": evaluated["direction_accuracy"],
                "binary_brier_score": evaluated["binary_brier_score"],
                "binary_log_loss": evaluated["binary_log_loss"],
            }
        results.append({
            "variant_policy": variant.describe(),
            "rows_generated": dataset["row_count"],
            "usable_rows": dataset["availability_summary"]["usable_count"],
            "blocked_rows": dataset["availability_summary"]["blocked_count"],
            "rows_with_changed_features": changed_rows,
            "changed_feature_values": changed_features,
            "validation_rows_with_changed_features": validation_changed,
            "validation_metrics": metrics,
            "is_baseline": variant == baseline_policy,
        })
    return {
        "baseline_policy": baseline_policy.describe(),
        "variants": results,
        "note": ("looser variants are reported for sensitivity only and never replace the frozen "
                 "baseline policy; a variant with fewer usable rows is reported as-is"),
    }


# ---------------------------------------------------------------------------
# 总编排
# ---------------------------------------------------------------------------

def window_comparability(development: Sequence[dict], validation: Sequence[dict]) -> dict:
    """说明「验证窗口是否比开发窗口更容易」。

    验证窗口的命中率不能与内部 folds 直接对比，除非先看这两组比赛本身的难度：
    主胜率、平均实力差距、平均历史样本量。
    """
    def _stats(rows: Sequence[dict]) -> dict:
        if not rows:
            return {"rows": 0}
        home_wins = sum(r["labels"]["home_win"] for r in rows) / len(rows)
        gaps = [abs(float(r["features"]["elo_diff"])) for r in rows]
        samples = [int(r["features"]["min_history_sample_count"]) for r in rows]
        gaps_sorted = sorted(gaps)
        return {
            "rows": len(rows),
            "home_win_rate": round(home_wins, 6),
            "mean_abs_elo_diff": round(sum(gaps) / len(gaps), 3),
            "median_abs_elo_diff": round(gaps_sorted[len(gaps_sorted) // 2], 3),
            "mean_min_history_sample": round(sum(samples) / len(samples), 3),
            "distinct_game_dates": len({r["game"]["beijing_date"] for r in rows}),
        }

    dev = _stats(development)
    val = _stats(validation)
    comparable = (val.get("mean_abs_elo_diff") is not None
                  and dev.get("mean_abs_elo_diff") is not None
                  and abs(val["mean_abs_elo_diff"] - dev["mean_abs_elo_diff"]) < 0.15 * dev["mean_abs_elo_diff"])
    return {
        "development": dev,
        "validation": val,
        "difficulty_comparable": comparable,
        "note": ("a materially larger mean Elo gap or a materially different home-win rate means the "
                 "validation window contains easier games; its headline accuracy must not be quoted "
                 "as the model's general performance"),
    }


def _fit_bundle(training_rows: Sequence[dict], *, lambda_logistic: float,
                lambda_ridge: float) -> dict:
    return {
        "logistic_elo_form": fit_logistic(training_rows, regularization=lambda_logistic),
        "ridge_margin": fit_ridge(training_rows, regularization=lambda_ridge),
        "historical_home_rate": historical_home_rate(training_rows),
    }


def _metrics_for_scope(records: Sequence[dict], model_ids: Sequence[str]) -> dict:
    """按模型计算指标。只输出该模型真的提供的预测类型，不伪造缺失的一侧。"""
    output = {}
    for model_id in model_ids:
        subset = [r for r in records if r["model_id"] == model_id]
        spec = MODEL_SPECS[model_id]
        margin_rows = [r for r in subset
                       if r["prediction_status"] == STATUS_OK and r["predicted_home_margin"] is not None]
        entry = {
            "coverage_rows": len(subset),
            "probability_output": spec.probability_output,
            "margin_output": spec.margin_output,
            "margin_scored_rows": len(margin_rows),
        }
        if spec.probability_output:
            probability_rows = _prob_rows(subset)
            evaluated = evaluate_predictions(probability_rows)
            entry.update({
                "scored_rows": evaluated["sample_count"],
                "coverage_ratio": round(len(probability_rows) / len(subset), 6) if subset else None,
                "direction_accuracy": evaluated["direction_accuracy"],
                "binary_brier_score": evaluated["binary_brier_score"],
                "binary_log_loss": evaluated["binary_log_loss"],
                "calibration": evaluated["calibration"],
                "statistical_limitation": evaluated["statistical_limitation"],
            })
        else:
            entry.update({
                "scored_rows": 0,
                "coverage_ratio": 0.0,
                "direction_accuracy": None,
                "binary_brier_score": None,
                "binary_log_loss": None,
                "calibration": None,
                "statistical_limitation": "margin-only model: no probability output by design",
            })
        entry["margin_errors"] = margin_errors(subset, model_id)
        output[model_id] = entry
    return output


def margin_errors(records: Sequence[dict], model_id: str) -> dict:
    """分差误差；没有分差预测时返回不可用，而不是 0。"""
    pairs = [(r["predicted_home_margin"], r["actual_home_margin"]) for r in records
             if r["model_id"] == model_id and r["predicted_home_margin"] is not None]
    if not pairs:
        return {"available": False, "sample_count": 0, "margin_mae": None, "margin_rmse": None,
                "note": "no row carries a predicted margin for this model"}
    n = len(pairs)
    errors = [p - a for p, a in pairs]
    return {
        "available": True,
        "sample_count": n,
        "margin_mae": round(sum(abs(e) for e in errors) / n, 6),
        "margin_rmse": round(math.sqrt(sum(e * e for e in errors) / n), 6),
        "mean_error": round(sum(errors) / n, 6),
    }


def _margin_bias(records: Sequence[dict], model_id: str) -> dict:
    pairs = [(r["predicted_home_margin"], r["actual_home_margin"]) for r in records
             if r["model_id"] == model_id and r["predicted_home_margin"] is not None]
    if not pairs:
        return {"available": False}
    n = len(pairs)
    errors = [p - a for p, a in pairs]
    return {
        "available": True,
        "sample_count": n,
        "mean_error": round(sum(errors) / n, 6),
        "mean_absolute_error": round(sum(abs(e) for e in errors) / n, 6),
        "root_mean_squared_error": round(math.sqrt(sum(e * e for e in errors) / n), 6),
        "prediction_bias": round(sum(errors) / n, 6),
        "bias_direction": "HOME_OVERPREDICTED" if sum(errors) / n > 0 else "HOME_UNDERPREDICTED",
    }


def run_backtest(features_payload: dict, manifest_payload: dict, *,
                 games: Sequence[dict],
                 availability_policy: AvailabilityPolicy | None = None,
                 model_ids: Sequence[str] | None = None,
                 lambda_grid: Sequence[float] = DEFAULT_LAMBDA_GRID,
                 odds_store: str | None = None,
                 sensitivity_variants: Sequence[AvailabilityPolicy] | None = None,
                 min_train_rows: int = MIN_TRAIN_ROWS,
                 min_validation_rows: int = MIN_VALIDATION_ROWS) -> dict:
    """执行完整回测并返回全部研究产物（纯内存，调用方负责落盘）。"""
    policy = availability_policy or AvailabilityPolicy(mode=MODE_RETROSPECTIVE)
    if not model_ids:
        ordered = list(PROBABILITY_MODELS)
        ordered += [m for m in MARGIN_MODELS if m not in ordered]
        model_ids = tuple(ordered)
    model_ids = tuple(model_ids)
    for model_id in model_ids:
        if model_id not in MODEL_SPECS:
            raise ResearchError("unknown_model_id", detail=model_id)

    rows = features_payload["rows"]
    rows_by_id = {r["game"]["provider_game_id"]: r for r in rows}
    windows = assign_windows(rows, manifest_payload)
    development = windows[WINDOW_DEVELOPMENT]
    validation = windows[WINDOW_VALIDATION]
    folds = build_folds(development, min_train_rows=min_train_rows,
                        min_validation_rows=min_validation_rows)

    selection = select_regularization(folds, development, grid=lambda_grid)
    lambda_logistic = selection["selected_for_logistic"]
    lambda_ridge = selection["selected_for_ridge"]

    # ---------- inner folds ----------
    fold_records: dict[str, list[dict]] = {}
    fold_summaries = []
    for fold in folds:
        train_rows, validation_rows = select_fold_rows(development, fold)
        cutoff = parse_aware(fold.validation_start_utc)
        usable, blocked = eligible_training_rows(train_rows, cutoff)
        if not usable:
            raise ResearchError("fold_without_usable_training_rows", detail=fold.fold_id)
        bundle = _fit_bundle(usable, lambda_logistic=lambda_logistic, lambda_ridge=lambda_ridge)
        records = _predict_all(validation_rows, model_ids=model_ids, fitted=bundle,
                              training_cutoff=cutoff,
                              training_digest=canonical_digest(
                                  sorted(r["game"]["provider_game_id"] for r in usable)),
                              policy=policy, scope=f"inner_fold:{fold.fold_id}")
        fold_records[fold.fold_id] = records
        fold_summaries.append({
            **fold.as_dict(),
            "training_cutoff": cutoff.isoformat(),
            "eligible_training_rows": len(usable),
            "blocked_training_rows": len(blocked),
            "embargo_rows_in_validation": 0,
            "metrics": _metrics_for_scope(records, model_ids),
        })

    # ---------- validation (single pre-declared comparison) ----------
    validation_cutoff = parse_aware(min(r["temporal"]["feature_as_of"] for r in validation))
    usable_all, blocked_all = eligible_training_rows(development, validation_cutoff)
    if not usable_all:
        raise ResearchError("validation_without_usable_training_rows")
    bundle = _fit_bundle(usable_all, lambda_logistic=lambda_logistic, lambda_ridge=lambda_ridge)
    validation_digest = canonical_digest(sorted(r["game"]["provider_game_id"] for r in usable_all))
    validation_records = _predict_all(validation, model_ids=model_ids, fitted=bundle,
                                      training_cutoff=validation_cutoff,
                                      training_digest=validation_digest,
                                      policy=policy, scope="validation")

    validation_metrics = _metrics_for_scope(validation_records, model_ids)

    # ---------- common cohort ----------
    probability_models = [m for m in model_ids if MODEL_SPECS[m].probability_output]
    by_game: dict[str, dict] = {}
    for record in validation_records:
        if record["prediction_status"] == STATUS_OK and record["predicted_home_win_probability"] is not None:
            by_game.setdefault(record["game_id"], {})[record["model_id"]] = record
    common_ids = sorted(gid for gid, models in by_game.items()
                        if all(m in models for m in probability_models))
    common_records = {m: [by_game[gid][m] for gid in common_ids] for m in probability_models}
    cohort_metrics = {m: evaluate_predictions(
        [{"p_home": r["predicted_home_win_probability"], "y": r["actual_home_win"]} for r in rows_])
        for m, rows_ in common_records.items()}
    bootstrap = day_block_bootstrap(common_records)

    # ---------- stability ----------
    stability = {
        "fold_count": len(folds),
        "folds": fold_summaries,
        "per_model_across_folds": {
            m: {
                "accuracy": [fold["metrics"][m]["direction_accuracy"] for fold in fold_summaries],
                "brier": [fold["metrics"][m]["binary_brier_score"] for fold in fold_summaries],
                "log_loss": [fold["metrics"][m]["binary_log_loss"] for fold in fold_summaries],
            }
            for m in model_ids
        },
        "note": ("inner folds live entirely inside development; they measure temporal stability and "
                 "are never used as a test set"),
    }

    # ---------- availability sensitivity ----------
    sensitivity = None
    if sensitivity_variants:
        sensitivity = availability_sensitivity(
            games, baseline_rows=rows, baseline_policy=policy,
            variants=list(sensitivity_variants),
            model_ids=model_ids, fitted=bundle, validation_rows=validation,
            training_cutoff=validation_cutoff)

    # ---------- market reference (frozen parameters, descriptive only) ----------
    market = None
    market_reference_records: list[dict] = []
    if odds_store:
        temporal_rows = windows[WINDOW_TEMPORAL]
        market_reference_records = _predict_all(
            temporal_rows, model_ids=model_ids, fitted=bundle,
            training_cutoff=validation_cutoff, training_digest=validation_digest,
            policy=policy, scope="MARKET_REFERENCE_ONLY_NOT_FOR_SELECTION")
        market = market_comparison(rows, odds_store, records=market_reference_records)

    return {
        "backtest_kind": "BASKETBALL_WALK_FORWARD_BACKTEST",
        "research_schema_version": RESEARCH_SCHEMA_VERSION,
        "feature_policy_version": FEATURE_POLICY_VERSION,
        "availability_policy_version": AVAILABILITY_POLICY_VERSION,
        "availability_policy": policy.describe(),
        "feature_dataset_digest": features_payload["research_feature_dataset_digest"],
        "split_manifest_digest": manifest_payload["split_manifest_digest"],
        "temporal_evaluation_window_classification":
            manifest_payload["temporal_evaluation_window_classification"],
        "untouched_holdout_available": manifest_payload["untouched_holdout_available"],
        "windows": {
            WINDOW_DEVELOPMENT: len(development),
            WINDOW_EMBARGO: len(windows[WINDOW_EMBARGO]),
            WINDOW_VALIDATION: len(validation),
            WINDOW_TEMPORAL: len(windows[WINDOW_TEMPORAL]),
        },
        "model_ids": list(model_ids),
        "direction_rule": ("predicted home win iff p_home > 0.5; a model that outputs exactly 0.5 has "
                           "no direction and therefore always resolves to the away side under this "
                           "strict rule — its accuracy is reported for completeness only"),
        "regularization_selection": selection,
        "selected_lambda_logistic": lambda_logistic,
        "selected_lambda_ridge": lambda_ridge,
        "training": {
            "validation_training_cutoff": validation_cutoff.isoformat(),
            "validation_training_rows": len(usable_all),
            "validation_blocked_training_rows": len(blocked_all),
            "validation_training_digest": validation_digest,
            "fitted_parameters": {m: bundle[m].as_dict() for m in ("logistic_elo_form", "ridge_margin")},
            "historical_home_rate": round(bundle["historical_home_rate"], 10),
        },
        "temporal_evaluation_rows_used_for_training": 0,
        "temporal_evaluation_rows_used_for_selection": 0,
        "validation_metrics": validation_metrics,
        "margin_diagnostics": {m: _margin_bias(validation_records, m) for m in MARGIN_MODELS
                               if m in model_ids},
        "common_cohort": {
            "models": probability_models,
            "common_rows": len(common_ids),
            "coverage": {m: round(len(common_records[m]) / len(validation), 6) for m in probability_models},
            "metrics_on_common_cohort": {
                m: {
                    "direction_accuracy": v["direction_accuracy"],
                    "binary_brier_score": v["binary_brier_score"],
                    "binary_log_loss": v["binary_log_loss"],
                    "sample_count": v["sample_count"],
                } for m, v in cohort_metrics.items()
            },
        },
        "uncertainty": bootstrap,
        "grouped_analysis": grouped_analysis(validation_records, rows_by_id,
                                             model_id="elo_probability"),
        "window_comparability": window_comparability(development, validation),
        "temporal_stability": stability,
        "availability_sensitivity": sensitivity,
        "market_comparison": market,
        "production_probability_quantisation": probability_quantisation_report(validation),
        "records": {"inner_folds": fold_records, "validation": validation_records,
                    "market_reference": market_reference_records},
        "production_store_write": False,
        "formal_model_backtest_executed": True,
        "model_promotion": "NOT_EXECUTED",
    }
