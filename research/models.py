"""研究候选模型注册表与预测接口。

统一契约
--------
每个候选模型都必须声明：

    model_id / model_version / prediction_task / required_features /
    target_definition / training_policy / probability_output / margin_output /
    missing_feature_policy / applicable_sample_scope

模型之间**不得**因为输入字段不同而暗中改变评价样本；覆盖率与共同 cohort 由
``research.backtest`` 统一裁决。

已审计的生产模型
----------------
``basketball-margin-1``（``models/basketball_model.py::predict_basketball``）是
**纯确定性函数**：不训练、不拟合、不依赖赔率即可给出胜负概率。

- 输入：两队 ``elo_rating``（其余字段只进雷达图，不影响概率）、可选 ``odds``、``league``。
- 参数来源：``config.MODEL_CONFIG`` 中的人工维护先验
  （``basketball_base_total=215``、``basketball_elo_scale=200``、
  ``basketball_home_advantage=2.5`` 分、``basketball_score_std=11.5``）。
- 输出：``model_probabilities``（**整数百分比**）、``basketball.spread``、
  ``basketball.expected_home_points`` / ``expected_away_points``。
- 数学含义：分差服从正态，``margin = elo_diff/200*10 + 2.5``，
  ``p_home = 1 - Φ(0, margin, 11.5*sqrt(2))``。

与研究层 Elo 基线的区别（不得混为一谈）：
研究层 ``elo_home_win_probability`` 用 ``home_advantage_elo=50`` 的 logistic(400) 映射；
两者共享 Elo 输入，但**概率映射不同**，因此是两个不同模型。

关于整数百分比的诚实说明
------------------------
生产模型把概率四舍五入成整数百分比，因此：

- 分辨率只有 0.01；
- 可能输出恰好 0 或 100。

研究侧按 ``/100`` 还原，并在计算 LogLoss 时使用既有指标内核的稳定截断，
**不**对概率做额外裁剪来美化结果；量化误差本身作为模型属性如实记录。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Sequence

from research import canonical_digest
from research.errors import ResearchError

TASK_HOME_WIN = "HOME_WIN_PROBABILITY"
TASK_HOME_MARGIN = "HOME_MARGIN"

POLICY_FIXED = "NONE_FIXED_DOCUMENTED_PARAMETERS"
POLICY_FIT = "FIT_ON_TRAINING_ROWS_ONLY"

MISSING_POLICY_NONE = "NO_FEATURES_REQUIRED"
MISSING_POLICY_TRAIN_MEAN = "TRAIN_FOLD_MEAN_IMPUTATION"
MISSING_POLICY_STATE = "REQUIRES_TEAM_STATE_IN_FEATURE_ROW"

#: 研究候选模型使用的赛前特征（全部来自 Phase 8-A 特征行，均为赛前可得）。
CANDIDATE_FEATURES: tuple[str, ...] = (
    "elo_diff",
    "elo_home_win_probability",
    "home_win_pct",
    "away_win_pct",
    "home_recent10_margin",
    "away_recent10_margin",
    "home_avg_margin",
    "away_avg_margin",
    "home_back_to_back",
    "away_back_to_back",
    "home_days_since_last_assumed_end",
    "away_days_since_last_assumed_end",
)


@dataclass(frozen=True)
class ModelSpec:
    model_id: str
    model_version: str
    prediction_task: str
    required_features: tuple[str, ...]
    target_definition: str
    training_policy: str
    probability_output: bool
    margin_output: bool
    missing_feature_policy: str
    applicable_sample_scope: str
    notes: str = ""

    def as_dict(self) -> dict:
        return {
            "model_id": self.model_id,
            "model_version": self.model_version,
            "prediction_task": self.prediction_task,
            "required_features": list(self.required_features),
            "target_definition": self.target_definition,
            "training_policy": self.training_policy,
            "probability_output": self.probability_output,
            "margin_output": self.margin_output,
            "missing_feature_policy": self.missing_feature_policy,
            "applicable_sample_scope": self.applicable_sample_scope,
            "notes": self.notes,
        }


MODEL_SPECS: dict[str, ModelSpec] = {
    "constant_half": ModelSpec(
        model_id="constant_half", model_version="research-baseline-1",
        prediction_task=TASK_HOME_WIN, required_features=(),
        target_definition="home_win = 1 if home_final_score > away_final_score",
        training_policy=POLICY_FIXED, probability_output=True, margin_output=False,
        missing_feature_policy=MISSING_POLICY_NONE,
        applicable_sample_scope="ALL_ROWS",
        notes="uninformative reference; direction accuracy expectation is 0.5 by construction",
    ),
    "historical_home_rate": ModelSpec(
        model_id="historical_home_rate", model_version="research-baseline-1",
        prediction_task=TASK_HOME_WIN, required_features=(),
        target_definition="home_win = 1 if home_final_score > away_final_score",
        training_policy=POLICY_FIT, probability_output=True, margin_output=False,
        missing_feature_policy=MISSING_POLICY_NONE,
        applicable_sample_scope="ALL_ROWS",
        notes="rate computed on the current training window only, never on the full season",
    ),
    "elo_probability": ModelSpec(
        model_id="elo_probability", model_version="research-baseline-1",
        prediction_task=TASK_HOME_WIN, required_features=("elo_home_win_probability",),
        target_definition="home_win = 1 if home_final_score > away_final_score",
        training_policy=POLICY_FIXED, probability_output=True, margin_output=False,
        missing_feature_policy=MISSING_POLICY_STATE,
        applicable_sample_scope="ALL_ROWS",
        notes=("documented Elo mapping: home_advantage_elo=50, elo_scale=400, "
               "logistic in Elo difference; not the same mapping as the production model"),
    ),
    "production_margin_1": ModelSpec(
        model_id="production_margin_1", model_version="basketball-margin-1",
        prediction_task=TASK_HOME_WIN, required_features=("home_elo", "away_elo"),
        target_definition="home_win = 1 if home_final_score > away_final_score",
        training_policy=POLICY_FIXED, probability_output=True, margin_output=True,
        missing_feature_policy=MISSING_POLICY_STATE,
        applicable_sample_scope="ALL_ROWS",
        notes=("read-only call into models.basketball_model.predict_basketball; probabilities are "
               "integer percent, margin is basketball.spread negated"),
    ),
    "logistic_elo_form": ModelSpec(
        model_id="logistic_elo_form", model_version="research-candidate-1",
        prediction_task=TASK_HOME_WIN, required_features=CANDIDATE_FEATURES,
        target_definition="home_win = 1 if home_final_score > away_final_score",
        training_policy=POLICY_FIT, probability_output=True, margin_output=False,
        missing_feature_policy=MISSING_POLICY_TRAIN_MEAN,
        applicable_sample_scope="ALL_ROWS",
        notes="L2-regularised logistic regression, standardisation fitted on training rows only",
    ),
    "ridge_margin": ModelSpec(
        model_id="ridge_margin", model_version="research-candidate-1",
        prediction_task=TASK_HOME_MARGIN, required_features=CANDIDATE_FEATURES,
        target_definition="home_margin = home_final_score - away_final_score",
        training_policy=POLICY_FIT, probability_output=False, margin_output=True,
        missing_feature_policy=MISSING_POLICY_TRAIN_MEAN,
        applicable_sample_scope="ALL_ROWS",
        notes="L2-regularised linear regression on the home scoring margin",
    ),
}

PROBABILITY_MODELS = tuple(mid for mid, spec in MODEL_SPECS.items() if spec.probability_output)
MARGIN_MODELS = tuple(mid for mid, spec in MODEL_SPECS.items() if spec.margin_output)


def registry_document() -> dict:
    return {
        "registry_version": "basketball-research-models-1",
        "models": [MODEL_SPECS[mid].as_dict() for mid in sorted(MODEL_SPECS)],
        "probability_models": list(PROBABILITY_MODELS),
        "margin_models": list(MARGIN_MODELS),
        "candidate_features": list(CANDIDATE_FEATURES),
        "production_model_note": MODEL_SPECS["production_margin_1"].notes,
    }


# ---------------------------------------------------------------------------
# 纯 Python 线性代数（避免引入新依赖）
# ---------------------------------------------------------------------------

def solve_linear_system(matrix: Sequence[Sequence[float]], vector: Sequence[float]) -> list[float]:
    """高斯消元 + 部分主元。确定性，规模小（<= 16x16）。"""
    n = len(matrix)
    if n != len(vector) or any(len(row) != n for row in matrix):
        raise ResearchError("linear_system_shape_mismatch")
    a = [list(row) + [float(vector[i])] for i, row in enumerate(matrix)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(a[r][col]))
        if abs(a[pivot][col]) < 1e-12:
            raise ResearchError("linear_system_singular", detail=str(col))
        if pivot != col:
            a[col], a[pivot] = a[pivot], a[col]
        inv = 1.0 / a[col][col]
        for row in range(col + 1, n):
            factor = a[row][col] * inv
            if factor == 0.0:
                continue
            for k in range(col, n + 1):
                a[row][k] -= factor * a[col][k]
    x = [0.0] * n
    for row in range(n - 1, -1, -1):
        acc = a[row][n]
        for k in range(row + 1, n):
            acc -= a[row][k] * x[k]
        x[row] = acc / a[row][row]
    return x


def _design_matrix(rows: Sequence[dict], features: Sequence[str], means: Sequence[float],
                   scales: Sequence[float]) -> list[list[float]]:
    matrix = []
    for row in rows:
        vector = [1.0]
        for index, name in enumerate(features):
            value = row["features"].get(name)
            if value is None:
                value = means[index]
            vector.append((float(value) - means[index]) / scales[index])
        matrix.append(vector)
    return matrix


def _fit_standardisation(rows: Sequence[dict], features: Sequence[str]) -> tuple[list[float], list[float], dict]:
    means, scales = [], []
    imputed: dict[str, int] = {}
    for name in features:
        values = [row["features"].get(name) for row in rows]
        observed = [float(v) for v in values if v is not None]
        missing = len(values) - len(observed)
        if missing:
            imputed[name] = missing
        if not observed:
            means.append(0.0)
            scales.append(1.0)
            continue
        mean = sum(observed) / len(observed)
        variance = sum((v - mean) ** 2 for v in observed) / len(observed)
        std = math.sqrt(variance)
        means.append(mean)
        scales.append(std if std > 1e-9 else 1.0)
    return means, scales, imputed


# ---------------------------------------------------------------------------
# 已拟合模型
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class FittedModel:
    """一次训练产出的不可变模型快照。"""

    model_id: str
    model_version: str
    coefficients: tuple[float, ...]
    features: tuple[str, ...]
    means: tuple[float, ...]
    scales: tuple[float, ...]
    regularization: float
    training_rows: int
    training_digest: str
    imputed_counts: dict
    extra: dict

    def as_dict(self) -> dict:
        return {
            "model_id": self.model_id,
            "model_version": self.model_version,
            "features": list(self.features),
            "coefficients": [round(c, 10) for c in self.coefficients],
            "standardisation_means": [round(m, 10) for m in self.means],
            "standardisation_scales": [round(s, 10) for s in self.scales],
            "regularization": self.regularization,
            "training_rows": self.training_rows,
            "training_digest": self.training_digest,
            "imputed_counts": dict(sorted(self.imputed_counts.items())),
            "extra": self.extra,
            "parameter_digest": canonical_digest({
                "model_id": self.model_id,
                "model_version": self.model_version,
                "coefficients": [round(c, 10) for c in self.coefficients],
                "means": [round(m, 10) for m in self.means],
                "scales": [round(s, 10) for s in self.scales],
                "regularization": self.regularization,
                "training_digest": self.training_digest,
            }),
        }


def _training_digest(rows: Iterable[dict]) -> str:
    return canonical_digest(sorted(row["game"]["provider_game_id"] for row in rows))


def _linear_predictor(model: FittedModel, row: dict) -> float:
    value = model.coefficients[0]
    for index, name in enumerate(model.features):
        raw = row["features"].get(name)
        if raw is None:
            raw = model.means[index]
        value += model.coefficients[index + 1] * ((float(raw) - model.means[index]) / model.scales[index])
    return value


def _sigmoid(x: float) -> float:
    if x >= 0:
        z = math.exp(-x)
        return 1.0 / (1.0 + z)
    z = math.exp(x)
    return z / (1.0 + z)


def fit_logistic(rows: Sequence[dict], *, regularization: float = 1.0,
                 max_iterations: int = 40, tolerance: float = 1e-9) -> FittedModel:
    """L2 正则 logistic 回归（IRLS / Newton）。训练集标准化，确定性收敛。"""
    if not rows:
        raise ResearchError("no_training_rows")
    features = CANDIDATE_FEATURES
    means, scales, imputed = _fit_standardisation(rows, features)
    matrix = _design_matrix(rows, features, means, scales)
    y = [1.0 if row["labels"]["home_win"] == 1 else 0.0 for row in rows]
    p_count = len(features) + 1
    beta = [0.0] * p_count
    ridge = [0.0] + [regularization] * len(features)  # 不惩罚截距

    for _ in range(max_iterations):
        gradient = [0.0] * p_count
        hessian = [[0.0] * p_count for _ in range(p_count)]
        for xi, yi in zip(matrix, y):
            eta = sum(beta[j] * xi[j] for j in range(p_count))
            p = _sigmoid(eta)
            w = max(p * (1.0 - p), 1e-10)
            residual = yi - p
            for j in range(p_count):
                gradient[j] += residual * xi[j]
                xj = xi[j]
                row_h = hessian[j]
                for k in range(j, p_count):
                    row_h[k] += w * xj * xi[k]
        for j in range(p_count):
            for k in range(j):
                hessian[j][k] = hessian[k][j]
            hessian[j][j] += ridge[j]
        step = solve_linear_system(hessian, gradient)
        beta = [beta[j] + step[j] for j in range(p_count)]
        if max(abs(s) for s in step) < tolerance:
            break

    return FittedModel(
        model_id="logistic_elo_form", model_version="research-candidate-1",
        coefficients=tuple(beta), features=features, means=tuple(means), scales=tuple(scales),
        regularization=regularization, training_rows=len(rows),
        training_digest=_training_digest(rows), imputed_counts=imputed,
        extra={"solver": "IRLS_NEWTON", "max_iterations": max_iterations, "tolerance": tolerance},
    )


def fit_ridge(rows: Sequence[dict], *, regularization: float = 1.0) -> FittedModel:
    """L2 正则线性回归（正规方程）。目标为主队净胜分。"""
    if not rows:
        raise ResearchError("no_training_rows")
    features = CANDIDATE_FEATURES
    means, scales, imputed = _fit_standardisation(rows, features)
    matrix = _design_matrix(rows, features, means, scales)
    y = [float(row["labels"]["home_margin"]) for row in rows]
    p_count = len(features) + 1

    xtx = [[0.0] * p_count for _ in range(p_count)]
    xty = [0.0] * p_count
    for xi, yi in zip(matrix, y):
        for j in range(p_count):
            xty[j] += xi[j] * yi
            for k in range(p_count):
                xtx[j][k] += xi[j] * xi[k]
    for j in range(1, p_count):     # 不惩罚截距
        xtx[j][j] += regularization

    beta = solve_linear_system(xtx, xty)
    return FittedModel(
        model_id="ridge_margin", model_version="research-candidate-1",
        coefficients=tuple(beta), features=features, means=tuple(means), scales=tuple(scales),
        regularization=regularization, training_rows=len(rows),
        training_digest=_training_digest(rows), imputed_counts=imputed,
        extra={"solver": "NORMAL_EQUATIONS"},
    )


def predict_probability(model: FittedModel, row: dict) -> float:
    return _sigmoid(_linear_predictor(model, row))


def predict_margin(model: FittedModel, row: dict) -> float:
    return _linear_predictor(model, row)


# ---------------------------------------------------------------------------
# 固定参数模型
# ---------------------------------------------------------------------------

def constant_probability() -> float:
    return 0.5


def historical_home_rate(rows: Sequence[dict]) -> float:
    if not rows:
        raise ResearchError("no_training_rows")
    wins = sum(1 for row in rows if row["labels"]["home_win"] == 1)
    return wins / len(rows)


def elo_probability(row: dict) -> float | None:
    return row["features"].get("elo_home_win_probability")


def production_margin_1(row: dict) -> dict | None:
    """只读调用生产模型。返回 ``{"p_home": float, "margin": float}``。

    概率是整数百分比，这里如实还原为 ``percent / 100``，不额外平滑。
    """
    home_elo = row["features"].get("home_elo")
    away_elo = row["features"].get("away_elo")
    if home_elo is None or away_elo is None:
        return None
    from models.basketball_model import predict_basketball

    result = predict_basketball(
        {"name": row["game"]["home_team_code"], "elo_rating": float(home_elo)},
        {"name": row["game"]["away_team_code"], "elo_rating": float(away_elo)},
        None,
        "NBA",
    )
    probabilities = result.get("model_probabilities") or {}
    percent = probabilities.get("home_win")
    if percent is None:
        return None
    spread = (result.get("basketball") or {}).get("spread")
    return {
        "p_home": float(percent) / 100.0,
        "p_home_percent": int(percent),
        "margin": None if spread is None else -float(spread),
    }


def probability_quantisation_report(rows: Sequence[dict]) -> dict:
    """生产模型概率分辨率审计：整数百分比导致的可表示概率集合与边界命中。"""
    values = []
    zeros = ones = 0
    for row in rows:
        result = production_margin_1(row)
        if result is None:
            continue
        p = result["p_home"]
        values.append(p)
        if p <= 0.0:
            zeros += 1
        if p >= 1.0:
            ones += 1
    return {
        "predictions": len(values),
        "distinct_probability_values": len(set(values)),
        "granularity": 0.01,
        "exact_zero_predictions": zeros,
        "exact_one_predictions": ones,
        "min": min(values) if values else None,
        "max": max(values) if values else None,
        "note": ("basketball-margin-1 returns integer percentages, so probabilities live on a 0.01 "
                 "grid and can be exactly 0 or 1; metrics use the shared stable clipping and no extra "
                 "smoothing is applied"),
    }
