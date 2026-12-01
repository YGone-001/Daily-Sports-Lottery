"""前瞻影子账本：时间完整性、不可变性、结果分离与生产隔离测试。"""
from __future__ import annotations

import hashlib
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from research import canonical_digest
from research.errors import ResearchError
from research.shadow import (
    CAPTURE_POLICY,
    MODEL_IDS,
    PRELIMINARY_MIN_GAMES,
    RESULT_STATUS_FINAL,
    STATUS_CANCELLED,
    STATUS_DUPLICATE,
    STATUS_MISSED,
    STATUS_NOT_SCHEDULED,
    STATUS_POSTPONED,
    STATUS_TOO_EARLY,
    STATUS_TOO_LATE,
    STATUS_VALID,
    ShadowLedger,
    build_predictions,
    capture_cycle,
    capture_policy,
    decide_window,
    evaluate_shadow,
    model_freeze,
    reconcile_outcomes,
    team_elo_as_of,
)

REPO = Path(__file__).resolve().parents[1]
PROTECTED = ["calibrated.json", "daily_matches.json", "evaluation_rows.json",
             "odds_snapshots.json", "prediction_snapshots.json", "settlements.json",
             "team_strength.json"]
KICKOFF = datetime(2026, 12, 5, 0, 0, tzinfo=timezone.utc)


def _history():
    """10 场合成历史，让 Elo 不等于先验。"""
    teams = [("BOS", "NYK"), ("LAL", "GSW"), ("MIA", "CHI")]
    games = []
    for index in range(10):
        home, away = teams[index % len(teams)]
        games.append({
            "provider_game_id": f"h{index}",
            "season": 2026,
            "home_team_code": home,
            "away_team_code": away,
            "home_final_score": 110 + index % 5,
            "away_final_score": 100 + index % 3,
            "scheduled_start_utc": (KICKOFF - timedelta(days=30 - index)).isoformat(),
            "overtime_periods": 0,
            "regular_season_eligible": True,
            "status_state": "final",
        })
    return games


def _observation(gid="900001", *, kickoff=KICKOFF, home="bdl:2", away="bdl:20",
                 state="scheduled", postponed=False, status="SCHEDULED"):
    return {
        "provider": "balldontlie_nba_games",
        "provider_game_id": gid,
        "season": "2026",
        "status_state": state,
        "postponed": postponed,
        "game_status": status,
        "home_team_identifier": home,
        "away_team_identifier": away,
        "scheduled_start_utc": kickoff.isoformat(),
        "observed_at": (kickoff - timedelta(minutes=95)).isoformat(),
        "source_reference": "https://api.balldontlie.io/v1/games",
    }


@pytest.fixture()
def ledger(tmp_path):
    instance = ShadowLedger(tmp_path / "shadow.sqlite3")
    yield instance
    instance.close()


def _capture(ledger, observations, *, at=None):
    return capture_cycle(ledger, observations=observations, history=_history(),
                         captured_at=at or (KICKOFF - timedelta(minutes=95)))


# ---------------------------------------------------------------------------
# H1 赛前时间验证
# ---------------------------------------------------------------------------

def test_window_accepts_only_the_registered_band():
    policy = CAPTURE_POLICY
    horizon = policy["horizon_minutes"]
    tolerance = policy["tolerance_minutes"]
    lead = policy["min_lead_minutes"]

    valid = decide_window(KICKOFF.isoformat(), KICKOFF - timedelta(minutes=horizon), policy)
    assert valid.status == STATUS_VALID

    too_early = decide_window(KICKOFF.isoformat(),
                              KICKOFF - timedelta(minutes=horizon + tolerance + 1), policy)
    assert too_early.status == STATUS_TOO_EARLY

    inside_lead = decide_window(KICKOFF.isoformat(), KICKOFF - timedelta(minutes=lead - 1), policy)
    assert inside_lead.status == STATUS_TOO_LATE

    after_kickoff = decide_window(KICKOFF.isoformat(), KICKOFF + timedelta(minutes=1), policy)
    assert after_kickoff.status == STATUS_TOO_LATE


def test_missing_kickoff_is_not_scheduled():
    assert decide_window(None, KICKOFF).status == STATUS_NOT_SCHEDULED
    assert decide_window("not-a-time", KICKOFF).status == STATUS_NOT_SCHEDULED


def test_capture_after_kickoff_never_writes_a_prediction(ledger):
    summary = _capture(ledger, [_observation()], at=KICKOFF + timedelta(minutes=5))
    assert summary["outcome_counts"].get(STATUS_TOO_LATE) == 1
    assert ledger.predictions() == []
    attempts = ledger.capture_attempts()
    assert len(attempts) == 1 and attempts[0]["status"] == STATUS_TOO_LATE


def test_capture_before_window_is_recorded_not_silently_dropped(ledger):
    summary = _capture(ledger, [_observation()], at=KICKOFF - timedelta(days=3))
    assert summary["outcome_counts"].get(STATUS_TOO_EARLY) == 1
    assert ledger.predictions() == []
    assert ledger.status()["capture_attempts"] == 1


def test_prediction_records_prove_pregame_integrity(ledger):
    _capture(ledger, [_observation()])
    from research.availability import parse_aware

    for row in ledger.predictions():
        captured = parse_aware(row["captured_at"])
        cutoff = parse_aware(row["prediction_cutoff_at"])
        start = parse_aware(row["scheduled_start_at"])
        assert captured <= cutoff < start
        assert row["prediction_status"] == STATUS_VALID


def test_features_never_contain_result_fields(ledger):
    _capture(ledger, [_observation()])
    for row in ledger.predictions():
        payload = row["payload_json"]
        for forbidden in ("home_final_score", "away_final_score", "actual_winner"):
            assert forbidden not in payload


def test_prediction_uses_only_history_before_capture_time():
    history = _history()
    records = build_predictions(observation=_observation(), captured_at=KICKOFF - timedelta(minutes=95),
                                history=history, freeze=model_freeze(), policy=capture_policy())
    elo = team_elo_as_of(history, KICKOFF - timedelta(minutes=95))
    assert records[0]["elo_home"] == pytest.approx(round(elo["BOS"], 6))
    assert records[0]["elo_away"] == pytest.approx(round(elo["NYK"], 6))


def test_future_history_is_excluded_from_elo():
    history = _history()
    future = {
        "provider_game_id": "future", "season": 2026, "home_code": "BOS", "away_code": "NYK",
        "home_final_score": 200, "away_final_score": 50,
        "scheduled_start_utc": (KICKOFF - timedelta(minutes=30)).isoformat(),
        "overtime_periods": 0, "regular_season_eligible": True, "game_status": "final",
    }
    before = team_elo_as_of(history, KICKOFF - timedelta(minutes=95))
    after = team_elo_as_of(history + [future], KICKOFF - timedelta(minutes=95))
    assert before == after


# ---------------------------------------------------------------------------
# H2 不可变性
# ---------------------------------------------------------------------------

def test_repeated_capture_is_idempotent(ledger):
    first = _capture(ledger, [_observation()])
    assert first["outcome_counts"] == {"INSERTED": len(MODEL_IDS)}
    second = _capture(ledger, [_observation()])
    assert second["outcome_counts"] == {"IDEMPOTENT_NOOP": len(MODEL_IDS)}
    assert len(ledger.predictions()) == len(MODEL_IDS)


def test_predictions_cannot_be_updated_or_deleted(ledger):
    _capture(ledger, [_observation()])
    with pytest.raises(sqlite3.IntegrityError):
        ledger.connection.execute("UPDATE predictions SET raw_home_win_probability = 0.99")
    with pytest.raises(sqlite3.IntegrityError):
        ledger.connection.execute("DELETE FROM predictions")
    assert len(ledger.predictions()) == len(MODEL_IDS)


def test_changed_input_preserves_original_and_logs_conflict(ledger):
    _capture(ledger, [_observation()])
    original = {row["model_id"]: row["raw_home_win_probability"] for row in ledger.predictions()}

    # 同一场、同一策略，但开赛时间被改动（仍落在窗口内）→ 内容不同
    moved = _observation(kickoff=KICKOFF - timedelta(minutes=30))
    summary = _capture(ledger, [moved])
    assert summary["outcome_counts"].get("CONFLICT_PRESERVED_ORIGINAL") == len(MODEL_IDS)

    after = {row["model_id"]: row["raw_home_win_probability"] for row in ledger.predictions()}
    assert after == original
    events = [e for e in ledger.events() if e["event_type"] == "DUPLICATE_CAPTURE_CONFLICT"]
    assert len(events) == len(MODEL_IDS)


def test_outcomes_are_stored_separately_from_predictions(ledger):
    _capture(ledger, [_observation()])
    reconcile_outcomes(ledger, results=[{
        "provider_game_id": "900001", "status_state": "final",
        "home_final_score": 112, "away_final_score": 104}],
        retrieved_at=KICKOFF + timedelta(hours=4))
    tables = {row[0] for row in ledger.connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"predictions", "outcomes"} <= tables
    assert all(row["prediction_status"] == STATUS_VALID for row in ledger.predictions())


def test_result_revision_appends_a_new_version(ledger):
    _capture(ledger, [_observation()])
    reconcile_outcomes(ledger, results=[{"provider_game_id": "900001", "status_state": "final",
                                         "home_final_score": 112, "away_final_score": 104}],
                       retrieved_at=KICKOFF + timedelta(hours=4))
    reconcile_outcomes(ledger, results=[{"provider_game_id": "900001", "status_state": "final",
                                         "home_final_score": 111, "away_final_score": 104}],
                       retrieved_at=KICKOFF + timedelta(hours=8))
    versions = [row for row in ledger.connection.execute(
        "SELECT result_version, home_final_score FROM outcomes ORDER BY result_version")]
    assert [v["result_version"] for v in versions] == [1, 2]
    assert versions[0]["home_final_score"] == 112      # 原版本保留
    assert any(e["event_type"] == "RESULT_REVISED" for e in ledger.events())


def test_identical_result_is_not_duplicated(ledger):
    _capture(ledger, [_observation()])
    for _ in range(2):
        reconcile_outcomes(ledger, results=[{"provider_game_id": "900001", "status_state": "final",
                                             "home_final_score": 112, "away_final_score": 104}],
                           retrieved_at=KICKOFF + timedelta(hours=4))
    rows = list(ledger.connection.execute("SELECT * FROM outcomes"))
    assert len(rows) == 1


def test_model_version_change_is_a_new_row_and_flagged_by_audit(ledger):
    _capture(ledger, [_observation()])
    freeze = model_freeze()
    freeze["model_code_sha"] = "different-code-sha"
    record = build_predictions(observation=_observation(), captured_at=KICKOFF - timedelta(minutes=95),
                               history=_history(), freeze=freeze, policy=capture_policy())[0]
    record["model_version"] = "research-baseline-2"
    record["capture_id"] = "forced-new-version"
    inserted, status = ledger.append_prediction(record)
    assert inserted is True
    audit = ledger.audit()
    assert audit["mixed_model_versions"]


# ---------------------------------------------------------------------------
# H3 生产隔离
# ---------------------------------------------------------------------------

def test_ledger_rejects_production_and_report_paths():
    with pytest.raises(ResearchError) as exc:
        ShadowLedger(REPO / "data" / "shadow.sqlite3")
    assert exc.value.reason == "shadow_ledger_inside_production_data"
    with pytest.raises(ResearchError) as exc:
        ShadowLedger(REPO / "reports" / "shadow.sqlite3")
    assert exc.value.reason == "shadow_ledger_inside_reports"


def test_capture_does_not_touch_production_stores(ledger):
    data_dir = REPO / "data"
    before = {name: hashlib.sha256((data_dir / name).read_bytes()).hexdigest()
              for name in PROTECTED if (data_dir / name).is_file()}
    _capture(ledger, [_observation()])
    after = {name: hashlib.sha256((data_dir / name).read_bytes()).hexdigest() for name in before}
    assert before == after


def test_live_capture_is_disabled_by_default(monkeypatch):
    from tools.nba_shadow_live import fetch_schedule, live_capture_enabled

    monkeypatch.delenv("DSL_SHADOW_LIVE_CAPTURE", raising=False)
    assert live_capture_enabled() is False
    result = fetch_schedule(authorize=False)
    assert result["status"] == "DISABLED_NOT_AUTHORIZED"
    assert result["network_requests"] == 0
    assert result["observations"] == []


def test_live_capture_requires_both_flag_and_cli_authorization(monkeypatch):
    from tools.nba_shadow_live import authorization_state, fetch_schedule

    monkeypatch.setenv("DSL_SHADOW_LIVE_CAPTURE", "1")
    assert authorization_state(authorize=False)["live_capture_status"] == "DISABLED_NOT_AUTHORIZED"
    result = fetch_schedule(authorize=False)
    assert result["status"] == "DISABLED_NOT_AUTHORIZED"
    assert result["network_requests"] == 0


# ---------------------------------------------------------------------------
# H4 重现性
# ---------------------------------------------------------------------------

def test_same_inputs_give_identical_records(tmp_path):
    first = ShadowLedger(tmp_path / "a.sqlite3")
    second = ShadowLedger(tmp_path / "b.sqlite3")
    try:
        _capture(first, [_observation()])
        _capture(second, [_observation()])

        def _stable(rows):
            # inserted_at 是写入时刻，属于易变字段，不参与确定性比较
            return [{k: v for k, v in row.items() if k != "inserted_at"} for row in rows]

        assert canonical_digest(_stable(first.predictions())) == \
            canonical_digest(_stable(second.predictions()))
    finally:
        first.close()
        second.close()


def test_capture_id_is_deterministic():
    record = build_predictions(observation=_observation(), captured_at=KICKOFF - timedelta(minutes=95),
                               history=_history(), freeze=model_freeze(), policy=capture_policy())[0]
    expected = canonical_digest({"game_id": "900001", "model_id": record["model_id"],
                                 "model_version": record["model_version"],
                                 "capture_policy_id": CAPTURE_POLICY["capture_policy_id"]})
    assert record["capture_id"] == expected


def test_policy_and_freeze_are_stable():
    assert capture_policy()["policy_digest"] == capture_policy()["policy_digest"]
    assert model_freeze()["model_code_sha"] == model_freeze()["model_code_sha"]
    assert set(model_freeze()["calibration_method"] for _ in range(2)) == {"identity"}


# ---------------------------------------------------------------------------
# H5 异常场景
# ---------------------------------------------------------------------------

def test_postponed_game_is_recorded_without_prediction(ledger):
    summary = _capture(ledger, [_observation(postponed=True, state="postponed", status="POSTPONED")])
    assert summary["outcome_counts"].get(STATUS_POSTPONED) == 1
    assert ledger.predictions() == []


def test_cancelled_game_is_recorded_without_prediction(ledger):
    summary = _capture(ledger, [_observation(state="canceled", status="CANCELLED")])
    assert summary["outcome_counts"].get(STATUS_CANCELLED) == 1
    assert ledger.predictions() == []


def test_unknown_team_is_rejected(ledger):
    with pytest.raises(ResearchError) as exc:
        _capture(ledger, [_observation(home="bdl:999")])
    assert exc.value.reason == "capture_unknown_team"


def test_duplicate_observation_in_one_batch_is_idempotent(ledger):
    observation = _observation()
    summary = _capture(ledger, [observation, observation])
    counts = summary["outcome_counts"]
    assert counts.get("INSERTED") == len(MODEL_IDS)
    assert counts.get("IDEMPOTENT_NOOP") == len(MODEL_IDS)
    assert len(ledger.predictions()) == len(MODEL_IDS)


def test_result_without_prediction_is_rejected(ledger):
    summary = reconcile_outcomes(ledger, results=[{
        "provider_game_id": "does-not-exist", "status_state": "final",
        "home_final_score": 100, "away_final_score": 90}],
        retrieved_at=KICKOFF + timedelta(hours=4))
    assert summary["rejected"][0]["reason"] == "NO_MATCHING_PREDICTION"


def test_non_final_result_does_not_enter_evaluation(ledger):
    _capture(ledger, [_observation()])
    summary = reconcile_outcomes(ledger, results=[{"provider_game_id": "900001",
                                                   "status_state": "in_progress"}],
                                 retrieved_at=KICKOFF + timedelta(hours=1))
    assert summary["skipped"][0]["reason"] == "NOT_FINAL"
    report = evaluate_shadow(ledger, bootstrap_iterations=10)
    assert report["completed_games_in_ledger"] == 0
    assert report["PRELIMINARY_EVALUATION_STATUS"] == "INSUFFICIENT_PROSPECTIVE_EVIDENCE"


def test_tied_final_score_is_rejected(ledger):
    _capture(ledger, [_observation()])
    summary = reconcile_outcomes(ledger, results=[{"provider_game_id": "900001",
                                                   "status_state": "final",
                                                   "home_final_score": 100,
                                                   "away_final_score": 100}],
                                 retrieved_at=KICKOFF + timedelta(hours=4))
    assert summary["rejected"][0]["reason"] == "INVALID_SCORE"


def test_ledger_survives_reopen(tmp_path):
    path = tmp_path / "shadow.sqlite3"
    first = ShadowLedger(path)
    _capture(first, [_observation()])
    first.close()

    second = ShadowLedger(path)
    try:
        assert len(second.predictions()) == len(MODEL_IDS)
        # 重开后仍可追加，且不重复
        summary = _capture(second, [_observation()])
        assert summary["outcome_counts"] == {"IDEMPOTENT_NOOP": len(MODEL_IDS)}
    finally:
        second.close()


def test_capture_window_missed_is_reported(ledger):
    summary = _capture(ledger, [_observation()], at=KICKOFF + timedelta(hours=1))
    assert summary["outcome_counts"].get(STATUS_TOO_LATE) == 1
    status = ledger.status()
    assert status["blocked_temporal_integrity"] == 1
    assert status["missed_capture_window"] == 0
    assert STATUS_MISSED not in summary["outcome_counts"]


# ---------------------------------------------------------------------------
# 评价
# ---------------------------------------------------------------------------

def test_evaluation_reports_insufficient_below_threshold(ledger):
    _capture(ledger, [_observation()])
    reconcile_outcomes(ledger, results=[{"provider_game_id": "900001", "status_state": "final",
                                         "home_final_score": 112, "away_final_score": 104}],
                       retrieved_at=KICKOFF + timedelta(hours=4))
    report = evaluate_shadow(ledger, bootstrap_iterations=20)
    assert report["common_cohort_games"] == 1
    assert report["PRELIMINARY_EVALUATION_STATUS"] == "INSUFFICIENT_PROSPECTIVE_EVIDENCE"
    assert report["thresholds"]["preliminary_min_games"] == PRELIMINARY_MIN_GAMES
    assert report["production_promotion_eligible"] is False


def test_evaluation_uses_only_final_results_and_same_cohort(ledger):
    _capture(ledger, [_observation("900001")])
    _capture(ledger, [_observation("900002", home="bdl:9", away="bdl:8",
                                   kickoff=KICKOFF + timedelta(days=1))],
             at=KICKOFF + timedelta(days=1) - timedelta(minutes=95))
    reconcile_outcomes(ledger, results=[{"provider_game_id": "900001", "status_state": "final",
                                         "home_final_score": 112, "away_final_score": 104}],
                       retrieved_at=KICKOFF + timedelta(hours=4))
    report = evaluate_shadow(ledger, bootstrap_iterations=20)
    assert report["completed_games_in_ledger"] == 1
    assert report["common_cohort_games"] == 1
    for entry in report["per_model"].values():
        assert entry["scored_games"] == 1
        assert entry["metrics"]["sample_count"] == 1
