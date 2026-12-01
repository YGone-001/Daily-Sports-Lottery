"""概率校准研究（时间隔离、可复现、与生产完全隔离）。

本模块只做一件事：判断**已经存在的**概率预测是否可信，并研究校准能否改善它。
它不寻找更高命中率的分类模型，也不修改任何原始预测。

三条硬约束
----------
1. **原始概率永不覆盖**：校准后的概率单独存放，原始值原样保留。
2. **校准器只看过去的 OOF 预测**：训练样本的准入条件是
   ``result_available_at < calibration_training_cutoff``；
   目标评价窗口的标签、validation 标签、2026–27 标签都不参与拟合。
3. **样本不足就阻断**：历史 OOF 不足以拟合时输出
   ``INSUFFICIENT_CALIBRATION_HISTORY``，不退回 in-sample、不伪造结果。

关于「OOF」的严格定义
--------------------
- 对**有拟合参数**的模型（logistic / ridge），OOF 必须来自没见过目标标签的训练窗口。
- 对**无参数**模型（Elo 概率、生产模型概率），预测是特征的确定性函数，
  模型从未见过任何标签，因此每条预测天然 out-of-sample。
  这一点在产物里以 ``oof_basis`` 显式记录，不含糊其辞。

方法
----
``identity``     不校准（基线）
``platt``        ``sigmoid(a * logit(p) + b)``
``temperature``  ``sigmoid(logit(p) / T)``
``isotonic``     保序回归（PAVA），仅在样本与类别覆盖足够时启用
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Sequence

from research import canonical_digest
from research.availability import parse_aware
from research.errors import ResearchError
from research.models import solve_linear_system

METHOD_IDENTITY = "identity"
METHOD_PLATT = "platt"
METHOD_TEMPERATURE = "temperature"
METHOD_ISOTONIC = "isotonic"
ALL_METHODS = (METHOD_IDENTITY, METHOD_PLATT, METHOD_TEMPERATURE, METHOD_ISOTONIC)

CALIBRATION_SCHEMA_VERSION = "basketball-calibration-1"
CALIBRATION_POLICY_VERSION = "basketball-calibration-policy-1"

#: logit 与概率边界。用于数值稳定，不用于美化指标；裁剪次数必须计数并报告。
PROBABILITY_EPS = 1e-6

STATUS_FITTED = "FITTED"
STATUS_WARMUP = "INSUFFICIENT_CALIBRATION_HISTORY"
STATUS_INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
STATUS_SINGLE_CLASS = "SINGLE_CLASS_TRAINING_SAMPLE"

#: 等频分箱数（样本量小时减少）
DEFAULT_EQUAL_FREQUENCY_BINS = 5
DEFAULT_FIXED_BINS = 10
MIN_ROWS_FOR_CALIBRATION = 50
MIN_ROWS_FOR_ISOTONIC = 200
MIN_DISTINCT_PROBABILITIES_FOR_ISOTONIC = 10
BOOTSTRAP_ITERATIONS = 2000
BOOTSTRAP_SEED = 20261201


# ---------------------------------------------------------------------------
# 数值基础
# ---------------------------------------------------------------------------

def clip_probability(p: float) -> tuple[float, bool]:
    """把概率夹到 ``[eps, 1-eps]``，返回 (裁剪后, 是否发生裁剪)。"""
    value = float(p)
    if value < PROBABILITY_EPS:
        return PROBABILITY_EPS, True
    if value > 1.0 - PROBABILITY_EPS:
        return 1.0 - PROBABILITY_EPS, True
    return value, False


def logit(p: float) -> float:
    value, _ = clip_probability(p)
    return math.log(value / (1.0 - value))


def sigmoid(x: float) -> float:
    if x >= 0:
        z = math.exp(-x)
        return 1.0 / (1.0 + z)
    z = math.exp(x)
    return z / (1.0 + z)


def log_loss(p: float, y: int) -> float:
    value, _ = clip_probability(p)
    return -(y * math.log(value) + (1 - y) * math.log(1.0 - value))


def brier(p: float, y: int) -> float:
    return (float(p) - y) ** 2


# ---------------------------------------------------------------------------
# 校准器
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Calibrator:
    """一次校准器拟合的不可变结果。"""

    method: str
    status: str
    parameters: dict
    training_rows: int
    training_cutoff: str | None
    training_game_ids_digest: str | None
    input_prediction_digest: str | None
    label_availability_policy: str
    clipped_inputs: int
    notes: tuple[str, ...] = ()

    def apply(self, p: float) -> float:
        if self.method == METHOD_IDENTITY or self.status != STATUS_FITTED:
            return float(p)
        if self.method == METHOD_PLATT:
            a = self.parameters["a"]
            b = self.parameters["b"]
            return sigmoid(a * logit(p) + b)
        if self.method == METHOD_TEMPERATURE:
            t = self.parameters["T"]
            return sigmoid(logit(p) / t)
        if self.method == METHOD_ISOTONIC:
            return _apply_isotonic(self.parameters["knots"], p)
        raise ResearchError("unknown_calibration_method", detail=self.method)

    def as_dict(self) -> dict:
        return {
            "calibration_method": self.method,
            "calibration_status": self.status,
            "calibration_parameters": self.parameters,
            "calibration_training_rows": self.training_rows,
            "calibration_training_cutoff": self.training_cutoff,
            "calibration_training_game_ids_digest": self.training_game_ids_digest,
            "calibration_input_prediction_digest": self.input_prediction_digest,
            "calibration_label_availability_policy": self.label_availability_policy,
            "clipped_input_probabilities": self.clipped_inputs,
            "notes": list(self.notes),
            "calibration_model_version": CALIBRATION_SCHEMA_VERSION,
        }


def _prepare(rows: Sequence[dict]) -> tuple[list[float], list[int], int]:
    """取出 (logit(p), y)，并统计被裁剪的原始概率数量。"""
    # 排序后再累加，使浮点求和顺序与输入顺序无关（确定性要求）
    ordered = sorted((float(r["p_raw"]), int(r["y"])) for r in rows)
    z, y = [], []
    clipped = 0
    for p, label in ordered:
        _, was_clipped = clip_probability(p)
        clipped += int(was_clipped)
        z.append(logit(p))
        y.append(label)
    return z, y, clipped


def _fit_logistic_two(z: Sequence[float], y: Sequence[int], *,
                      max_iterations: int = 60, tolerance: float = 1e-10) -> tuple[float, float]:
    """拟合 ``sigmoid(a*z + b)``，返回 (a, b)。牛顿法，确定性。"""
    a, b = 1.0, 0.0
    for _ in range(max_iterations):
        grad = [0.0, 0.0]
        hess = [[0.0, 0.0], [0.0, 0.0]]
        for zi, yi in zip(z, y):
            p = sigmoid(a * zi + b)
            w = max(p * (1.0 - p), 1e-10)
            r = yi - p
            grad[0] += r * zi
            grad[1] += r
            hess[0][0] += w * zi * zi
            hess[0][1] += w * zi
            hess[1][0] += w * zi
            hess[1][1] += w
        # 极小的对角修正保证可解；不改变最优点
        hess[0][0] += 1e-10
        hess[1][1] += 1e-10
        step = solve_linear_system(hess, grad)
        a += step[0]
        b += step[1]
        if max(abs(step[0]), abs(step[1])) < tolerance:
            break
    return a, b


def _nll(z: Sequence[float], y: Sequence[int], a: float, b: float) -> float:
    total = 0.0
    for zi, yi in zip(z, y):
        p = sigmoid(a * zi + b)
        total += log_loss(p, yi)
    return total


def fit_platt(rows: Sequence[dict], *, training_cutoff=None, label_policy: str = "") -> Calibrator:
    """Platt scaling：``p = sigmoid(a * logit(p_raw) + b)``。"""
    if not rows:
        return Calibrator(METHOD_PLATT, STATUS_WARMUP, {}, 0, _iso(training_cutoff), None, None,
                          label_policy, 0, ("no calibration training rows",))
    z, y, clipped = _prepare(rows)
    if len(set(y)) < 2:
        return Calibrator(METHOD_PLATT, STATUS_SINGLE_CLASS, {}, len(rows), _iso(training_cutoff),
                          _ids_digest(rows), _pred_digest(rows), label_policy, clipped,
                          ("training labels contain a single class",))
    if len(rows) < MIN_ROWS_FOR_CALIBRATION:
        return Calibrator(METHOD_PLATT, STATUS_WARMUP, {}, len(rows), _iso(training_cutoff),
                          _ids_digest(rows), _pred_digest(rows), label_policy, clipped,
                          (f"rows < {MIN_ROWS_FOR_CALIBRATION}",))
    a, b = _fit_logistic_two(z, y)
    return Calibrator(METHOD_PLATT, STATUS_FITTED, {"a": round(a, 10), "b": round(b, 10)},
                      len(rows), _iso(training_cutoff), _ids_digest(rows), _pred_digest(rows),
                      label_policy, clipped,
                      ("a is the calibration slope, b the intercept; 0/1 labels, no target smoothing",))


def fit_temperature(rows: Sequence[dict], *, training_cutoff=None,
                    label_policy: str = "") -> Calibrator:
    """Temperature scaling：``p = sigmoid(logit(p_raw) / T)``，T > 0。

    在 ``log T`` 上做三分搜索，目标为负对数似然；确定性、无需梯度。
    """
    if not rows:
        return Calibrator(METHOD_TEMPERATURE, STATUS_WARMUP, {}, 0, _iso(training_cutoff), None,
                          None, label_policy, 0, ("no calibration training rows",))
    z, y, clipped = _prepare(rows)
    if len(set(y)) < 2:
        return Calibrator(METHOD_TEMPERATURE, STATUS_SINGLE_CLASS, {}, len(rows),
                          _iso(training_cutoff), _ids_digest(rows), _pred_digest(rows),
                          label_policy, clipped, ("training labels contain a single class",))
    if len(rows) < MIN_ROWS_FOR_CALIBRATION:
        return Calibrator(METHOD_TEMPERATURE, STATUS_WARMUP, {}, len(rows), _iso(training_cutoff),
                          _ids_digest(rows), _pred_digest(rows), label_policy, clipped,
                          (f"rows < {MIN_ROWS_FOR_CALIBRATION}",))

    def objective(t: float) -> float:
        return _nll(z, y, 1.0 / t, 0.0)

    low, high = math.log(0.05), math.log(20.0)
    for _ in range(120):
        m1 = low + (high - low) / 3.0
        m2 = high - (high - low) / 3.0
        if objective(math.exp(m1)) <= objective(math.exp(m2)):
            high = m2
        else:
            low = m1
    t_best = math.exp((low + high) / 2.0)
    return Calibrator(METHOD_TEMPERATURE, STATUS_FITTED, {"T": round(t_best, 10)},
                      len(rows), _iso(training_cutoff), _ids_digest(rows), _pred_digest(rows),
                      label_policy, clipped,
                      ("T > 1 softens over-confident probabilities, T < 1 sharpens them",))


def fit_isotonic(rows: Sequence[dict], *, training_cutoff=None,
                 label_policy: str = "") -> Calibrator:
    """保序回归（PAVA）。样本或类别覆盖不足时返回 ``INSUFFICIENT_EVIDENCE``。"""
    if not rows:
        return Calibrator(METHOD_ISOTONIC, STATUS_WARMUP, {}, 0, _iso(training_cutoff), None,
                          None, label_policy, 0, ("no calibration training rows",))
    pairs = sorted((float(r["p_raw"]), int(r["y"])) for r in rows)
    clipped = sum(1 for r in rows if clip_probability(r["p_raw"])[1])
    distinct = len({p for p, _ in pairs})
    if len(rows) < MIN_ROWS_FOR_ISOTONIC:
        return Calibrator(METHOD_ISOTONIC, STATUS_INSUFFICIENT_EVIDENCE, {}, len(rows),
                          _iso(training_cutoff), _ids_digest(rows), _pred_digest(rows),
                          label_policy, clipped,
                          (f"rows < {MIN_ROWS_FOR_ISOTONIC}",))
    if distinct < MIN_DISTINCT_PROBABILITIES_FOR_ISOTONIC:
        return Calibrator(METHOD_ISOTONIC, STATUS_INSUFFICIENT_EVIDENCE, {}, len(rows),
                          _iso(training_cutoff), _ids_digest(rows), _pred_digest(rows),
                          label_policy, clipped,
                          (f"distinct probabilities < {MIN_DISTINCT_PROBABILITIES_FOR_ISOTONIC}",))
    if len({y for _, y in pairs}) < 2:
        return Calibrator(METHOD_ISOTONIC, STATUS_SINGLE_CLASS, {}, len(rows),
                          _iso(training_cutoff), _ids_digest(rows), _pred_digest(rows),
                          label_policy, clipped, ("training labels contain a single class",))

    # PAVA：块 = [sum_y, count, max_p]
    blocks: list[list[float]] = []
    for p, y in pairs:
        blocks.append([float(y), 1.0, p])
        while len(blocks) >= 2 and (blocks[-2][0] / blocks[-2][1]) > (blocks[-1][0] / blocks[-1][1]):
            right = blocks.pop()
            left = blocks.pop()
            blocks.append([left[0] + right[0], left[1] + right[1], right[2]])
    knots = [{"p_upper": round(block[2], 10),
              "value": round(min(1.0 - PROBABILITY_EPS,
                                 max(PROBABILITY_EPS, block[0] / block[1])), 10),
              "weight": int(block[1])}
             for block in blocks]
    return Calibrator(METHOD_ISOTONIC, STATUS_FITTED, {"knots": knots, "segments": len(knots)},
                      len(rows), _iso(training_cutoff), _ids_digest(rows), _pred_digest(rows),
                      label_policy, clipped,
                      ("piecewise-constant monotone map; values clipped to [eps, 1-eps]",))


def _apply_isotonic(knots: Sequence[dict], p: float) -> float:
    for knot in knots:
        if p <= knot["p_upper"]:
            return float(knot["value"])
    return float(knots[-1]["value"]) if knots else float(p)


def identity_calibrator(*, training_cutoff=None, label_policy: str = "",
                        training_rows: Sequence[dict] | None = None) -> Calibrator:
    rows = list(training_rows or ())
    return Calibrator(METHOD_IDENTITY, STATUS_FITTED, {}, len(rows), _iso(training_cutoff),
                      _ids_digest(rows) if rows else None,
                      _pred_digest(rows) if rows else None, label_policy, 0,
                      ("no transformation applied; raw probability is the baseline",))


def _iso(moment) -> str | None:
    return moment.isoformat() if moment is not None else None


def _ids_digest(rows: Sequence[dict]) -> str:
    return canonical_digest(sorted(str(r["game_id"]) for r in rows))


def _pred_digest(rows: Sequence[dict]) -> str:
    return canonical_digest(sorted((str(r["game_id"]), round(float(r["p_raw"]), 10)) for r in rows))


def fit_calibrator(method: str, rows: Sequence[dict], *, training_cutoff=None,
                   label_policy: str = "") -> Calibrator:
    if method == METHOD_IDENTITY:
        return identity_calibrator(training_cutoff=training_cutoff, label_policy=label_policy,
                                   training_rows=rows)
    if method == METHOD_PLATT:
        return fit_platt(rows, training_cutoff=training_cutoff, label_policy=label_policy)
    if method == METHOD_TEMPERATURE:
        return fit_temperature(rows, training_cutoff=training_cutoff, label_policy=label_policy)
    if method == METHOD_ISOTONIC:
        return fit_isotonic(rows, training_cutoff=training_cutoff, label_policy=label_policy)
    raise ResearchError("unknown_calibration_method", detail=method)


# ---------------------------------------------------------------------------
# 可靠性诊断
# ---------------------------------------------------------------------------

def _wilson_interval(hits: int, n: int, z: float = 1.959963984540054) -> list[float] | None:
    if n <= 0:
        return None
    phat = hits / n
    denom = 1.0 + z * z / n
    centre = (phat + z * z / (2 * n)) / denom
    margin = z * math.sqrt(phat * (1 - phat) / n + z * z / (4 * n * n)) / denom
    return [round(max(0.0, centre - margin), 6), round(min(1.0, centre + margin), 6)]


def reliability_bins(pairs: Sequence[tuple[float, int]], *, bins: int = DEFAULT_FIXED_BINS,
                     scheme: str = "fixed_width") -> dict:
    """可靠性分箱。``fixed_width`` 等宽；``equal_frequency`` 按预测值分位切分。"""
    pairs = [(float(p), int(y)) for p, y in pairs]
    if not pairs:
        return {"scheme": scheme, "bins": bins, "sample_count": 0, "rows": []}
    if scheme == "fixed_width":
        buckets: list[list[tuple[float, int]]] = [[] for _ in range(bins)]
        for p, y in pairs:
            index = min(bins - 1, max(0, int(p * bins)))
            buckets[index].append((p, y))
        edges = [(i / bins, (i + 1) / bins) for i in range(bins)]
    elif scheme == "equal_frequency":
        ordered = sorted(pairs, key=lambda item: item[0])
        size = max(1, len(ordered) // bins)
        buckets = []
        edges = []
        for index in range(bins):
            start = index * size
            end = len(ordered) if index == bins - 1 else (index + 1) * size
            chunk = ordered[start:end]
            buckets.append(chunk)
            if chunk:
                edges.append((chunk[0][0], chunk[-1][0]))
            else:
                edges.append((None, None))
    else:
        raise ResearchError("unknown_binning_scheme", detail=scheme)

    rows = []
    total = len(pairs)
    ece = 0.0
    for index, bucket in enumerate(buckets):
        low, high = edges[index]
        if not bucket:
            rows.append({"bin_index": index, "probability_lower": low, "probability_upper": high,
                         "sample_count": 0, "predicted_probability_mean": None,
                         "observed_win_rate": None, "calibration_gap": None,
                         "confidence_interval_95": None, "reliable": False})
            continue
        mean_p = sum(p for p, _ in bucket) / len(bucket)
        hits = sum(y for _, y in bucket)
        observed = hits / len(bucket)
        gap = mean_p - observed
        ece += abs(gap) * len(bucket) / total
        rows.append({
            "bin_index": index,
            "probability_lower": round(low, 6) if low is not None else None,
            "probability_upper": round(high, 6) if high is not None else None,
            "sample_count": len(bucket),
            "predicted_probability_mean": round(mean_p, 6),
            "observed_win_rate": round(observed, 6),
            "calibration_gap": round(gap, 6),
            "confidence_interval_95": _wilson_interval(hits, len(bucket)),
            "reliable": len(bucket) >= 30,
        })
    return {
        "scheme": scheme,
        "bins": bins,
        "sample_count": total,
        "expected_calibration_error": round(ece, 6),
        "rows": rows,
        "empty_bin_handling": "empty bins are reported with null values and excluded from ECE",
        "reliable_bin_threshold": 30,
    }


def calibration_slope_intercept(pairs: Sequence[tuple[float, int]]) -> dict:
    """拟合 ``y ~ sigmoid(slope * logit(p) + intercept)``。理想值 (1, 0)。"""
    if not pairs:
        return {"available": False}
    z = [logit(p) for p, _ in pairs]
    y = [int(y) for _, y in pairs]
    if len(set(y)) < 2:
        return {"available": False, "reason": STATUS_SINGLE_CLASS}
    slope, intercept = _fit_logistic_two(z, y)
    return {
        "available": True,
        "calibration_slope": round(slope, 6),
        "calibration_intercept": round(intercept, 6),
        "sample_count": len(pairs),
        "interpretation": ("slope < 1 means predictions are too extreme; slope > 1 means they are "
                           "not extreme enough; judge together with the confidence interval"),
    }


def brier_decomposition(pairs: Sequence[tuple[float, int]], *,
                        bins: int = DEFAULT_FIXED_BINS,
                        use_distinct_values: bool = False) -> dict:
    """Murphy 分解：Brier = Reliability - Resolution + Uncertainty。

    ``use_distinct_values=True`` 时每个不同预测值自成一组，恒等式**精确成立**；
    否则按等宽分箱聚合，恒等式只在箱内预测值恒定时精确，残差如实报告。
    """
    pairs = [(float(p), int(y)) for p, y in pairs]
    n = len(pairs)
    if n == 0:
        return {"available": False}
    base_rate = sum(y for _, y in pairs) / n
    reliability = resolution = 0.0
    buckets: dict[object, list[tuple[float, int]]] = {}
    for p, y in pairs:
        key = p if use_distinct_values else min(bins - 1, max(0, int(p * bins)))
        buckets.setdefault(key, []).append((p, y))
    for bucket in buckets.values():
        mean_p = sum(p for p, _ in bucket) / len(bucket)
        observed = sum(y for _, y in bucket) / len(bucket)
        weight = len(bucket) / n
        reliability += weight * (mean_p - observed) ** 2
        resolution += weight * (observed - base_rate) ** 2
    uncertainty = base_rate * (1 - base_rate)
    brier_value = sum(brier(p, y) for p, y in pairs) / n
    reconstructed = reliability - resolution + uncertainty
    return {
        "available": True,
        "sample_count": n,
        "grouping": "distinct_prediction_values" if use_distinct_values else f"fixed_width_{bins}_bins",
        "bins": None if use_distinct_values else bins,
        "distinct_groups": len(buckets) if use_distinct_values else None,
        "brier_score": round(brier_value, 6),
        "reliability": round(reliability, 6),
        "resolution": round(resolution, 6),
        "uncertainty": round(uncertainty, 6),
        "reconstructed_brier": round(reconstructed, 6),
        "identity_residual": round(brier_value - reconstructed, 9),
        "identity_exact": abs(brier_value - reconstructed) < 1e-9,
        "note": ("reliability is the calibration component, resolution is the discrimination "
                 "component; the identity is exact only when predictions are constant within a group"),
    }


def auc_score(pairs: Sequence[tuple[float, int]]) -> dict:
    """秩统计 AUC（Mann-Whitney），并列按 0.5 计。"""
    pairs = [(float(p), int(y)) for p, y in pairs]
    positives = [p for p, y in pairs if y == 1]
    negatives = [p for p, y in pairs if y == 0]
    if not positives or not negatives:
        return {"available": False, "reason": STATUS_SINGLE_CLASS}
    ordered = sorted(pairs, key=lambda item: item[0])
    ranks: dict[int, float] = {}
    index = 0
    while index < len(ordered):
        end = index
        while end + 1 < len(ordered) and ordered[end + 1][0] == ordered[index][0]:
            end += 1
        average_rank = (index + end) / 2.0 + 1.0
        for position in range(index, end + 1):
            ranks[position] = average_rank
        index = end + 1
    rank_sum = 0.0
    for position, (_, y) in enumerate(ordered):
        if y == 1:
            rank_sum += ranks[position]
    n_pos, n_neg = len(positives), len(negatives)
    auc = (rank_sum - n_pos * (n_pos + 1) / 2.0) / (n_pos * n_neg)
    return {"available": True, "auc": round(auc, 6), "positives": n_pos, "negatives": n_neg}


def evaluate_probabilities(pairs: Sequence[tuple[float, int]], *,
                           fixed_bins: int = DEFAULT_FIXED_BINS,
                           equal_frequency_bins: int = DEFAULT_EQUAL_FREQUENCY_BINS) -> dict:
    """一次性给出概率质量的全部指标。"""
    pairs = [(float(p), int(y)) for p, y in pairs]
    n = len(pairs)
    if n == 0:
        return {"sample_count": 0}
    fixed = reliability_bins(pairs, bins=fixed_bins, scheme="fixed_width")
    equal = reliability_bins(pairs, bins=equal_frequency_bins, scheme="equal_frequency")
    hits = sum(1 for p, y in pairs if (p > 0.5) == (y == 1))
    return {
        "sample_count": n,
        "accuracy": round(hits / n, 6),
        "brier_score": round(sum(brier(p, y) for p, y in pairs) / n, 6),
        "log_loss": round(sum(log_loss(p, y) for p, y in pairs) / n, 6),
        "ece_fixed_width": fixed["expected_calibration_error"],
        "ece_equal_frequency": equal["expected_calibration_error"],
        "reliability_fixed_width": fixed,
        "reliability_equal_frequency": equal,
        "calibration_diagnostics": calibration_slope_intercept(pairs),
        "brier_decomposition": brier_decomposition(pairs, bins=fixed_bins),
        "brier_decomposition_exact": brier_decomposition(pairs, use_distinct_values=True),
        "discrimination": auc_score(pairs),
        "mean_predicted_probability": round(sum(p for p, _ in pairs) / n, 6),
        "observed_home_win_rate": round(sum(y for _, y in pairs) / n, 6),
    }


# ---------------------------------------------------------------------------
# 不确定性
# ---------------------------------------------------------------------------

def paired_day_block_bootstrap(raw: Sequence[dict], calibrated: Sequence[dict], *,
                               iterations: int = BOOTSTRAP_ITERATIONS,
                               seed: int = BOOTSTRAP_SEED) -> dict:
    """按北京比赛日整块重采样，比较原始与校准后的 Brier / LogLoss。"""
    if len(raw) != len(calibrated):
        raise ResearchError("bootstrap_row_count_mismatch")
    if not raw:
        return {"iterations": 0}
    by_day: dict[str, list[tuple[dict, dict]]] = {}
    for left, right in zip(raw, calibrated):
        if left["game_id"] != right["game_id"]:
            raise ResearchError("bootstrap_pairing_mismatch", detail=str(left["game_id"]))
        by_day.setdefault(left["beijing_date"], []).append((left, right))
    days = sorted(by_day)
    rng = __import__("random").Random(seed)
    brier_diff, logloss_diff = [], []
    for _ in range(iterations):
        draw = [days[rng.randrange(len(days))] for _ in range(len(days))]
        raw_b = cal_b = raw_l = cal_l = 0.0
        n = 0
        for day in draw:
            for left, right in by_day[day]:
                y = int(left["y"])
                raw_b += brier(left["p"], y)
                cal_b += brier(right["p"], y)
                raw_l += log_loss(left["p"], y)
                cal_l += log_loss(right["p"], y)
                n += 1
        if n:
            brier_diff.append(cal_b / n - raw_b / n)
            logloss_diff.append(cal_l / n - raw_l / n)

    def _ci(values: list[float]) -> list[float] | None:
        if not values:
            return None
        ordered = sorted(values)
        return [round(ordered[int(0.025 * len(ordered))], 6),
                round(ordered[min(len(ordered) - 1, int(0.975 * len(ordered)))], 6)]

    return {
        "iterations": iterations,
        "seed": seed,
        "resampling_unit": "beijing_date_block",
        "distinct_day_blocks": len(days),
        "paired_rows": len(raw),
        "brier_difference_ci95": _ci(brier_diff),
        "log_loss_difference_ci95": _ci(logloss_diff),
        "sign_convention": "calibrated minus raw; negative means calibration is better",
        "note": ("day-block resampling keeps same-day correlation inside a block; team-level "
                 "correlation is still not modelled"),
    }


# ---------------------------------------------------------------------------
# OOF 数据集
# ---------------------------------------------------------------------------

PARAMETER_FREE_MODELS = ("elo_probability", "production_margin_1")


def _predict_raw(model_id: str, row: dict) -> float | None:
    from research.models import production_margin_1

    if model_id == "elo_probability":
        return row["features"].get("elo_home_win_probability")
    if model_id == "production_margin_1":
        result = production_margin_1(row)
        return None if result is None else result["p_home"]
    if model_id == "constant_half":
        return 0.5
    raise ResearchError("model_not_calibratable", detail=model_id)


def build_oof_dataset(rows: Sequence[dict], manifest: dict, *, model_id: str,
                      min_train_rows: int = MIN_ROWS_FOR_CALIBRATION) -> dict:
    """在 development 内构建按时间推进的 OOF 概率预测。

    无参数模型（Elo / 生产模型）的预测是特征的确定性函数，从未见过任何标签，
    因此每条预测天然 out-of-sample；有参数模型才需要真正的训练/预测切分。
    """
    from research.backtest import assign_windows, eligible_training_rows

    windows = assign_windows(rows, manifest)
    development = windows["development"]
    by_month: dict[str, list[dict]] = {}
    for row in development:
        by_month.setdefault(str(row["game"]["beijing_date"])[:7], []).append(row)
    months = sorted(by_month)

    blocks = []
    oof_rows: list[dict] = []
    for index, month in enumerate(months):
        block_rows = by_month[month]
        if index == 0:
            blocks.append({
                "block_id": f"block-{index + 1}",
                "month": month,
                "role": "WARMUP_NO_PRIOR_OOF",
                "rows": len(block_rows),
                "training_rows": 0,
                "training_cutoff": None,
                "training_game_ids_digest": None,
                "oof_rows": 0,
            })
            continue
        prior = [r for m in months[:index] for r in by_month[m]]
        cutoff = min(parse_aware(r["temporal"]["feature_as_of"]) for r in block_rows)
        usable, blocked = eligible_training_rows(prior, cutoff)
        if len(usable) < min_train_rows:
            blocks.append({
                "block_id": f"block-{index + 1}",
                "month": month,
                "role": "SKIPPED_INSUFFICIENT_TRAINING",
                "rows": len(block_rows),
                "training_rows": len(usable),
                "training_cutoff": cutoff.isoformat(),
                "training_game_ids_digest": None,
                "oof_rows": 0,
            })
            continue
        digest = canonical_digest(sorted(r["game"]["provider_game_id"] for r in usable))
        emitted = 0
        for row in block_rows:
            p = _predict_raw(model_id, row)
            if p is None:
                continue
            oof_rows.append({
                "game_id": row["game"]["provider_game_id"],
                "beijing_date": row["game"]["beijing_date"],
                "feature_as_of": row["temporal"]["feature_as_of"],
                "result_available_at": row["temporal"]["result_available_at"],
                "block_id": f"block-{index + 1}",
                "month": month,
                "model_id": model_id,
                "p_raw": round(float(p), 10),
                "y": int(row["labels"]["home_win"]),
                "oof_basis": ("PARAMETER_FREE_MODEL_NO_LABEL_EXPOSURE"
                              if model_id in PARAMETER_FREE_MODELS
                              else "TRAINED_ON_PRIOR_BLOCKS_ONLY"),
                "training_cutoff": cutoff.isoformat(),
                "training_rows": len(usable),
                "training_game_ids_digest": digest,
                "blocked_training_rows": len(blocked),
            })
            emitted += 1
        blocks.append({
            "block_id": f"block-{index + 1}",
            "month": month,
            "role": "OOF",
            "rows": len(block_rows),
            "training_rows": len(usable),
            "training_cutoff": cutoff.isoformat(),
            "training_game_ids_digest": digest,
            "oof_rows": emitted,
        })

    oof_rows.sort(key=lambda r: (r["feature_as_of"], r["game_id"]))
    return {
        "dataset_kind": "BASKETBALL_OOF_CALIBRATION_DATASET",
        "model_id": model_id,
        "blocks": blocks,
        "oof_rows": oof_rows,
        "oof_row_count": len(oof_rows),
        "warmup_blocks": [b["block_id"] for b in blocks if b["role"] != "OOF"],
        "oof_block_ids": [b["block_id"] for b in blocks if b["role"] == "OOF"],
        "oof_prediction_digest": canonical_digest(
            sorted((r["game_id"], round(r["p_raw"], 10)) for r in oof_rows)),
        "duplicate_game_ids": _duplicates([r["game_id"] for r in oof_rows]),
        "production_store_write": False,
    }


def _duplicates(values: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    dupes: set[str] = set()
    for value in values:
        if value in seen:
            dupes.add(value)
        seen.add(value)
    return sorted(dupes)


# ---------------------------------------------------------------------------
# 校准走查
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CalibrationWindow:
    window_id: str
    month: str
    training_months: tuple[str, ...]
    training_rows: int
    evaluation_rows: int

    def as_dict(self) -> dict:
        return {
            "window_id": self.window_id,
            "month": self.month,
            "training_months": list(self.training_months),
            "training_rows": self.training_rows,
            "evaluation_rows": self.evaluation_rows,
        }


def build_calibration_windows(oof_rows: Sequence[dict]) -> list[CalibrationWindow]:
    """按 OOF 月份构造扩张窗口校准序列；第一个 OOF 月份是 warm-up。"""
    months = sorted({r["month"] for r in oof_rows})
    windows = []
    for index, month in enumerate(months):
        training_months = tuple(months[:index])
        training_rows = sum(1 for r in oof_rows if r["month"] in training_months)
        evaluation_rows = sum(1 for r in oof_rows if r["month"] == month)
        windows.append(CalibrationWindow(
            window_id=f"window-{index + 1}", month=month,
            training_months=training_months,
            training_rows=training_rows, evaluation_rows=evaluation_rows))
    return windows


def _window_pairs(rows: Sequence[dict], *, key: str) -> list[tuple[float, int]]:
    return [(float(r[key]), int(r["y"])) for r in rows]


def run_calibration_study(oof_rows: Sequence[dict], *, model_id: str,
                          methods: Sequence[str] = ALL_METHODS,
                          label_policy: str = "result_available_at < calibration_training_cutoff") -> dict:
    """在 OOF 数据上做时间滚动校准，并给出方法比较。"""
    windows = build_calibration_windows(oof_rows)
    by_month: dict[str, list[dict]] = {}
    for row in oof_rows:
        by_month.setdefault(row["month"], []).append(row)

    method_results: dict[str, dict] = {}
    for method in methods:
        per_window = []
        pooled_raw: list[dict] = []
        pooled_cal: list[dict] = []
        for window in windows:
            evaluation_rows = by_month[window.month]
            if not window.training_months:
                calibrator = fit_calibrator(method, [], training_cutoff=None,
                                            label_policy=label_policy)
                status = STATUS_WARMUP
            else:
                training_rows = [r for r in oof_rows if r["month"] in window.training_months]
                cutoff = min(parse_aware(r["feature_as_of"]) for r in evaluation_rows)
                eligible = [r for r in training_rows
                            if parse_aware(r["result_available_at"]) < cutoff]
                calibrator = fit_calibrator(method, eligible, training_cutoff=cutoff,
                                            label_policy=label_policy)
                status = calibrator.status
            calibrated = [{"game_id": r["game_id"], "beijing_date": r["beijing_date"],
                           "p": calibrator.apply(r["p_raw"]), "y": int(r["y"])}
                          for r in evaluation_rows]
            raw = [{"game_id": r["game_id"], "beijing_date": r["beijing_date"],
                    "p": r["p_raw"], "y": int(r["y"])} for r in evaluation_rows]
            entry = {
                "window": window.as_dict(),
                "calibration_status": status,
                "calibrator": calibrator.as_dict(),
                "raw": evaluate_probabilities(_window_pairs(raw, key="p")),
                "calibrated": evaluate_probabilities(_window_pairs(calibrated, key="p")),
            }
            if window.training_months:
                pooled_raw.extend(raw)
                pooled_cal.extend(calibrated)
            per_window.append(entry)

        pooled = {
            "evaluated_windows": [e["window"]["window_id"] for e in per_window
                                  if e["window"]["training_months"]],
            "raw": evaluate_probabilities(_window_pairs(pooled_raw, key="p")),
            "calibrated": evaluate_probabilities(_window_pairs(pooled_cal, key="p")),
        }
        pooled["delta"] = _metric_delta(pooled["raw"], pooled["calibrated"])
        pooled["bootstrap"] = paired_day_block_bootstrap(pooled_raw, pooled_cal) if pooled_raw else {}
        method_results[method] = {"per_window": per_window, "pooled": pooled}

    selection = select_calibration_method(method_results)
    return {
        "model_id": model_id,
        "windows": [w.as_dict() for w in windows],
        "methods": method_results,
        "selection": selection,
        "label_availability_policy": label_policy,
    }


def _metric_delta(raw: dict, calibrated: dict) -> dict:
    def _diff(key):
        left, right = raw.get(key), calibrated.get(key)
        if left is None or right is None:
            return None
        return round(right - left, 6)

    return {
        "brier_delta": _diff("brier_score"),
        "log_loss_delta": _diff("log_loss"),
        "ece_fixed_width_delta": _diff("ece_fixed_width"),
        "ece_equal_frequency_delta": _diff("ece_equal_frequency"),
        "accuracy_delta": _diff("accuracy"),
        "sign_convention": "calibrated minus raw; negative is better for losses and ECE",
    }


#: 复杂度排序：并列时优先低复杂度。
METHOD_COMPLEXITY = {METHOD_IDENTITY: 0, METHOD_TEMPERATURE: 1, METHOD_PLATT: 2, METHOD_ISOTONIC: 3}


def select_calibration_method(method_results: dict) -> dict:
    """预先声明的方法选择规则（不看 ECE 单一指标，也不看 validation）。

    - 判为「改善」必须同时满足：pooled Brier 与 LogLoss 都低于 identity，
      且在多数已评估窗口内 Brier 与 LogLoss 都不变差；
    - 在满足条件的方案中取 pooled Brier 最低者，并列时取复杂度更低者；
    - 没有任何方案满足条件时保留 identity。
    """
    baseline = method_results.get(METHOD_IDENTITY)
    if baseline is None:
        raise ResearchError("identity_baseline_missing")
    base_pooled = baseline["pooled"]

    candidates = []
    for method, result in method_results.items():
        if method == METHOD_IDENTITY:
            continue
        pooled = result["pooled"]
        raw_brier = base_pooled["raw"]["brier_score"]
        raw_ll = base_pooled["raw"]["log_loss"]
        cal_brier = pooled["calibrated"]["brier_score"]
        cal_ll = pooled["calibrated"]["log_loss"]
        improved_both = cal_brier < raw_brier and cal_ll < raw_ll
        window_wins = 0
        evaluated = 0
        for window in result["per_window"]:
            if not window["window"]["training_months"]:
                continue
            evaluated += 1
            if (window["calibrated"]["brier_score"] <= window["raw"]["brier_score"]
                    and window["calibrated"]["log_loss"] <= window["raw"]["log_loss"]):
                window_wins += 1
        stable = evaluated > 0 and window_wins >= (evaluated // 2 + 1)
        candidates.append({
            "method": method,
            "improves_brier_and_log_loss": improved_both,
            "window_wins": window_wins,
            "windows_evaluated": evaluated,
            "temporally_stable": stable,
            "eligible": improved_both and stable,
            "pooled_brier": cal_brier,
            "pooled_log_loss": cal_ll,
            "pooled_ece_fixed": pooled["calibrated"]["ece_fixed_width"],
        })

    eligible = [c for c in candidates if c["eligible"]]
    if eligible:
        eligible.sort(key=lambda c: (c["pooled_brier"],
                                     METHOD_COMPLEXITY.get(c["method"], 99)))
        best = eligible[0]["method"]
        reason = ("pooled Brier and LogLoss both improve over identity and the improvement holds in "
                  "the majority of calibration windows")
    else:
        best = METHOD_IDENTITY
        reason = ("no method improves both Brier and LogLoss with temporal stability; raw probability "
                  "is retained")
    return {
        "selected_method": best,
        "selection_rule": ("requires pooled Brier AND LogLoss improvement plus majority-window "
                           "stability; ties broken by lower complexity; ECE alone never decides"),
        "selection_scope": "development OOF windows only",
        "validation_used_for_selection": False,
        "candidates": candidates,
        "reason": reason,
    }


# ---------------------------------------------------------------------------
# 原始概率完整性审计
# ---------------------------------------------------------------------------

def audit_raw_probabilities(oof_rows: Sequence[dict]) -> dict:
    values = [float(r["p_raw"]) for r in oof_rows]
    if not values:
        return {"available": False}
    distinct = sorted(set(values))
    counts: dict[float, int] = {}
    for value in values:
        counts[value] = counts.get(value, 0) + 1
    exact_zero = sum(1 for v in values if v == 0.0)
    exact_one = sum(1 for v in values if v == 1.0)
    out_of_range = sum(1 for v in values if not 0.0 <= v <= 1.0)
    most_common = max(counts.values())
    return {
        "available": True,
        "sample_count": len(values),
        "min": round(min(values), 10),
        "max": round(max(values), 10),
        "mean": round(sum(values) / len(values), 10),
        "distinct_values": len(distinct),
        "exact_zero": exact_zero,
        "exact_one": exact_one,
        "out_of_range": out_of_range,
        "max_duplicate_count": most_common,
        "duplicate_ratio": round(1.0 - len(distinct) / len(values), 6),
        "quantised_grid": _infer_grid(distinct),
        "clipped_for_logit": sum(1 for v in values if clip_probability(v)[1]),
        "note": ("raw probabilities are audited as-is; nothing is smoothed, hidden or removed "
                 "before evaluation"),
    }


def _infer_grid(distinct: Sequence[float]) -> dict:
    if len(distinct) < 3:
        return {"detected": False}
    steps = [round(b - a, 10) for a, b in zip(distinct, distinct[1:])]
    smallest = min(s for s in steps if s > 0) if any(s > 0 for s in steps) else None
    if smallest is None:
        return {"detected": False}
    multiples = all(abs(round(s / smallest) - s / smallest) < 1e-6 for s in steps)
    return {
        "detected": multiples and smallest >= 0.009,
        "smallest_step": smallest,
        "interpretation": ("a step near 0.01 means integer-percent output (production model)" if
                           multiples and 0.009 <= smallest <= 0.011 else "continuous-valued"),
    }
