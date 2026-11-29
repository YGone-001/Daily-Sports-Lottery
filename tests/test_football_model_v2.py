# -*- coding: utf-8 -*-
"""Football V2 shadow candidate: causality, determinism, boundary and purity tests.

Phase 6-B established the candidate; Phase 6-C Workstream A adds the causal
integrity regressions required by the mission:
    MIXED_TIMEZONE_NO_FUTURE_LEAKAGE / UTC_OFFSET_EQUIVALENCE /
    MALFORMED_TIME_REJECTED / NAIVE_TIME_REJECTED /
    SETTLEMENT_AT_CUTOFF_EXCLUDED / POST_KICKOFF_PREDICTION_REJECTED /
    SELF_RESULT_EXCLUDED / DUPLICATE_PHYSICAL_EVENT_NOT_COUNTED /
    FINAL_SCORE_PROVENANCE_VERIFIED / INVALID_NUMERIC_INPUT_REJECTED /
    EXTREME_LAMBDA_SCALING_VALIDATED / INPUT_ORDER_INDEPENDENT

All tests use synthetic fixtures; no production store is read or written.
"""
from __future__ import annotations

import math

import pytest

from models.football_model_v2 import (
    GLOBAL_TOTAL_GOALS_PRIOR,
    LAPLACE_ALPHA,
    MODEL_NAME,
    MODEL_VERSION,
    ContributorIntegrityError,
    InvalidNumericInputError,
    TemporalIntegrityError,
    league_environment_prior,
    parse_causal_datetime,
    physical_event_key,
    predict_v2_probabilities,
    prepare_walk_forward_rows,
    walk_forward_v2,
)


def _row(mid, league="联赛A", gen="2026-01-05T10:00:00+08:00", settled="2026-01-06T22:00:00+08:00",
         kickoff="2026-01-05T15:00:00+08:00", lam_h=1.4, lam_a=1.2, actual="home_win",
         home="球队甲", away="球队乙", score=(2, 1)):
    row = {
        "match_id": mid, "league": league,
        "prediction_generated_at": gen, "settled_at": settled, "kickoff_at": kickoff,
        "expected_score_data": {"expected_goals": {"home": lam_h, "away": lam_a}},
        "actual_outcome": actual,
        "model_probabilities": {"home_win": 40, "draw": 28, "away_win": 32},
        "home_team": home, "away_team": away,
    }
    if score is not None:
        row["final_score"] = {"home": score[0], "away": score[1]}
    return row


def _prior_of(results, mid):
    return next(r for r in results if r["match_id"] == mid)["prior_observed_matches"]


# ---------------------------------------------------------------------------
# league_environment_prior：显式因果契约
# ---------------------------------------------------------------------------

def test_prior_causality_only_uses_rows_settled_before_as_of():
    history = [
        {"league": "联赛A", "total_goals": 2.0, "match_id": "h1",
         "settled_at": "2026-01-04T22:00:00+08:00"},
        {"league": "联赛A", "total_goals": 6.0, "match_id": "h2",
         "settled_at": "2026-01-04T23:00:00+08:00"},
    ]
    prior = league_environment_prior(
        history, "联赛A", as_of=parse_causal_datetime("2026-01-05T10:00:00+08:00", field="as_of"))
    assert prior["observed_matches"] == 2
    assert math.isclose(prior["smoothed_prior_total_goals"],
                        (2.0 + 6.0 + LAPLACE_ALPHA * GLOBAL_TOTAL_GOALS_PRIOR) / (2 + LAPLACE_ALPHA))


def test_prior_shrinks_to_global_when_empty():
    prior = league_environment_prior([], "联赛B",
                                     as_of=parse_causal_datetime("2026-01-05T10:00:00+08:00",
                                                                 field="as_of"))
    assert prior["observed_matches"] == 0
    assert math.isclose(prior["smoothed_prior_total_goals"], GLOBAL_TOTAL_GOALS_PRIOR)


def test_prior_enforces_causal_boundary_and_rejects_bad_contributors():
    as_of = parse_causal_datetime("2026-01-05T10:00:00+08:00", field="as_of")
    # settled_at == as_of：恰在截点结算 → 拒绝（严格小于）
    with pytest.raises(ContributorIntegrityError):
        league_environment_prior(
            [{"league": "联赛A", "total_goals": 3, "match_id": "h1",
              "settled_at": "2026-01-05T10:00:00+08:00"}], "联赛A", as_of=as_of)
    # settled_at 在 as_of 之后的另一偏移写法（同一时刻不同偏移）→ 同样拒绝
    with pytest.raises(ContributorIntegrityError):
        league_environment_prior(
            [{"league": "联赛A", "total_goals": 3, "match_id": "h1",
              "settled_at": "2026-01-05T02:00:00+00:00"}], "联赛A", as_of=as_of)
    # naive settled_at → 拒绝
    with pytest.raises(TemporalIntegrityError):
        league_environment_prior(
            [{"league": "联赛A", "total_goals": 3, "match_id": "h1",
              "settled_at": "2026-01-04T22:00:00"}], "联赛A", as_of=as_of)
    # 非整数 / 负数总进球 → 拒绝
    for bad in (2.5, -1):
        with pytest.raises(ContributorIntegrityError):
            league_environment_prior(
                [{"league": "联赛A", "total_goals": bad, "match_id": "h1",
                  "settled_at": "2026-01-04T22:00:00+08:00"}], "联赛A", as_of=as_of)
    # naive as_of → 拒绝
    with pytest.raises(TemporalIntegrityError):
        league_environment_prior([], "联赛A", as_of=__import__("datetime").datetime(2026, 1, 5))


# ---------------------------------------------------------------------------
# predict_v2_probabilities：缩放与数值输入完整性
# ---------------------------------------------------------------------------

def test_predict_scales_total_toward_prior_and_keeps_ratio():
    v2 = predict_v2_probabilities(1.4, 1.2, 2.6)
    assert math.isclose(v2["scaled_lambda_home"] + v2["scaled_lambda_away"], 2.6, rel_tol=1e-9)
    ratio_before = 1.4 / 1.2
    ratio_after = v2["scaled_lambda_home"] / v2["scaled_lambda_away"]
    assert math.isclose(ratio_before, ratio_after, rel_tol=1e-9)
    assert v2["ratio_preserved"] is True
    assert v2["scaling_note"] == "RATIO_PRESERVED"
    s = v2["home_win"] + v2["draw"] + v2["away_win"]
    assert abs(s - 1.0) < 1e-9
    assert v2["home_win"] > 0 and v2["draw"] > 0 and v2["away_win"] > 0


def test_predict_scale_factor_is_bounded():
    extreme = predict_v2_probabilities(1.4, 1.2, 100.0)
    assert extreme["scale_factor"] <= 2.0
    tiny = predict_v2_probabilities(1.4, 1.2, 0.01)
    assert tiny["scale_factor"] >= 0.5


def test_predict_documents_ratio_limitation_when_side_cap_binds():
    """单侧 λ 触界：输出显式携带 ratio_preserved=False（局限被文档化，不改数学）。"""
    # 极不对称 λ：缩放后主队侧触 6.0 上限、客队侧不触 → 等比关系被破坏
    v2 = predict_v2_probabilities(5.5, 0.2, 2 * 2.7)
    assert v2["scaled_lambda_home"] <= 6.0 and v2["scaled_lambda_away"] <= 6.0
    if v2["scaled_lambda_home"] == 6.0 and v2["scaled_lambda_away"] < 6.0:
        assert v2["ratio_preserved"] is False
        assert v2["scaling_note"] == "PER_SIDE_CAP_BOUND_RATIO_ADJUSTED"
    # 输出概率仍合法
    s = v2["home_win"] + v2["draw"] + v2["away_win"]
    assert abs(s - 1.0) < 1e-9


def test_predict_rejects_invalid_numeric_input():
    """NaN / inf / ≤0 / 非数值 / bool 一律拒绝，绝不静默截断。"""
    for bad in (float("nan"), float("inf"), float("-inf"), 0, -1.5, "1.4", None, True):
        with pytest.raises(InvalidNumericInputError):
            predict_v2_probabilities(bad, 1.2, 2.7)
        with pytest.raises(InvalidNumericInputError):
            predict_v2_probabilities(1.4, bad, 2.7)
        with pytest.raises(InvalidNumericInputError):
            predict_v2_probabilities(1.4, 1.2, bad)


def test_probabilities_are_deterministic_and_odds_free():
    a = predict_v2_probabilities(1.4, 1.2, 2.7)
    b = predict_v2_probabilities(1.4, 1.2, 2.7)
    assert a == b
    # 模块不包含任何赔率输入：签名层面没有 odds 参数（纯模型边界）
    import inspect
    assert "odds" not in inspect.signature(predict_v2_probabilities).parameters


# ---------------------------------------------------------------------------
# prepare_walk_forward_rows：fail-closed 排除
# ---------------------------------------------------------------------------

def test_prepare_walk_forward_excludes_rows_with_missing_features():
    rows = [_row("m1"), {"match_id": "m2", "league": "联赛A"},  # 缺 λ/时间/比分/球队
            _row("m3", actual="weird")]
    prepared, diag = prepare_walk_forward_rows(rows)
    assert len(prepared) == 1
    assert diag["scorable_rows"] == 1
    assert diag["excluded_rows"] == 2
    assert diag["exclusion_reasons"].get("MISSING_OR_UNKNOWN_ACTUAL_OUTCOME") == 1


def test_prepare_rejects_malformed_and_naive_times():
    base = _row("m1")
    bad_malformed = dict(base, match_id="m2",
                         prediction_generated_at="not-a-timestamp")
    bad_naive = dict(base, match_id="m3", prediction_generated_at="2026-01-05T10:00:00")
    bad_naive_settled = dict(base, match_id="m4", settled_at="2026-01-06T22:00:00")
    prepared, diag = prepare_walk_forward_rows([bad_malformed, bad_naive, bad_naive_settled])
    assert len(prepared) == 0
    assert diag["exclusion_reasons"].get("MALFORMED_TIME_REJECTED") == 1
    assert diag["exclusion_reasons"].get("NAIVE_TIME_REJECTED") == 2


def test_prepare_rejects_post_kickoff_prediction_and_chronology_violation():
    # 预测不早于开赛 → POST_KICKOFF_PREDICTION_REJECTED
    post = _row("m1", gen="2026-01-05T16:00:00+08:00", kickoff="2026-01-05T15:00:00+08:00")
    # 预测恰在开赛时刻（不算严格早于）→ 同样拒绝
    at_kickoff = _row("m2", gen="2026-01-05T15:00:00+08:00", kickoff="2026-01-05T15:00:00+08:00")
    # 结算早于开赛（时序不可辩护）→ CHRONOLOGY_VIOLATION
    early_settle = _row("m3", settled="2026-01-05T14:00:00+08:00",
                        kickoff="2026-01-05T15:00:00+08:00")
    prepared, diag = prepare_walk_forward_rows([post, at_kickoff, early_settle])
    assert len(prepared) == 0
    assert diag["exclusion_reasons"].get("POST_KICKOFF_PREDICTION_REJECTED") == 2
    assert diag["exclusion_reasons"].get("CHRONOLOGY_VIOLATION") == 1


def test_prepare_rejects_incomplete_probability_classes():
    """缺任一类别或非法值 → 拒绝（绝不给缺失类别补 0 冒充完整分布）。"""
    missing_draw = _row("m1")
    missing_draw["model_probabilities"] = {"home_win": 60, "away_win": 40}
    nan_prob = _row("m2")
    nan_prob["model_probabilities"] = {"home_win": 40, "draw": float("nan"), "away_win": 32}
    prepared, diag = prepare_walk_forward_rows([missing_draw, nan_prob])
    assert len(prepared) == 0
    assert diag["exclusion_reasons"].get("INVALID_PROBABILITY_VALUES") == 2


def test_prepare_normalizes_probability_sum_to_one():
    """存储百分比不一定和为 100（38/113 真实行 ≠100）：一律按和归一。"""
    row = _row("m1")
    row["model_probabilities"] = {"home_win": 36, "draw": 30, "away_win": 34}  # 和=100
    row_odd = _row("m2")
    row_odd["model_probabilities"] = {"home_win": 35, "draw": 30, "away_win": 34}  # 和=99
    prepared, _ = prepare_walk_forward_rows([row, row_odd])
    for p in prepared:
        assert math.isclose(sum(p["v1_probabilities"].values()), 1.0, rel_tol=1e-12)


def test_prepare_rows_without_valid_score_remain_scorable_but_not_prior_eligible():
    row_scored = _row("m1", score=None)           # 缺 final_score：可评分、不入先验
    row_bad = _row("m2", score=(2, -1))           # 非法比分：可评分、不入先验
    row_float = _row("m3", score=(2.5, 1))        # 小数比分：非法，不入先验
    prepared, diag = prepare_walk_forward_rows([row_scored, row_bad, row_float])
    assert diag["scorable_rows"] == 3
    assert all(p["prior_eligible"] is False for p in prepared)
    assert diag["exclusion_reasons"].get("PRIOR_SCORE_UNAVAILABLE") == 3


# ---------------------------------------------------------------------------
# walk_forward_v2：混合时区、自斥、物理去重、顺序无关
# ---------------------------------------------------------------------------

def test_walk_forward_mixed_timezone_no_future_leakage():
    """字符串序 ≠ 时间序：+08:00 深夜结算（实际 UTC 更晚）绝不提前入池。"""
    # m1 结算 2026-11-02T01:00+08:00 == 2026-11-01T17:00Z；m2 预测于
    # 2026-11-01T16:00Z（= 北京 11-02 00:00）。字符串比较把 m1 的 settled 排在
    # m2 的 gen **之后**（"11-02…" > "11-01…"）→ 纯字符串实现会把 m1 视作已
    # 结算而放进 m2 的先验（未来泄漏）；datetime 比较正确地排除它。
    m1 = _row("m1", gen="2026-10-30T10:00:00+08:00",
              settled="2026-11-02T01:00:00+08:00", kickoff="2026-10-30T15:00:00+08:00",
              home="球队甲", away="球队乙")
    m2 = _row("m2", gen="2026-11-01T16:00:00+00:00",
              settled="2026-11-04T22:00:00+08:00", kickoff="2026-11-01T19:00:00+00:00",
              home="球队丙", away="球队丁")
    results, diag = walk_forward_v2([m1, m2])
    assert diag["excluded_rows"] == 0
    assert _prior_of(results, "m2") == 0  # m1 实际结算晚于 m2 预测 → 不可见
    # 反向证据：m2 结算后再过一天，m1…m2 都可见（时序推进正常）
    m3 = _row("m3", gen="2026-11-06T10:00:00+08:00",
              settled="2026-11-07T22:00:00+08:00", kickoff="2026-11-06T15:00:00+08:00",
              home="球队戊", away="球队己")
    results3, _ = walk_forward_v2([m1, m2, m3])
    assert _prior_of(results3, "m3") == 2


def test_walk_forward_utc_offset_equivalence_at_cutoff():
    """settled_at 与 gen 为同一时刻的不同偏移写法 → 严格边界排除。"""
    early = _row("m1", gen="2026-01-01T08:00:00+08:00", kickoff="2026-01-01T08:30:00+08:00",
                 settled="2026-01-01T09:00:00+08:00", home="球队甲", away="球队乙")
    # m2 gen 与 m1 settled 同一时刻（09:00+08 == 01:00Z）→ 严格边界，见不到
    m2 = _row("m2", gen="2026-01-01T01:00:00+00:00",
              settled="2026-01-05T22:00:00+08:00", kickoff="2026-01-01T05:00:00+00:00",
              home="球队丙", away="球队丁")
    results, _ = walk_forward_v2([early, m2])
    assert _prior_of(results, "m2") == 0
    # 晚 1 微秒的等价时刻即可见（严格小于的另一侧）
    m3 = _row("m3", gen="2026-01-01T01:00:00.000001+00:00",
              settled="2026-01-05T22:00:00+08:00", kickoff="2026-01-01T05:00:00+00:00",
              home="球队戊", away="球队己")
    results3, _ = walk_forward_v2([early, m3])
    assert _prior_of(results3, "m3") == 1


def test_walk_forward_never_uses_self_or_future_results():
    rows = [
        _row("m1", gen="2026-01-05T10:00:00+08:00", settled="2026-01-06T22:00:00+08:00",
             kickoff="2026-01-05T15:00:00+08:00", home="球队甲", away="球队乙"),
        _row("m2", gen="2026-01-05T11:00:00+08:00", settled="2026-01-06T23:00:00+08:00",
             kickoff="2026-01-05T16:00:00+08:00", home="球队丙", away="球队丁"),
        _row("m3", gen="2026-01-08T10:00:00+08:00", settled="2026-01-09T22:00:00+08:00",
             kickoff="2026-01-08T15:00:00+08:00", home="球队戊", away="球队己"),
    ]
    results, diag = walk_forward_v2(rows)
    assert diag["excluded_rows"] == 0
    by_id = {r["match_id"]: r for r in results}
    # m1 / m2 预测时无任何已结算历史
    assert by_id["m1"]["prior_observed_matches"] == 0
    assert by_id["m2"]["prior_observed_matches"] == 0
    # m3 只能看到 m1、m2（两者都在 m3 预测前结算）
    assert by_id["m3"]["prior_observed_matches"] == 2
    assert sorted(by_id["m3"]["prior_contributor_ids"]) == ["m1", "m2"]
    # 顺序无关性
    results_rev, _ = walk_forward_v2(list(reversed(rows)))
    assert {r["match_id"]: r["prior_observed_matches"] for r in results_rev} == \
        {r["match_id"]: r["prior_observed_matches"] for r in results}


def test_walk_forward_self_result_excluded():
    """目标行自己的结果（含其重复孪生）绝不进入自己的先验。

    时序不变式：gen < kickoff < settled ⇒ 同一物理事件（同 kickoff）的结算
    时刻必然晚于该事件任何合法赛前预测时刻——「先验包含自身结果」在合法
    输入上不可构造；任何能看到孪生结算的行必然已是赛后代（被
    POST_KICKOFF_PREDICTION_REJECTED 排除）。物理键自斥保留为纵深防御。
    """
    twin_a = _row("dup-a", gen="2026-01-05T10:00:00+08:00", settled="2026-01-06T22:00:00+08:00",
                  kickoff="2026-01-05T15:00:00+08:00", score=(2, 1),
                  home="球队甲", away="球队乙")
    # 若 dup-b 的 gen 晚到能看到 dup-a 的结算（01-06 22:00），它必然已越过
    # 自己的开赛时刻（01-05 15:00）→ 被拒绝，绝不会被当作合法赛前预测评分。
    post_twin = _row("dup-b", gen="2026-01-07T11:00:00+08:00", settled="2026-01-08T23:00:00+08:00",
                     kickoff="2026-01-05T15:00:00+08:00", score=(2, 1),
                     home="球队甲", away="球队乙")
    results, diag = walk_forward_v2([twin_a, post_twin])
    assert _prior_of(results, "dup-a") == 0
    assert "dup-b" not in {r["match_id"] for r in results}
    assert diag["exclusion_reasons"].get("POST_KICKOFF_PREDICTION_REJECTED") == 1
    # 对照：无关第三方（开赛晚于孪生结算）能看到孪生贡献（物理去重只计一次）
    other = _row("m2", gen="2026-01-07T11:00:00+08:00", settled="2026-01-08T23:00:00+08:00",
                 kickoff="2026-01-07T15:00:00+08:00", home="球队丙", away="球队丁")
    results2, _ = walk_forward_v2([twin_a, other])
    assert _prior_of(results2, "m2") == 1


def test_walk_forward_duplicate_physical_event_not_counted():
    """同一物理赛事两条 Canonical 记录：比分一致只计一次；冲突则全部拒绝。"""
    base = dict(kickoff="2026-01-05T15:00:00+08:00")
    hist_a = _row("dup-a", gen="2026-01-05T10:00:00+08:00", settled="2026-01-06T22:00:00+08:00",
                  home="球队甲", away="球队乙", score=(3, 1), **base)
    hist_b = _row("dup-b", gen="2026-01-05T11:00:00+08:00", settled="2026-01-06T23:00:00+08:00",
                  home="球队乙", away="球队甲", score=(1, 3), **base)  # 互换写法，总进球一致
    target = _row("m2", league="联赛A", gen="2026-01-08T10:00:00+08:00",
                  settled="2026-01-09T22:00:00+08:00", kickoff="2026-01-08T15:00:00+08:00")
    results, diag = walk_forward_v2([hist_a, hist_b, target])
    # 一致孪生：只计一次
    assert _prior_of(results, "m2") == 1
    assert diag["duplicate_physical_contributions_suppressed"] >= 1

    # 冲突孪生：总进球不同 → 全部拒绝贡献（不任选）
    conflict_a = _row("cf-a", gen="2026-01-05T10:00:00+08:00", settled="2026-01-06T22:00:00+08:00",
                      home="球队丙", away="球队丁", score=(3, 1))
    conflict_b = _row("cf-b", gen="2026-01-05T11:00:00+08:00", settled="2026-01-06T23:00:00+08:00",
                      home="球队丙", away="球队丁", score=(4, 1))
    target2 = _row("m3", gen="2026-01-08T10:00:00+08:00",
                   settled="2026-01-09T22:00:00+08:00", kickoff="2026-01-08T15:00:00+08:00")
    results2, diag2 = walk_forward_v2([conflict_a, conflict_b, target2])
    assert _prior_of(results2, "m3") == 0
    assert diag2["contributor_rows_suppressed_by_conflict"] == 2


def test_walk_forward_input_order_independent():
    rows = [
        _row(f"m{i}", gen=f"2026-02-0{1 + (i % 3)}T1{i}:00:00+08:00",
             settled=f"2026-02-0{2 + (i % 3)}T2{i}:00:00+08:00",
             kickoff=f"2026-02-0{1 + (i % 3)}T18:00:00+08:00")
        for i in range(1, 9)
    ]
    baseline, diag_base = walk_forward_v2(rows)
    import random
    shuffled = rows[:]
    random.Random(7).shuffle(shuffled)
    again, _ = walk_forward_v2(shuffled)
    key = lambda rs: [(r["match_id"], r["prior_observed_matches"], r["prior_total_goals"],
                       round(r["scale_factor"], 12)) for r in rs]
    assert sorted(key(baseline)) == sorted(key(again))


def test_walk_forward_score_provenance_from_rows_only():
    """总进球只来自行自身 final_score；无调用方注入通道。"""
    import inspect
    assert "final_score_totals" not in inspect.signature(walk_forward_v2).parameters
    rich = _row("m1", score=(4, 2), home="球队甲", away="球队乙")     # 总进球 6
    poor = _row("m2", score=(0, 0), home="球队丙", away="球队丁")     # 总进球 0（合法）
    target = _row("m3", gen="2026-01-08T10:00:00+08:00",
                  settled="2026-01-09T22:00:00+08:00", kickoff="2026-01-08T15:00:00+08:00",
                  home="球队戊", away="球队己")
    results, _ = walk_forward_v2([rich, poor, target])
    row = next(r for r in results if r["match_id"] == "m3")
    assert row["prior_observed_matches"] == 2
    # 先验值反映真实比分（(6+0+α·2.7)/(2+α)），而非占位 λ 和
    expected = (6.0 + 0.0 + LAPLACE_ALPHA * GLOBAL_TOTAL_GOALS_PRIOR) / (2 + LAPLACE_ALPHA)
    assert math.isclose(row["prior_total_goals"], expected, rel_tol=1e-12)


def test_walk_forward_prior_counts_monotonic_per_league():
    rows = [
        _row(f"m{i}", gen=f"2026-03-0{i}T10:00:00+08:00",
             settled=f"2026-03-0{i + 1}T02:00:00+08:00",
             kickoff=f"2026-03-0{i}T15:00:00+08:00",
             home=f"主队{i}", away=f"客队{i}")
        for i in range(1, 6)
    ]
    results, _ = walk_forward_v2(rows)
    counts = [r["prior_observed_matches"] for r in results]
    assert counts == sorted(counts)
    assert counts == [0, 1, 2, 3, 4]


def test_physical_event_key_is_orientation_and_spelling_sensitive():
    """物理键只对可证明的同一书写去重：顺序无关，但拼写变体不去重（不冒折认别名）。"""
    a = physical_event_key("2026-01-05T15:00:00+08:00", "球队甲", "球队乙")
    b = physical_event_key("2026-01-05T15:00:00+08:00", "球队乙", "球队甲")
    assert a == b  # 主客互换 = 同一物理事件（键顺序无关）
    c = physical_event_key("2026-01-05T15:00:00+08:00", "球队甲队", "球队乙")
    assert a != c  # 拼写变体不去重（别名等价必须由人工证据建立）
    d = physical_event_key("2026-01-06T15:00:00+08:00", "球队甲", "球队乙")
    assert a != d  # 不同开赛日 = 不同物理事件


def test_physical_event_key_timezone_equivalence_beijing_date():
    """PHYSICAL_EVENT_TIMEZONE_EQUIVALENCE：同一时刻的不同偏移写法 → 同一北京日。
    绝不用裸字符串切片（UTC 串的 [:10] 会给出错误的分组日）。"""
    # 同一时刻：2026-01-05T07:00Z == 2026-01-05T15:00+08 == 2026-01-05T02:00-05
    a = physical_event_key("2026-01-05T07:00:00+00:00", "球队甲", "球队乙")
    b = physical_event_key("2026-01-05T15:00:00+08:00", "球队甲", "球队乙")
    c = physical_event_key("2026-01-05T02:00:00-05:00", "球队甲", "球队乙")
    assert a == b == c
    # 北京日 = UTC 日 +1 的跨零点实例：UTC 串切片会给出 01-04，北京日是 01-05
    midnight_utc = "2026-01-04T16:30:00+00:00"   # 北京 2026-01-05 00:30
    key = physical_event_key(midnight_utc, "球队甲", "球队乙")
    assert key[0] == "2026-01-05"
    assert key != physical_event_key("2026-01-04T15:00:00+08:00", "球队甲", "球队乙")  # 北京 01-04
    # naive 字符串拒绝（无时区不可归一）
    with pytest.raises(TemporalIntegrityError):
        physical_event_key("2026-01-05T15:00:00", "球队甲", "球队乙")


def test_shadow_version_namespace_is_isolated():
    assert MODEL_VERSION == "football-v2-league-env-shadow"
    assert MODEL_VERSION not in ("football-coldstart-1", "basketball-margin-1")
    assert MODEL_NAME == "elo-poisson-dixon-coles-league-env"
    import config
    assert config.MODEL_VERSIONS["football"] == "football-coldstart-1"
