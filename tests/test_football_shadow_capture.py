# -*- coding: utf-8 -*-
"""Football V2 prospective shadow capture: integrity-gate and lifecycle tests.

Phase 7-A focused integrity regressions (synthetic fixtures, temporary stores,
injected clocks only):
    PER_TARGET_CAPTURE_CLOCK / KICKOFF_CROSSED_DURING_BATCH /
    KICKOFF_CROSSED_BEFORE_ARTIFACT_COMMIT / ORIGINAL_SNAPSHOT_KICKOFF_MISMATCH /
    ORIGINAL_SNAPSHOT_TEAM_DIRECTION_MISMATCH / PHYSICAL_EVENT_TIMEZONE_EQUIVALENCE
    (model-level, see test_football_model_v2) / HISTORICAL_CONTRIBUTOR_CHRONOLOGY /
    FUTURE_CONFLICT_EVIDENCE_NOT_LEAKED / RESEARCH_AND_CAPTURE_CONTRIBUTOR_PARITY /
    ORIGINAL_CONTRIBUTOR_DIGEST_INTEGRITY / INCORRECT_RESULT_FINGERPRINT_REJECTED /
    SETTLEMENT_EVALUATION_MISMATCH_REJECTED / REPEATED_CAPTURE_PRESERVES_ORIGINAL /
    CONFLICTING_RESULT_NO_DUPLICATE_PAIR / ATOMIC_IMMUTABLE_ARTIFACT /
    PROTECTED_OUTPUT_BOUNDARY / CONSISTENT_READ_ONLY_CAPTURE

No production store is read or written; no post-kickoff artifact is ever committed.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from models.football_model_v2 import (
    contributor_evidence_digest,
    walk_forward_v2,
)
from tools import football_shadow_capture as fsc
from utils.daily_loader import override_beijing_now
from utils.settlements import outcome_from_score, result_fingerprint

BEIJING_TZ = timezone(timedelta(hours=8))

GEN = datetime(2026, 4, 1, 12, 0, tzinfo=BEIJING_TZ)          # V1 snapshot time
NOW = datetime(2026, 4, 2, 9, 0, tzinfo=BEIJING_TZ)           # capture time (pre-kickoff)
KICKOFF = datetime(2026, 4, 2, 15, 0, tzinfo=BEIJING_TZ)      # kickoff (after capture)
SETTLED = datetime(2026, 4, 2, 17, 30, tzinfo=BEIJING_TZ)     # settlement time

MATCH_ID = "500l-2026-04-02-9001"
SNAP_ID = "v1-snap-0001"


def _match(mid=MATCH_ID, **over):
    match = {
        "id": mid,
        "sport": "football",
        "league": "联赛T",
        "date": "2026-04-02",
        "time": "15:00",
        "status": "upcoming",
        "home": "球队甲",
        "away": "球队乙",
    }
    match.update(over)
    return match


def _v1_snapshot(**over):
    snap = {
        "snapshot_id": SNAP_ID,
        "match_id": MATCH_ID,
        "model_version": "football-coldstart-1",
        "generated_at": GEN.isoformat(),
        "kickoff_at": KICKOFF.isoformat(),
        "sport": "football",
        "league": "联赛T",
        "home_team": "球队甲",
        "away_team": "球队乙",
        "model_probabilities": {"home_win": 40, "draw": 28, "away_win": 32},
        "expected_score_data": {"expected_goals": {"home": 1.4, "away": 1.2}},
    }
    snap.update(over)
    return snap


def _contrib_row(mid, *, league="联赛T", settled=SETTLED - timedelta(days=3),
                 kickoff=None, prediction=None, score=(2, 1), key_suffix=None):
    kickoff = kickoff or (settled - timedelta(hours=3))
    prediction = prediction or (kickoff - timedelta(hours=2))
    return {
        "evaluation_id": f"eval-{mid}",
        "match_id": mid,
        "sport": "football",
        "league": league,
        "prediction_generated_at": prediction.isoformat(),
        "kickoff_at": kickoff.isoformat(),
        "settled_at": settled.isoformat(),
        "final_score": {"home": score[0], "away": score[1]},
        "result_fingerprint": result_fingerprint({"home": score[0], "away": score[1]}),
        "actual_outcome": outcome_from_score({"home": score[0], "away": score[1]}),
        "home_team": f"历史主{key_suffix or mid[-1]}",
        "away_team": f"历史客{key_suffix or mid[-1]}",
        # walk-forward 目标行所需的预测时刻特征（捕获侧只消费贡献者字段）
        "expected_score_data": {"expected_goals": {"home": 1.4, "away": 1.2}},
        "model_probabilities": {"home_win": 40, "draw": 28, "away_win": 32},
    }


def _settlement(mid, score, *, snapshot_id=SNAP_ID, settled=SETTLED,
                home="球队甲", away="球队乙", suffix=""):
    return {
        "settlement_id": f"settle-{mid}{suffix}",
        "match_id": mid,
        "snapshot_id": snapshot_id,
        "sport": "football",
        "league": "联赛T",
        "home_team": home,
        "away_team": away,
        "final_score": {"home": score[0], "away": score[1]},
        "result_fingerprint": result_fingerprint({"home": score[0], "away": score[1]}),
        "actual_outcome": outcome_from_score({"home": score[0], "away": score[1]}),
        "settled_at": settled.isoformat(),
        "prediction_generated_at": GEN.isoformat(),
        "kickoff_at": KICKOFF.isoformat(),
    }


def _marker(status="COMPLETED", generation=42):
    return {"status": status, "generation": generation, "error": None,
            "schema_version": "1.0.0"}


def _write_store(tmp_path, matches, snapshots, eval_rows, settlements=(),
                 marker=None):
    (tmp_path / "daily_matches.json").write_text(
        json.dumps({"matches": matches, "meta": {}}, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "prediction_snapshots.json").write_text(
        json.dumps({"snapshots": {s["snapshot_id"]: s for s in snapshots}}, ensure_ascii=False),
        encoding="utf-8")
    (tmp_path / "evaluation_rows.json").write_text(
        json.dumps({"rows": {r["evaluation_id"]: r for r in eval_rows}}, ensure_ascii=False),
        encoding="utf-8")
    (tmp_path / "settlements.json").write_text(
        json.dumps({"settlements": {s["settlement_id"]: s for s in settlements}},
                   ensure_ascii=False), encoding="utf-8")
    if marker is None:
        marker = _marker()
    (tmp_path / ".refresh_state.json").write_text(
        json.dumps(marker, ensure_ascii=False), encoding="utf-8")


def _default_store(tmp_path):
    eval_rows = [_contrib_row("h1"), _contrib_row("h2", score=(3, 2)),
                 _contrib_row("h3", score=(2, 2))]
    _write_store(tmp_path, [_match()], [_v1_snapshot()], eval_rows)
    return tmp_path


def _clock(*times):
    """可调用注入时钟（get_beijing_now 只接受 callable/datetime）：按次弹出，
    耗尽后停在最后一个时刻。"""
    seq = list(times)
    holder = {"i": 0}

    def _next():
        i = min(holder["i"], len(seq) - 1)
        holder["i"] += 1
        return seq[i]

    return _next


def _capture(store, *, enable=True, output_dir=None, match_id=None, max_captures=0,
             clock=None):
    args = type("A", (), {
        "data_dir": str(store),
        "output_dir": output_dir or str(store / "captures"),
        "match_id": match_id, "max_captures": max_captures, "enable": enable,
    })()
    ctx = override_beijing_now(clock) if clock is not None else override_beijing_now(NOW)
    with ctx:
        return fsc.cmd_capture(args)


def _evaluate(store, shadow_dir, paired_dir, *, enable=True):
    args = type("A", (), {
        "data_dir": str(store), "shadow_dir": str(shadow_dir),
        "output_dir": str(paired_dir), "enable": enable,
    })()
    with override_beijing_now(NOW):
        return fsc.cmd_evaluate(args)


# ---------------------------------------------------------------------------
# 默认拒绝 / 一致性门（CONSISTENT_READ_ONLY_CAPTURE）
# ---------------------------------------------------------------------------

def test_capture_default_disabled_zero_writes(tmp_path):
    _default_store(tmp_path)
    out = tmp_path / "captures-default"
    result = _capture(tmp_path, enable=False, output_dir=str(out))
    assert result["status"] == "DISABLED_PENDING_AUTHORIZATION"
    assert result["writes_performed"] == 0
    assert not out.exists()


def test_consistent_read_only_capture_and_active_writer_block(tmp_path):
    store = _default_store(tmp_path)
    result = _capture(store)
    assert result["status"] == "CAPTURE_BATCH_COMPLETE"
    assert result["refresh_generation"] == 42
    assert result["protected_stores_unchanged"] is True
    assert result["store_digests_before"] == result["store_digests_after"]

    # 活动写者（IN_PROGRESS）→ 拒绝，零写入
    _write_store(store, [_match()], [_v1_snapshot()],
                 [_contrib_row("h1"), _contrib_row("h2"), _contrib_row("h3")],
                 marker=_marker(status="IN_PROGRESS"))
    blocked = _capture(store)
    assert blocked["status"] == "BLOCKED"
    assert blocked["reason"] == "REFRESH_IN_PROGRESS"

    # 缺标记（不可判定）→ fail closed
    (store / ".refresh_state.json").unlink()
    unverified = _capture(store)
    assert unverified["status"] == "BLOCKED"
    assert unverified["reason"] == "REFRESH_STATE_UNVERIFIABLE_NO_MARKER"


# ---------------------------------------------------------------------------
# 合同字段与逐目标时钟（PER_TARGET_CAPTURE_CLOCK）
# ---------------------------------------------------------------------------

def test_capture_contract_fields_and_metadata_separation(tmp_path):
    store = _default_store(tmp_path)
    result = _capture(store)
    record = json.loads(open(result["targets"][0]["path"], encoding="utf-8").read())
    for key in ("shadow_prediction_id", "canonical_match_id",
                "physical_event_identity_status", "original_v1_snapshot_id",
                "original_v1_snapshot_digest", "original_prediction_generated_at",
                "actual_candidate_generated_at", "kickoff_at", "prediction_cutoff",
                "capture_timing_discrepancy", "candidate_model_version",
                "repository_commit_sha", "candidate_implementation_digest",
                "candidate_configuration_digest", "effective_configuration",
                "prior_contributor_ids", "prior_contributor_digests",
                "prior_contributor_evaluation_ids", "original_lambda_home",
                "original_lambda_away", "scaled_lambda_home", "scaled_lambda_away",
                "v1_probabilities", "v2_probabilities", "artifact_digest"):
        assert key in record, f"missing contract field: {key}"
    # 元数据分离：模块摘要 ≠ 提交身份；配置含 Dixon-Coles 设置与运行时版本
    assert record["candidate_implementation_digest"] != record["repository_commit_sha"]
    assert len(record["repository_commit_sha"]) == 40
    cfg = record["effective_configuration"]
    assert cfg["dixon_coles_rho"] == -0.15 and "python_version" in cfg
    assert cfg["laplace_alpha"] == 1.0 and cfg["global_prior_total_goals"] == 2.7
    assert record["capture_timing_discrepancy"]["classification"] == \
        "SAME_EVIDENCE_CUTOFF_COMPUTED_LATER"
    # 共享截点 = V1 generated_at
    assert record["prediction_cutoff"] == GEN.isoformat()
    assert record["original_snapshot_kickoff_at"] == KICKOFF.isoformat()
    v2 = record["v2_probabilities"]
    assert abs(sum(v2.values()) - 1.0) < 1e-6


def test_per_target_capture_clock(tmp_path):
    """批内每个目标独立取钟：目标间时钟推进 → 两条记录各自保留真实捕获时刻。"""
    store = _default_store(tmp_path)
    second = _match("500l-2026-04-03-9002", date="2026-04-03", time="15:00")
    snapshots = [_v1_snapshot(),
                 _v1_snapshot(snapshot_id="v1-snap-0002", match_id=second["id"],
                              kickoff_at=datetime(2026, 4, 3, 15, 0, tzinfo=BEIJING_TZ).isoformat(),
                              generated_at=GEN.isoformat())]
    _write_store(store, [_match(), second], snapshots,
                 [_contrib_row("h1"), _contrib_row("h2"), _contrib_row("h3")])
    later = NOW + timedelta(hours=1)
    clock = _clock(NOW, NOW, later, later)   # t1 决策+提交，t2 决策+提交
    result = _capture(store, clock=clock)
    assert result["status"] == "CAPTURE_BATCH_COMPLETE"
    assert result["captured_new"] == 2
    r1 = json.loads(open(result["targets"][0]["path"], encoding="utf-8").read())
    r2 = json.loads(open(result["targets"][1]["path"], encoding="utf-8").read())
    assert r1["actual_candidate_generated_at"] == NOW.astimezone(BEIJING_TZ).isoformat()
    assert r2["actual_candidate_generated_at"] == later.astimezone(BEIJING_TZ).isoformat()


def _two_target_store(tmp_path, kickoff2=None):
    store = tmp_path
    k2 = kickoff2 or datetime(2026, 4, 3, 15, 0, tzinfo=BEIJING_TZ)
    second = _match("500l-2026-04-03-9002",
                    date=k2.astimezone(BEIJING_TZ).date().isoformat(),
                    time=k2.astimezone(BEIJING_TZ).strftime("%H:%M"),
                    home="球队丙", away="球队丁")
    snapshots = [_v1_snapshot(),
                 _v1_snapshot(snapshot_id="v1-snap-0002", match_id=second["id"],
                              kickoff_at=k2.isoformat(),
                              generated_at=GEN.isoformat(),
                              home_team="球队丙", away_team="球队丁")]
    _write_store(store, [_match(), second], snapshots,
                 [_contrib_row("h1"), _contrib_row("h2"), _contrib_row("h3")])
    return store, second, k2


def test_kickoff_crossed_during_batch(tmp_path):
    """第一目标有效，第二目标在批处理期间（决策时刻）已越过开赛 → 拒绝零落盘。"""
    store, second, k2 = _two_target_store(
        tmp_path, kickoff2=NOW + timedelta(minutes=30))
    clock = _clock(NOW, NOW,                      # t1 决策 + 提交
                   NOW + timedelta(hours=1))      # t2 决策（已过 t2 开赛）
    result = _capture(store, clock=clock)
    assert result["captured_new"] == 1
    t2 = result["targets"][1]
    assert t2["status"] == "BLOCKED"
    assert t2["reason"] == "KICKOFF_REACHED_BEFORE_CAPTURE"
    assert not (store / "captures" / f"shadow-{t2.get('shadow_prediction_id', 'x')}.json").exists()
    assert len(list((store / "captures").glob("shadow-*.json"))) == 1


def test_kickoff_crossed_before_artifact_commit(tmp_path):
    """决策时仍早于开赛、提交复核时已越过 → 拒绝提交，零落盘。"""
    store, second, k2 = _two_target_store(
        tmp_path, kickoff2=NOW + timedelta(minutes=30))
    clock = _clock(
        NOW, NOW,                                # t1 决策 + 提交
        NOW + timedelta(minutes=10),             # t2 决策（仍早于开赛）
        NOW + timedelta(hours=1),                # t2 提交复核（已越过开赛）
    )
    result = _capture(store, clock=clock)
    assert result["captured_new"] == 1
    t2 = result["targets"][1]
    assert t2["status"] == "BLOCKED"
    assert t2["reason"] == "KICKOFF_CROSSED_BEFORE_ARTIFACT_COMMIT"
    assert t2["decision_at"] == (NOW + timedelta(minutes=10)).astimezone(BEIJING_TZ).isoformat()
    assert len(list((store / "captures").glob("shadow-*.json"))) == 1


# ---------------------------------------------------------------------------
# 快照身份完整性（§3C）
# ---------------------------------------------------------------------------

def test_original_snapshot_kickoff_mismatch_rejected(tmp_path):
    store = _default_store(tmp_path)
    changed = _v1_snapshot(kickoff_at=(KICKOFF + timedelta(hours=1)).isoformat())
    _write_store(store, [_match()], [changed],
                 [_contrib_row("h1"), _contrib_row("h2"), _contrib_row("h3")])
    result = _capture(store)
    assert result["targets"][0]["status"] == "BLOCKED"
    assert result["targets"][0]["reason"] == "ORIGINAL_SNAPSHOT_KICKOFF_MISMATCH"
    assert list((store / "captures").glob("*.json")) == []


def test_original_snapshot_team_direction_mismatch_rejected(tmp_path):
    store = _default_store(tmp_path)
    swapped = _v1_snapshot(home_team="球队乙", away_team="球队甲")
    _write_store(store, [_match()], [swapped],
                 [_contrib_row("h1"), _contrib_row("h2"), _contrib_row("h3")])
    result = _capture(store)
    assert result["targets"][0]["status"] == "BLOCKED"
    assert result["targets"][0]["reason"] == "ORIGINAL_SNAPSHOT_TEAM_DIRECTION_MISMATCH"


def test_snapshot_sport_and_competition_identity_enforced(tmp_path):
    store = _default_store(tmp_path)
    wrong_sport = _v1_snapshot(sport="basketball")
    _write_store(store, [_match()], [wrong_sport],
                 [_contrib_row("h1"), _contrib_row("h2"), _contrib_row("h3")])
    result = _capture(store)
    assert result["targets"][0]["reason"] == "ORIGINAL_SNAPSHOT_SPORT_MISMATCH"

    wrong_league = _v1_snapshot(league="别的联赛")
    _write_store(store, [_match()], [wrong_league],
                 [_contrib_row("h1"), _contrib_row("h2"), _contrib_row("h3")])
    result2 = _capture(store)
    assert result2["targets"][0]["reason"] == "ORIGINAL_SNAPSHOT_COMPETITION_MISMATCH"


# ---------------------------------------------------------------------------
# 贡献者契约（§3B）：时序、截点可得性、摘要、研究/捕获一致性
# ---------------------------------------------------------------------------

def test_historical_contributor_chronology(tmp_path):
    """贡献者必须满足 prediction < kickoff < settled < 截点；违者不入先验。"""
    store = tmp_path
    bad_prediction = _contrib_row(
        "hb1", prediction=SETTLED - timedelta(days=3),
        kickoff=SETTLED - timedelta(days=4))          # prediction >= kickoff → 排除
    bad_chronology = _contrib_row(
        "hb2", settled=SETTLED - timedelta(days=3),
        kickoff=SETTLED - timedelta(days=2))          # kickoff >= settled → 排除
    bad_score = _contrib_row("hb3", score=(2, -1))    # 非法比分 → 排除
    good = _contrib_row("h1")
    # 目标（walk-forward 语义）：预测早于自己的开赛、晚于 good 的结算
    target = _contrib_row("t1", settled=SETTLED, score=(1, 1), key_suffix="t")
    target["prediction_generated_at"] = (SETTLED - timedelta(hours=4)).isoformat()
    rows = [bad_prediction, bad_chronology, bad_score, good, target]
    results, diag = walk_forward_v2(rows)
    assert diag["excluded_rows"] >= 1
    t1 = next(r for r in results if r["match_id"] == "t1")
    assert t1["prior_observed_matches"] == 1           # 只有 good 入池
    assert t1["prior_contributor_ids"] == ["h1"]

    # 捕获侧同一契约：截点 = V1 generated_at，violators 全部排除并计数
    _write_store(store, [_match()], [_v1_snapshot()],
                 [bad_prediction, bad_chronology, bad_score, good])
    result = _capture(store)
    record = json.loads(open(result["targets"][0]["path"], encoding="utf-8").read())
    assert record["prior_observation_count"] == 1
    assert record["prior_contributor_ids"] == ["h1"]
    excl = record["prior_diagnostics"]["exclusion_reasons"]
    assert excl.get("CONTRIBUTOR_POST_KICKOFF_PREDICTION") == 1
    assert excl.get("CONTRIBUTOR_CHRONOLOGY_VIOLATION") == 1
    assert excl.get("CONTRIBUTOR_INVALID_SCORE") == 1


def test_future_conflict_evidence_not_leaked(tmp_path):
    """截点之后才出现的冲突记录绝不回溯压制更早的合法贡献（walk-forward 与
    捕获同一 as-of 语义）。"""
    store = tmp_path
    key_home, key_away = "冲突主", "冲突客"
    dup_kickoff = SETTLED - timedelta(days=5, hours=1)   # 同一物理事件共用同一开赛时刻
    early = _contrib_row("dup-a", score=(3, 1), key_suffix="k",
                         settled=SETTLED - timedelta(days=5))
    early["home_team"], early["away_team"] = key_home, key_away
    early["kickoff_at"] = dup_kickoff.isoformat()
    early["prediction_generated_at"] = (dup_kickoff - timedelta(hours=2)).isoformat()
    late_conflict = _contrib_row("dup-b", score=(5, 1), key_suffix="k",
                                 settled=SETTLED - timedelta(days=1))
    late_conflict["home_team"], late_conflict["away_team"] = key_home, key_away
    late_conflict["kickoff_at"] = dup_kickoff.isoformat()
    late_conflict["prediction_generated_at"] = (dup_kickoff - timedelta(hours=1)).isoformat()
    # 目标 A：截点在 late_conflict 结算之前 → 只看到 early（合法贡献不被压制）
    target_a = _contrib_row("ta", score=(2, 2), key_suffix="t",
                            settled=SETTLED + timedelta(days=1))
    target_a["kickoff_at"] = (SETTLED - timedelta(days=1, hours=1)).isoformat()
    target_a["prediction_generated_at"] = (SETTLED - timedelta(days=2)).isoformat()
    # 目标 B：截点在 late_conflict 结算之后 → 冲突被发现，键全部排除
    target_b = _contrib_row("tb", score=(1, 0), key_suffix="u",
                            settled=SETTLED + timedelta(days=2))
    target_b["kickoff_at"] = (SETTLED + timedelta(days=1, hours=1)).isoformat()
    target_b["prediction_generated_at"] = (SETTLED + timedelta(days=1)).isoformat()
    results, diag = walk_forward_v2([early, late_conflict, target_a, target_b])
    ra = next(r for r in results if r["match_id"] == "ta")
    rb = next(r for r in results if r["match_id"] == "tb")
    assert ra["prior_observed_matches"] == 1 and ra["prior_contributor_ids"] == ["dup-a"]
    assert rb["prior_observed_matches"] == 0          # 冲突在该截点已存在 → 排除
    assert diag["contributor_keys_conflicted"] == 1

    # 捕获侧：目标 A 的截点 = V1 generated_at（在 late_conflict 结算前）
    cutoff = SETTLED - timedelta(days=2)
    snapshot = _v1_snapshot(generated_at=cutoff.isoformat())
    _write_store(store, [_match()], [snapshot],
                 [early, late_conflict])
    result = _capture(store)
    record = json.loads(open(result["targets"][0]["path"], encoding="utf-8").read())
    assert record["prior_observation_count"] == 1
    assert record["prior_contributor_ids"] == ["dup-a"]
    assert record["prior_diagnostics"]["settled_at_or_after_cutoff"] == 1


def test_research_and_capture_contributor_parity(tmp_path):
    """同一合成数据：走查目标先验观测数 == 捕获记录先验观测数（同一契约实现）。"""
    store = tmp_path
    hist = [_contrib_row("h1"), _contrib_row("h2", score=(3, 2)),
            _contrib_row("h3", score=(2, 2), league="别的联赛")]  # 跨联赛过滤
    # 目标行（评估行形态）与捕获目标同一时刻：gen = GEN（= V1 截点）
    target_row = _contrib_row(MATCH_ID, settled=SETTLED, score=(2, 0), key_suffix="t")
    target_row["prediction_generated_at"] = GEN.isoformat()
    target_row["kickoff_at"] = KICKOFF.isoformat()
    results, diag = walk_forward_v2(hist + [target_row])
    wf_target = next(r for r in results if r["match_id"] == MATCH_ID)
    wf_prior = wf_target["prior_observed_matches"]

    _write_store(store, [_match()], [_v1_snapshot()], hist)
    result = _capture(store)
    record = json.loads(open(result["targets"][0]["path"], encoding="utf-8").read())
    assert record["prior_observation_count"] == wf_prior == 2   # 同联赛贡献者
    assert sorted(record["prior_contributor_ids"]) == sorted(wf_target["prior_contributor_ids"])


def test_original_contributor_digest_integrity(tmp_path):
    """贡献者评估行 id 与证据摘要逐条可复核（重算一致）。"""
    store = tmp_path
    hist = [_contrib_row("h1"), _contrib_row("h2", score=(3, 2))]
    _write_store(store, [_match()], [_v1_snapshot()], hist)
    result = _capture(store)
    record = json.loads(open(result["targets"][0]["path"], encoding="utf-8").read())
    assert sorted(record["prior_contributor_ids"]) == ["h1", "h2"]
    assert record["prior_contributor_evaluation_ids"] == ["eval-h1", "eval-h2"]
    expected_digests = sorted(contributor_evidence_digest({
        "match_id": c["match_id"], "evaluation_id": c["evaluation_id"],
        "total_goals": float(c["final_score"]["home"] + c["final_score"]["away"]),
        "settled_at": c["settled_at"],
    }) for c in hist)
    assert sorted(record["prior_contributor_digests"]) == expected_digests


# ---------------------------------------------------------------------------
# 已捕获语义 / 工件安全（§3E）
# ---------------------------------------------------------------------------

def test_repeated_capture_preserves_original(tmp_path):
    store = _default_store(tmp_path)
    first = _capture(store)
    path = Path(first["targets"][0]["path"])
    original_bytes = path.read_bytes()
    original_record = json.loads(original_bytes.decode("utf-8"))

    # 时钟已推进的第二次批捕获：显式 ALREADY_CAPTURED，原工件逐字节不变
    later = NOW + timedelta(hours=3)
    result2 = _capture(store, clock=later)
    t0 = result2["targets"][0]
    assert t0["status"] == "ALREADY_CAPTURED"
    assert t0["preserved_actual_candidate_generated_at"] == \
        original_record["actual_candidate_generated_at"]
    assert path.read_bytes() == original_bytes
    assert result2["captured_new"] == 0 and result2["already_captured"] == 1


def test_atomic_immutable_artifact(tmp_path):
    """原子独占创建：不留临时残留；损坏既有文件拒绝；同 ID 异内容拒绝覆盖。"""
    store = _default_store(tmp_path)
    result = _capture(store)
    captures = store / "captures"
    assert not list(captures.glob(".tmp-*"))          # 崩溃安全：无临时残留
    path = Path(result["targets"][0]["path"])
    record = json.loads(path.read_text(encoding="utf-8"))

    # 同 ID、内容被改（带一致摘要）→ 拒绝覆盖
    tampered = dict(record)
    tampered["prior_total_goals"] = 99.0
    tampered["content_sha256"] = fsc.content_sha256(tampered)
    with pytest.raises(fsc.ShadowCaptureBlocked, match="SHADOW_ARTIFACT_IMMUTABLE"):
        fsc.write_artifact(tampered, captures, prefix="shadow")

    # 既有文件损坏 → fail closed（绝不重置、绝不覆盖）
    path.write_text("{corrupted", encoding="utf-8")
    with pytest.raises(fsc.ShadowCaptureBlocked, match="EXISTING_ARTIFACT_TAMPERED"):
        fsc.write_artifact(record, captures, prefix="shadow")
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True),
                    encoding="utf-8")


def test_protected_output_boundary(tmp_path, monkeypatch):
    import config
    store = _default_store(tmp_path)
    monkeypatch.setattr(config, "DATA_DIR", str(store / "dataroot"))
    (store / "dataroot").mkdir()
    # 输出目录在 DATA_DIR 内 → 拒绝（批级目标前拦截）
    result = _capture(store, output_dir=str(store / "dataroot" / "captures"))
    assert result["status"] == "BLOCKED"
    assert result["reason"] == "OUTPUT_DIR_INSIDE_DATA_DIR"
    # 输出目录内含受保护存储名文件（DATA_DIR 外）→ 拒绝
    poisoned = store / "poison"
    poisoned.mkdir()
    (poisoned / "daily_matches.json").write_text("{}", encoding="utf-8")
    blocked = _capture(store, output_dir=str(poisoned))
    assert blocked["status"] == "BLOCKED"
    assert blocked["reason"] == "OUTPUT_DIR_TOUCHES_PROTECTED_STORE:daily_matches.json"


# ---------------------------------------------------------------------------
# 严格配对验证（§3D）
# ---------------------------------------------------------------------------

def _settled_store(tmp_path, *, score=(2, 0), fingerprint_override=None,
                   settlement_score=None, with_settlement=True, orientation="同向",
                   include_result_row=True):
    store = tmp_path
    eval_rows = [_contrib_row("h1"), _contrib_row("h2", score=(3, 2)),
                 _contrib_row("h3", score=(2, 2))]
    _write_store(store, [_match()], [_v1_snapshot()], eval_rows)
    result = _capture(store)
    shadow_path = Path(result["targets"][0]["path"])
    record = json.loads(shadow_path.read_text(encoding="utf-8"))
    result_row = _contrib_row(MATCH_ID, settled=SETTLED, score=score, key_suffix="t")
    result_row["snapshot_id"] = record["original_v1_snapshot_id"]
    result_row["settlement_id"] = f"settle-{MATCH_ID}"
    result_row["kickoff_at"] = KICKOFF.isoformat()
    result_row["prediction_generated_at"] = GEN.isoformat()
    result_row["home_team"], result_row["away_team"] = "球队甲", "球队乙"
    if fingerprint_override is not None:
        result_row["result_fingerprint"] = fingerprint_override
    settlements = []
    if with_settlement:
        s_score = settlement_score if settlement_score is not None else score
        s_home, s_away = ("球队乙", "球队甲") if orientation == "反向" else ("球队甲", "球队乙")
        st = _settlement(MATCH_ID, s_score, snapshot_id=record["original_v1_snapshot_id"],
                         home=s_home, away=s_away)
        if fingerprint_override is not None:
            st["result_fingerprint"] = fingerprint_override
        settlements = [st]
    rows = eval_rows + ([result_row] if include_result_row else [])
    _write_store(store, [_match()], [_v1_snapshot()], rows, settlements=settlements)
    return store, record, result_row


def test_full_lifecycle_paired_evaluation_idempotent(tmp_path):
    # 阶段一：捕获（赛果未落定，无评估行）
    store, record, result_row = _settled_store(tmp_path, include_result_row=False,
                                               with_settlement=False)
    shadow_dir = store / "captures"
    paired_dir = store / "paired"

    # 赛果未落定：PENDING
    pending = _evaluate(store, shadow_dir, paired_dir)
    assert pending["targets"][0]["status"] == "PENDING"
    assert list(paired_dir.glob("paired-*.json")) == []

    # 阶段二：合法赛果落定（评估行 + 结算行）
    eval_rows = [_contrib_row("h1"), _contrib_row("h2", score=(3, 2)),
                 _contrib_row("h3", score=(2, 2)), result_row]
    st = _settlement(MATCH_ID, (2, 0), snapshot_id=record["original_v1_snapshot_id"])
    _write_store(store, [_match()], [_v1_snapshot()], eval_rows, settlements=[st])

    first = _evaluate(store, shadow_dir, paired_dir)
    assert first["targets"][0]["status"] == "CREATED"
    evaluation = json.loads(open(first["targets"][0]["path"], encoding="utf-8").read())
    assert evaluation["evaluation_classification"] == "PAIRED_EXPERIMENTAL_EVALUATION"
    assert evaluation["final_score"] == {"home": 2, "away": 0}
    assert evaluation["result_fingerprint"] == result_fingerprint({"home": 2, "away": 0})
    assert evaluation["v1_scores"]["direction_correct"] is True
    # 稳定配对身份 = sha256(shadow_prediction_id)
    import hashlib
    assert evaluation["paired_evaluation_id"] == \
        hashlib.sha256(record["shadow_prediction_id"].encode()).hexdigest()

    again = _evaluate(store, shadow_dir, paired_dir)
    assert again["targets"][0]["status"] == "IDEMPOTENT_EXISTING"
    assert len(list(paired_dir.glob("paired-*.json"))) == 1

    disabled = _evaluate(store, shadow_dir, store / "paired-2", enable=False)
    assert disabled["status"] == "DISABLED_PENDING_AUTHORIZATION"


def test_incorrect_result_fingerprint_rejected(tmp_path):
    store, _, _ = _settled_store(tmp_path, fingerprint_override="deadbeef")
    result = _evaluate(store, store / "captures", store / "paired")
    assert result["targets"][0]["status"] == "REJECTED"
    assert result["targets"][0]["reason"] == "INCORRECT_RESULT_FINGERPRINT"
    assert list((store / "paired").glob("paired-*.json")) == []


def test_settlement_evaluation_mismatch_rejected(tmp_path):
    store, _, _ = _settled_store(tmp_path, score=(2, 0), settlement_score=(1, 0))
    result = _evaluate(store, store / "captures", store / "paired")
    assert result["targets"][0]["reason"] == "SETTLEMENT_EVALUATION_MISMATCH"


def test_settlement_evidence_missing_rejected(tmp_path):
    store, _, _ = _settled_store(tmp_path, with_settlement=False)
    result = _evaluate(store, store / "captures", store / "paired")
    assert result["targets"][0]["reason"] == "SETTLEMENT_EVIDENCE_MISSING"


def test_orientation_mismatch_rejected(tmp_path):
    store, _, _ = _settled_store(tmp_path, orientation="反向")
    result = _evaluate(store, store / "captures", store / "paired")
    assert result["targets"][0]["reason"] == "SETTLEMENT_ORIENTATION_MISMATCH"


def test_conflicting_result_no_duplicate_pair(tmp_path):
    """同一影子预测出现指纹冲突的赛果：拒绝第二份，绝不产生重复评估对。"""
    store, record, _ = _settled_store(tmp_path, score=(2, 0))
    shadow_dir = store / "captures"
    paired_dir = store / "paired"
    first = _evaluate(store, shadow_dir, paired_dir)
    assert first["targets"][0]["status"] == "CREATED"
    files_before = sorted(p.name for p in paired_dir.glob("paired-*.json"))

    # 赛果被改写（3-0，指纹随之不同）
    _settled_store_rebind(tmp_path, store, score=(3, 0))
    second = _evaluate(store, shadow_dir, paired_dir)
    assert second["targets"][0]["status"] == "REJECTED"
    assert second["targets"][0]["reason"] == "CONFLICTING_RESULT_NO_DUPLICATE_PAIR"
    assert sorted(p.name for p in paired_dir.glob("paired-*.json")) == files_before


def _settled_store_rebind(tmp_path, store, *, score):
    result_row = _contrib_row(MATCH_ID, settled=SETTLED, score=score, key_suffix="t")
    result_row["snapshot_id"] = SNAP_ID
    result_row["settlement_id"] = f"settle-{MATCH_ID}"
    result_row["kickoff_at"] = KICKOFF.isoformat()
    result_row["prediction_generated_at"] = GEN.isoformat()
    result_row["home_team"], result_row["away_team"] = "球队甲", "球队乙"
    st = _settlement(MATCH_ID, score, snapshot_id=SNAP_ID)
    eval_rows = [_contrib_row("h1"), _contrib_row("h2", score=(3, 2)),
                 _contrib_row("h3", score=(2, 2)), result_row]
    _write_store(store, [_match()], [_v1_snapshot()], eval_rows, settlements=[st])


def test_evaluation_rejects_mutated_original_snapshot(tmp_path):
    store = _default_store(tmp_path)
    result = _capture(store)
    record = json.loads(open(result["targets"][0]["path"], encoding="utf-8").read())
    mutated = _v1_snapshot(model_probabilities={"home_win": 90, "draw": 5, "away_win": 5})
    result_row = _contrib_row(MATCH_ID, settled=SETTLED, score=(2, 0), key_suffix="t")
    result_row["snapshot_id"] = record["original_v1_snapshot_id"]
    result_row["settlement_id"] = f"settle-{MATCH_ID}"
    result_row["kickoff_at"] = KICKOFF.isoformat()
    result_row["prediction_generated_at"] = GEN.isoformat()
    result_row["home_team"], result_row["away_team"] = "球队甲", "球队乙"
    st = _settlement(MATCH_ID, (2, 0), snapshot_id=record["original_v1_snapshot_id"])
    _write_store(store, [_match()], [mutated],
                 [_contrib_row("h1"), _contrib_row("h2", score=(3, 2)),
                  _contrib_row("h3", score=(2, 2)), result_row],
                 settlements=[st])
    outcome = _evaluate(store, store / "captures", store / "paired-mut")
    assert outcome["targets"][0]["status"] == "REJECTED"
    assert outcome["targets"][0]["reason"] == "ORIGINAL_V1_SNAPSHOT_MUTATED"


def test_verify_artifact_digest(tmp_path):
    store = _default_store(tmp_path)
    result = _capture(store)
    assert fsc.verify_artifact(result["targets"][0]["path"])["valid"] is True


def test_identity_ambiguous_event_rejected(tmp_path):
    store = tmp_path
    twin = _match("500j-2026-04-02-69001", time="00:00", home="球队乙", away="球队甲",
                  jczq_no="69001")
    _write_store(store, [_match(), twin], [_v1_snapshot()],
                 [_contrib_row("h1"), _contrib_row("h2"), _contrib_row("h3")])
    result = _capture(store)
    blocked = [t for t in result["targets"] if t["status"] == "BLOCKED"]
    assert blocked and blocked[0]["reason"] == "IDENTITY_AMBIGUOUS_REJECTED"
    assert result["captured_new"] == 0


def test_capture_rejected_when_kickoff_unknown(tmp_path):
    store = tmp_path
    _write_store(store, [_match(time="")], [_v1_snapshot()],
                 [_contrib_row("h1"), _contrib_row("h2"), _contrib_row("h3")])
    result = _capture(store)
    assert result["targets"][0]["status"] == "BLOCKED"
    assert result["targets"][0]["reason"] == "KICKOFF_TIME_UNKNOWN"
    assert list((store / "captures").glob("*.json")) == []
