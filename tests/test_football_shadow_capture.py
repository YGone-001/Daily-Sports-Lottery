# -*- coding: utf-8 -*-
"""Football V2 prospective shadow capture: isolated deterministic lifecycle tests.

Covers the required isolated acceptance chain (mission Workstream C.4):
    V1 and V2 capture before kickoff
    → Immutable paired predictions
    → Later confirmed result
    → Paired experimental evaluation
    → Repeated invocation produces no duplicate

All fixtures are synthetic and live in tmp_path; production stores are never
touched. Clock is injected via ``override_beijing_now`` (no wall-clock races,
no backdating).
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from tools import football_shadow_capture as fsc
from utils.daily_loader import override_beijing_now

BEIJING_TZ = timezone(timedelta(hours=8))

GEN = datetime(2026, 4, 1, 12, 0, tzinfo=BEIJING_TZ)          # V1 snapshot time
NOW = datetime(2026, 4, 2, 9, 0, tzinfo=BEIJING_TZ)           # capture time (pre-kickoff)
KICKOFF = datetime(2026, 4, 2, 15, 0, tzinfo=BEIJING_TZ)      # kickoff (after capture)
SETTLED = datetime(2026, 4, 2, 17, 30, tzinfo=BEIJING_TZ)     # settlement time

MATCH_ID = "500l-2026-04-02-9001"


def _match(**over):
    match = {
        "id": MATCH_ID,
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
        "snapshot_id": "v1-snap-0001",
        "match_id": MATCH_ID,
        "model_version": "football-coldstart-1",
        "generated_at": GEN.isoformat(),
        "model_probabilities": {"home_win": 40, "draw": 28, "away_win": 32},
        "expected_score_data": {"expected_goals": {"home": 1.4, "away": 1.2}},
    }
    snap.update(over)
    return snap


def _contrib_row(mid, total, settled=SETTLED - timedelta(days=3), score=(2, 1)):
    return {
        "evaluation_id": f"eval-{mid}",
        "match_id": mid,
        "sport": "football",
        "league": "联赛T",
        "settled_at": settled.isoformat(),
        "final_score": {"home": score[0], "away": score[1]},
        "result_fingerprint": f"rf-{mid}-{score[0]}-{score[1]}",
        "actual_outcome": "home_win" if score[0] > score[1] else
                          ("away_win" if score[1] > score[0] else "draw"),
        "kickoff_at": (settled - timedelta(hours=2)).isoformat(),
        "home_team": f"历史主{mid[-1]}",
        "away_team": f"历史客{mid[-1]}",
    }


def _write_store(tmp_path, matches, snapshots, eval_rows):
    (tmp_path / "daily_matches.json").write_text(
        json.dumps({"matches": matches, "meta": {}}, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "prediction_snapshots.json").write_text(
        json.dumps({"snapshots": {s["snapshot_id"]: s for s in snapshots}}, ensure_ascii=False),
        encoding="utf-8")
    (tmp_path / "evaluation_rows.json").write_text(
        json.dumps({"rows": {r["evaluation_id"]: r for r in eval_rows}}, ensure_ascii=False),
        encoding="utf-8")


@pytest.fixture()
def store(tmp_path):
    eval_rows = [_contrib_row("h1", 3), _contrib_row("h2", 5),
                 _contrib_row("h3", 4, score=(2, 2))]
    matches = [_match()]
    snapshots = [_v1_snapshot()]
    _write_store(tmp_path, matches, snapshots, eval_rows)
    return tmp_path


def _capture(store: "pytest.TempPathFactory", enable=True, **kw):
    out = kw.pop("output_dir", None)
    args = type("A", (), {
        "data_dir": str(store), "output_dir": out or str(store / "captures"),
        "match_id": kw.pop("match_id", None), "max_captures": kw.pop("max_captures", 0),
        "enable": enable,
    })()
    with override_beijing_now(NOW):
        return fsc.cmd_capture(args)


def test_capture_default_disabled_zero_writes(store, tmp_path):
    out = tmp_path / "captures-default"
    result = _capture(store, enable=False, output_dir=str(out))
    assert result["status"] == "DISABLED_PENDING_AUTHORIZATION"
    assert result["writes_performed"] == 0
    assert not out.exists() or list(out.glob("*.json")) == []


def test_capture_before_kickoff_creates_immutable_record(store):
    result = _capture(store)
    assert result["status"] == "CAPTURE_BATCH_COMPLETE"
    assert result["captured_new"] == 1
    target = result["targets"][0]
    assert target["status"] == "CREATED"
    record = json.loads(open(target["path"], encoding="utf-8").read())
    # 合同字段（Workstream C.1）
    for key in ("shadow_prediction_id", "canonical_match_id",
                "physical_event_identity_status", "original_v1_snapshot_id",
                "original_v1_snapshot_digest", "candidate_model_version",
                "candidate_code_sha", "candidate_configuration_digest",
                "actual_candidate_generated_at", "kickoff_at", "prediction_cutoff",
                "league", "original_lambda_home", "original_lambda_away",
                "prior_contributor_ids", "prior_contributor_digests",
                "prior_observation_count", "prior_total_goals",
                "scaled_lambda_home", "scaled_lambda_away",
                "v1_model_probabilities", "v2_model_probabilities"):
        assert key in record, f"missing contract field: {key}"
    # 时间真实性：候选时间 = 真实时钟，绝不倒填为 V1 时间戳
    assert record["actual_candidate_generated_at"] == NOW.isoformat()
    assert record["prediction_cutoff"] == GEN.isoformat()
    assert record["capture_timing_classification"] == "SAME_EVIDENCE_CUTOFF_COMPUTED_LATER"
    # 共享证据截点：先验只含 cutoff 前结算的贡献者
    assert record["prior_observation_count"] == 3
    assert sorted(record["prior_contributor_ids"]) == ["h1", "h2", "h3"]
    # 概率合法
    v2 = record["v2_model_probabilities"]
    assert abs(v2["home_win"] + v2["draw"] + v2["away_win"] - 1.0) < 1e-6


def test_capture_idempotent_and_immutable(store):
    first = _capture(store)
    second = _capture(store)
    assert second["targets"][0]["status"] == "IDEMPOTENT_EXISTING"
    assert first["targets"][0]["path"] == second["targets"][0]["path"]
    # 同一身份、不同内容 → 拒绝覆盖（不可变；带一致摘要以越过预检，命中不可变检查）
    path = first["targets"][0]["path"]
    record = json.loads(open(path, encoding="utf-8").read())
    tampered = dict(record)
    tampered["prior_total_goals"] = 99.0
    tampered["content_sha256"] = fsc.content_sha256(tampered)
    with pytest.raises(fsc.ShadowCaptureBlocked, match="SHADOW_ARTIFACT_IMMUTABLE"):
        fsc.write_artifact(tampered, store / "captures", prefix="shadow")


def test_capture_rejected_after_kickoff(store):
    late = KICKOFF + timedelta(minutes=1)
    with override_beijing_now(late):
        result = fsc.cmd_capture(type("A", (), {
            "data_dir": str(store), "output_dir": str(store / "captures-late"),
            "match_id": None, "max_captures": 0, "enable": True})())
    assert result["targets"][0]["status"] == "BLOCKED"
    assert result["targets"][0]["reason"] == "KICKOFF_REACHED_BEFORE_CAPTURE"
    assert list((store / "captures-late").glob("*.json")) == []


def test_capture_rejected_when_kickoff_unknown(store):
    # time=""（缺省/未知）→ 开赛时间未知 → 拒绝捕获（绝不编造开赛时刻）。
    # 注意 "00:00" 是**合法的已知午夜场**（§4.28），不能用来代表「未知」。
    matches = [_match(time="")]
    _write_store(store, matches, [_v1_snapshot()],
                 [_contrib_row("h1", 3), _contrib_row("h2", 5), _contrib_row("h3", 4)])
    result = _capture(store)
    assert result["targets"][0]["status"] == "BLOCKED"
    assert result["targets"][0]["reason"] == "KICKOFF_TIME_UNKNOWN"
    assert list((store / "captures").glob("*.json")) == []


def test_capture_rejected_for_identity_ambiguous_event(store):
    twin = _match(id="500j-2026-04-02-69001", time="00:00", home="球队乙", away="球队甲")
    _write_store(store, [_match(), twin], [_v1_snapshot()],
                 [_contrib_row("h1", 3), _contrib_row("h2", 5), _contrib_row("h3", 4)])
    result = _capture(store)
    blocked = [t for t in result["targets"] if t["status"] == "BLOCKED"]
    assert blocked and blocked[0]["reason"] == "IDENTITY_AMBIGUOUS_REJECTED"
    assert result["captured_new"] == 0


def test_capture_rejects_output_dir_inside_data_dir(store, tmp_path_factory, monkeypatch):
    import config
    monkeypatch.setattr(config, "DATA_DIR", str(store))
    # 批路径：目标级 BLOCKED（零写入）
    result = _capture(store)
    assert result["targets"][0]["status"] == "BLOCKED"
    assert result["targets"][0]["reason"] == "OUTPUT_DIR_INSIDE_DATA_DIR"
    assert result["captured_new"] == 0
    # 直接写路径：DATA_DIR 外合法捕获成功，写 DATA_DIR 内显式拒绝
    outside = tmp_path_factory.mktemp("outside-store")
    record = json.loads(open(_capture(store, output_dir=str(outside))
                             ["targets"][0]["path"], encoding="utf-8").read())
    with pytest.raises(fsc.ShadowCaptureBlocked, match="OUTPUT_DIR_INSIDE_DATA_DIR"):
        fsc.write_artifact(record, store, prefix="shadow")


def test_full_lifecycle_capture_then_paired_evaluation_idempotent(store):
    capture = _capture(store)
    assert capture["captured_new"] == 1
    shadow_dir = store / "captures"
    record = json.loads(open(capture["targets"][0]["path"], encoding="utf-8").read())

    # 赛果未落定：PENDING，不产生评估
    pending = fsc.cmd_evaluate(type("A", (), {
        "data_dir": str(store), "shadow_dir": str(shadow_dir),
        "output_dir": str(store / "paired"), "enable": True})())
    assert pending["targets"][0]["status"] == "PENDING"

    # 赛果落定（既有不可变评估行出现终场比分，并绑定原 V1 快照 ID）
    settled_row = _contrib_row(MATCH_ID, 2, settled=SETTLED, score=(2, 0))
    settled_row["snapshot_id"] = record["original_v1_snapshot_id"]
    eval_rows = [_contrib_row("h1", 3), _contrib_row("h2", 5),
                 _contrib_row("h3", 4, score=(2, 2)), settled_row]
    snapshots = [_v1_snapshot()]
    (store / "evaluation_rows.json").write_text(
        json.dumps({"rows": {r["evaluation_id"]: r for r in eval_rows}}, ensure_ascii=False),
        encoding="utf-8")
    (store / "prediction_snapshots.json").write_text(
        json.dumps({"snapshots": {s["snapshot_id"]: s for s in snapshots}}, ensure_ascii=False),
        encoding="utf-8")

    first = fsc.cmd_evaluate(type("A", (), {
        "data_dir": str(store), "shadow_dir": str(shadow_dir),
        "output_dir": str(store / "paired"), "enable": True})())
    assert first["targets"][0]["status"] == "CREATED"
    evaluation = json.loads(open(first["targets"][0]["path"], encoding="utf-8").read())
    assert evaluation["evaluation_classification"] == "PAIRED_EXPERIMENTAL_EVALUATION"
    assert evaluation["final_score"] == {"home": 2, "away": 0}
    assert evaluation["v1_scores"]["direction_correct"] is True
    assert evaluation["v2_scores"]["log_loss"] > 0
    assert evaluation["production_metrics_boundary"] == \
        "EXPERIMENTAL_RECORD_ONLY_NOT_IN_PRODUCTION_METRICS"

    # 重复调用：幂等，不产生重复评估
    again = fsc.cmd_evaluate(type("A", (), {
        "data_dir": str(store), "shadow_dir": str(shadow_dir),
        "output_dir": str(store / "paired"), "enable": True})())
    assert again["targets"][0]["status"] == "IDEMPOTENT_EXISTING"
    assert len(list((store / "paired").glob("paired-*.json"))) == 1

    # evaluate 默认拒绝
    disabled = fsc.cmd_evaluate(type("A", (), {
        "data_dir": str(store), "shadow_dir": str(shadow_dir),
        "output_dir": str(store / "paired-2"), "enable": False})())
    assert disabled["status"] == "DISABLED_PENDING_AUTHORIZATION"


def test_evaluation_rejects_mutated_original_snapshot(store):
    capture = _capture(store)
    shadow_dir = store / "captures"
    record = json.loads(open(capture["targets"][0]["path"], encoding="utf-8").read())
    mutated = _v1_snapshot(model_probabilities={"home_win": 90, "draw": 5, "away_win": 5})
    eval_row = _contrib_row(MATCH_ID, 2, settled=SETTLED, score=(2, 0))
    eval_row["snapshot_id"] = record["original_v1_snapshot_id"]
    _write_store(store, [_match()], [mutated],
                 [_contrib_row("h1", 3), _contrib_row("h2", 5), _contrib_row("h3", 4),
                  eval_row])
    result = fsc.cmd_evaluate(type("A", (), {
        "data_dir": str(store), "shadow_dir": str(shadow_dir),
        "output_dir": str(store / "paired-mut"), "enable": True})())
    assert result["targets"][0]["status"] == "REJECTED"
    assert result["targets"][0]["reason"] == "ORIGINAL_V1_SNAPSHOT_MUTATED"


def test_evaluation_rejects_conflicting_result(store):
    capture = _capture(store)
    shadow_dir = store / "captures"
    record = json.loads(open(capture["targets"][0]["path"], encoding="utf-8").read())
    eval_row = _contrib_row(MATCH_ID, 5, settled=SETTLED, score=(5, 0))
    eval_row["snapshot_id"] = record["original_v1_snapshot_id"]
    eval_row["actual_outcome"] = "home_win"
    _write_store(store, [_match()], [_v1_snapshot()],
                 [_contrib_row("h1", 3), _contrib_row("h2", 5), _contrib_row("h3", 4),
                  eval_row])
    # final_score (5,0) 蕴含 home_win，与 actual_outcome 一致 → 合法；
    # 再构造 actual_outcome 与比分矛盾 → 冲突拒绝
    eval_row["actual_outcome"] = "away_win"
    _write_store(store, [_match()], [_v1_snapshot()],
                 [_contrib_row("h1", 3), _contrib_row("h2", 5), _contrib_row("h3", 4),
                  eval_row])
    result = fsc.cmd_evaluate(type("A", (), {
        "data_dir": str(store), "shadow_dir": str(shadow_dir),
        "output_dir": str(store / "paired-conf"), "enable": True})())
    assert result["targets"][0]["status"] == "REJECTED"
    assert result["targets"][0]["reason"] == "CONFLICTING_RESULT_EVIDENCE"


def test_verify_artifact_digest(store):
    capture = _capture(store)
    path = capture["targets"][0]["path"]
    assert fsc.verify_artifact(path)["valid"] is True
