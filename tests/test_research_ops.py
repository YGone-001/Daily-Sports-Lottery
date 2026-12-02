"""自动化影子运营的契约测试。

覆盖四组：调度与时间完整性、增量球队实力、请求治理、生产隔离。
全部离线；网络端口用假对象替换，绝不发真实请求。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from research.errors import ResearchError
from research.ops import (
    CAPTURE_COMPLETE,
    CAPTURE_MISSED,
    CAPTURE_WINDOW_OPEN,
    CLOCK_INJECTED,
    CLOCK_LIVE,
    FRESHNESS_POLICY,
    REASON_LATE_DISCOVERY,
    REASON_NO_CYCLE,
    REQUEST_BUDGET_POLICY,
    RUN_BLOCKED_CLOCK,
    SCHEDULE_POLICY,
    OpsStore,
    assess_team_state_freshness,
    coverage_report,
    detect_clock_regression,
    evaluate_gate,
    operational_status,
    plan_next_run,
    provider_date_of,
    provider_date_of,
    refresh_capture_status,
    resolve_clock,
    run_operational_cycle,
    seed_from_certified_dataset,
    single_instance,
)
from research.shadow import ShadowLedger, capture_policy, decide_window

UTC = timezone.utc
#: 12-04 00:00Z 开赛 → 窗口 [12-03 22:15Z, 12-03 23:30Z]
KICKOFF = datetime(2026, 12, 4, 0, 0, tzinfo=UTC)
IN_WINDOW = datetime(2026, 12, 3, 22, 20, tzinfo=UTC)

TEAM_A = ("2", "BOS")
TEAM_B = ("20", "LAL")
TEAM_C = ("9", "GSW")
TEAM_D = ("8", "DEN")


def _observation(game_id: str = "G1", *, kickoff: datetime = KICKOFF,
                 home: tuple[str, str] = TEAM_A, away: tuple[str, str] = TEAM_B,
                 status: str = "post", home_score=None, away_score=None,
                 postponed: bool = False, postseason: bool = False,
                 observed_at: datetime = IN_WINDOW) -> dict:
    return {
        "provider": "balldontlie_nba_games",
        "provider_game_id": game_id,
        "season": "2026",
        "status_state": status,
        "postponed": postponed,
        "home_team_identifier": f"bdl:{home[0]}",
        "away_team_identifier": f"bdl:{away[0]}",
        "scheduled_start_utc": kickoff.isoformat(),
        # 真实载荷一定带 date 字段；用它当 provider_date 的证据来源
        "source_date": provider_date_of({"scheduled_start_utc": kickoff.isoformat()}),
        "observed_at": observed_at.isoformat(),
        "home_team_score": home_score,
        "away_team_score": away_score,
        "period": 4,
        "postseason": postseason,
        "source_reference": "https://api.balldontlie.io/v1/games",
    }


def _seed_games(count: int = 120, *, season: int = 2026,
                base: datetime | None = None) -> list[dict]:
    base = base or datetime(2026, 11, 1, tzinfo=UTC)
    teams = [TEAM_A, TEAM_B, TEAM_C, TEAM_D]
    games = []
    for index in range(count):
        home = teams[index % len(teams)]
        away = teams[(index + 1) % len(teams)]
        games.append({
            "provider_game_id": f"S{index:04d}",
            "season": season,
            "home_code": home[1],
            "away_code": away[1],
            "home_final_score": 100 + index % 7,
            "away_final_score": 96 + index % 5,
            "scheduled_start_utc": (base + timedelta(days=index % 20, hours=index % 6)).isoformat(),
            "overtime_periods": 0,
            "regular_season_eligible": True,
        })
    return games


class FakePort:
    """按调用顺序返回预置观测，并记录每次调用。"""

    def __init__(self, batches: list[list[dict]], *, network_requests: int = 1,
                 outcome: str = "OK", status_code: int | None = 200) -> None:
        self.batches = list(batches)
        self.calls: list[list[str]] = []
        self.network_requests = network_requests
        self.outcome = outcome
        self.status_code = status_code

    def fetch(self, *, dates: list[str] | None = None, authorize: bool) -> dict:
        self.calls.append(list(dates or []))
        batch = self.batches.pop(0) if self.batches else []
        return {"status": "ACTIVE", "observations": batch,
                "network_requests": self.network_requests,
                "outcome": self.outcome, "status_code": self.status_code}


class DeniedPort:
    """模拟未授权：零请求。"""

    def __init__(self) -> None:
        self.calls = 0

    def fetch(self, *, dates=None, authorize: bool) -> dict:
        self.calls += 1
        return {"status": "DISABLED_NOT_AUTHORIZED", "observations": [],
                "network_requests": 0, "outcome": None}


@pytest.fixture()
def env(tmp_path):
    ops = OpsStore(tmp_path / "ops.sqlite3")
    ledger = ShadowLedger(tmp_path / "shadow.sqlite3")
    yield ops, ledger, tmp_path
    ledger.close()
    ops.close()


# ---------------------------------------------------------------------------
# 调度与时间完整性
# ---------------------------------------------------------------------------

def test_window_boundaries_are_exactly_105_and_30_minutes():
    policy = capture_policy()
    start = KICKOFF
    # 窗口是闭区间 [start-105min, start-30min]：两端都算有效，越界即无效
    assert decide_window(start.isoformat(), start - timedelta(minutes=105), policy).status == "VALID_PREGAME_CAPTURE"
    assert decide_window(start.isoformat(), start - timedelta(minutes=105, seconds=1), policy).status != "VALID_PREGAME_CAPTURE"
    assert decide_window(start.isoformat(), start - timedelta(minutes=30), policy).status == "VALID_PREGAME_CAPTURE"
    assert decide_window(start.isoformat(), start - timedelta(minutes=29, seconds=59), policy).status != "VALID_PREGAME_CAPTURE"
    assert decide_window(start.isoformat(), start + timedelta(minutes=1), policy).status != "VALID_PREGAME_CAPTURE"


def test_cycle_captures_inside_window_and_writes_two_models(env):
    ops, ledger, _ = env
    ops.seed_history(_seed_games(), ingested_at=datetime(2026, 11, 25, tzinfo=UTC))
    result = run_operational_cycle(ops=ops, ledger=ledger,
                                   network=FakePort([[_observation()]]),
                                   now=IN_WINDOW, clock_source=CLOCK_INJECTED, authorize_live=True)
    assert result["predictions_inserted"] == 2
    rows = ledger.predictions()
    assert {row["model_id"] for row in rows} == {"elo_probability", "production_margin_1"}
    assert {row["capture_policy_id"] for row in rows} == {capture_policy()["capture_policy_id"]}
    for row in rows:
        assert row["predicted_margin"] is None or isinstance(row["predicted_margin"], float)


def test_expired_window_is_never_backfilled(env):
    ops, ledger, _ = env
    ops.seed_history(_seed_games(), ingested_at=datetime(2026, 11, 25, tzinfo=UTC))
    late = KICKOFF + timedelta(hours=2)
    result = run_operational_cycle(ops=ops, ledger=ledger,
                                   network=FakePort([[_observation(status="post")]]),
                                   now=late, clock_source=CLOCK_INJECTED, authorize_live=True)
    assert result["predictions_inserted"] == 0
    assert ledger.predictions() == []
    status = coverage_report(ops=ops, ledger=ledger)
    assert status["missed_games"] == 1
    assert status["status_counts"][CAPTURE_MISSED] == 1


def test_missed_reason_distinguishes_no_cycle_from_late_discovery(env):
    ops, ledger, _ = env
    ops.seed_history(_seed_games(), ingested_at=datetime(2026, 11, 25, tzinfo=UTC))
    # 窗口内没有任何运行记录 → 系统停机
    ops.observe_schedule([_observation()], observed_at=IN_WINDOW)
    refresh_capture_status(ops=ops, predictions=[], now=KICKOFF + timedelta(hours=1))
    game = ops.schedule_games()[0]
    assert game["capture_status"] == CAPTURE_MISSED
    assert game["capture_reason"] == REASON_NO_CYCLE

    # 窗口关闭之后才首次发现 → 发现过晚（不可归因于停机）
    ops2 = OpsStore(Path(str(ops.path)).with_name("ops2.sqlite3"))
    ops2.observe_schedule([_observation("G2")], observed_at=KICKOFF + timedelta(hours=2))
    refresh_capture_status(ops=ops2, predictions=[], now=KICKOFF + timedelta(hours=3))
    assert ops2.schedule_games()[0]["capture_reason"] == REASON_LATE_DISCOVERY
    ops2.close()


def test_window_open_state_is_reported(env):
    ops, ledger, _ = env
    ops.seed_history(_seed_games(), ingested_at=datetime(2026, 11, 25, tzinfo=UTC))
    ops.observe_schedule([_observation()], observed_at=IN_WINDOW)
    refresh_capture_status(ops=ops, predictions=[], now=IN_WINDOW)
    assert ops.schedule_games()[0]["capture_status"] == CAPTURE_WINDOW_OPEN


def test_reschedule_keeps_revision_history_and_never_touches_predictions(env):
    ops, ledger, _ = env
    ops.seed_history(_seed_games(), ingested_at=datetime(2026, 11, 25, tzinfo=UTC))
    run_operational_cycle(ops=ops, ledger=ledger, network=FakePort([[_observation()]]),
                          now=IN_WINDOW, clock_source=CLOCK_INJECTED, authorize_live=True)
    before = ledger.predictions()

    moved = _observation(kickoff=KICKOFF + timedelta(hours=3))
    ops.observe_schedule([moved], observed_at=IN_WINDOW + timedelta(minutes=20))
    game = ops.schedule_games()[0]
    assert game["schedule_revision"] == 2
    revisions = ops.schedule_revisions()
    assert [row["change_kind"] for row in revisions] == ["DISCOVERED", "KICKOFF_MOVED"]
    # 已冻结的预测一个字节都没变
    assert ledger.predictions() == before


def test_postponed_game_is_not_captured_nor_missed(env):
    ops, ledger, _ = env
    ops.seed_history(_seed_games(), ingested_at=datetime(2026, 11, 25, tzinfo=UTC))
    run_operational_cycle(ops=ops, ledger=ledger,
                          network=FakePort([[_observation(postponed=True, status="postponed")]]),
                          now=IN_WINDOW, clock_source=CLOCK_INJECTED, authorize_live=True)
    assert ledger.predictions() == []
    game = ops.schedule_games()[0]
    assert game["capture_status"] == "POSTPONED"


def test_duplicate_cycle_is_idempotent(env):
    ops, ledger, _ = env
    ops.seed_history(_seed_games(), ingested_at=datetime(2026, 11, 25, tzinfo=UTC))
    for _ in range(2):
        run_operational_cycle(ops=ops, ledger=ledger, network=FakePort([[_observation()]]),
                              now=IN_WINDOW, clock_source=CLOCK_INJECTED, authorize_live=True)
    assert len(ledger.predictions()) == 2


def test_plan_next_run_prefers_window_open(env):
    ops, ledger, _ = env
    ops.observe_schedule([_observation()], observed_at=IN_WINDOW)
    plan = plan_next_run(ops=ops, now=IN_WINDOW)
    assert plan["reason"] == "CAPTURE_WINDOW_OPEN"
    earlier = plan_next_run(ops=ops, now=IN_WINDOW - timedelta(hours=2))
    # 缓存到期（15 分钟）早于窗口打开，因此按缓存节奏走，但必须能看到即将到来的窗口
    assert earlier["reason"] == "SCHEDULE_CACHE_EXPIRY"
    assert earlier["upcoming_windows"][0]["opens_at"] == "2026-12-03T22:15:00+00:00"


def test_single_instance_rejects_second_concurrent_run(tmp_path):
    with single_instance(directory=tmp_path, timeout=0.0):
        with pytest.raises(ResearchError) as excinfo:
            with single_instance(directory=tmp_path, timeout=0.0):
                pass
        assert excinfo.value.reason == "shadow_runner_already_running"


def test_lock_lives_in_shadow_directory_not_production(tmp_path):
    with single_instance(directory=tmp_path, timeout=0.0) as lock_path:
        assert Path(lock_path).parent == tmp_path
        assert "data" not in Path(lock_path).parts


# ---------------------------------------------------------------------------
# 时间戳与时钟
# ---------------------------------------------------------------------------

def test_live_mode_rejects_injected_clock():
    with pytest.raises(ResearchError) as excinfo:
        resolve_clock(IN_WINDOW, mode=CLOCK_LIVE)
    assert excinfo.value.reason == "injected_clock_forbidden_in_live_mode"


def test_replay_mode_requires_explicit_clock():
    with pytest.raises(ResearchError):
        resolve_clock(None, mode=CLOCK_INJECTED)


def test_naive_clock_is_rejected():
    with pytest.raises(ResearchError) as excinfo:
        resolve_clock(datetime(2026, 12, 3, 22, 0), mode=CLOCK_INJECTED)
    assert excinfo.value.reason == "naive_clock_rejected"


def test_clock_regression_blocks_the_cycle(env):
    ops, ledger, _ = env
    ops.seed_history(_seed_games(), ingested_at=datetime(2026, 11, 25, tzinfo=UTC))
    run_operational_cycle(ops=ops, ledger=ledger, network=FakePort([[_observation()]]),
                          now=IN_WINDOW, clock_source=CLOCK_INJECTED, authorize_live=True)
    assert detect_clock_regression(ops=ops, now=IN_WINDOW - timedelta(hours=1))["regression"] is True
    blocked = run_operational_cycle(ops=ops, ledger=ledger, network=FakePort([[_observation()]]),
                                    now=IN_WINDOW - timedelta(hours=1),
                                    clock_source=CLOCK_INJECTED, authorize_live=True)
    assert blocked["outcome"] == RUN_BLOCKED_CLOCK
    assert blocked["network_requests"] == 0


def test_replay_cycle_is_labelled_and_never_claims_live_clock(env):
    ops, ledger, _ = env
    ops.seed_history(_seed_games(), ingested_at=datetime(2026, 11, 25, tzinfo=UTC))
    result = run_operational_cycle(ops=ops, ledger=ledger, network=FakePort([[_observation()]]),
                                   now=IN_WINDOW, clock_source=CLOCK_INJECTED, authorize_live=True)
    assert result["clock_source"] == CLOCK_INJECTED
    run = ops.runs(limit=1)[0]
    assert run["clock_source"] == CLOCK_INJECTED


# ---------------------------------------------------------------------------
# 增量球队实力
# ---------------------------------------------------------------------------

def test_history_seed_reports_digest_and_count(env):
    ops, _, _ = env
    result = seed_from_certified_dataset(ops=ops, games=_seed_games(50),
                                         ingested_at=datetime(2026, 11, 25, tzinfo=UTC))
    assert result["inserted"] == 50
    assert len(result["seed_digest"]) == 64
    assert ops.history_status()["games"] == 50


def test_new_result_is_appended_without_duplicating(env):
    ops, _, _ = env
    seed_from_certified_dataset(ops=ops, games=_seed_games(10),
                                ingested_at=datetime(2026, 11, 25, tzinfo=UTC))
    record = {"provider_game_id": "N1", "season": "2026", "home_code": "BOS", "away_code": "LAL",
              "scheduled_start_at": "2026-12-01T00:00:00+00:00",
              "home_final_score": 110, "away_final_score": 99}
    first = ops.ingest_result(record, retrieved_at=datetime(2026, 12, 2, tzinfo=UTC))
    second = ops.ingest_result(record, retrieved_at=datetime(2026, 12, 2, 1, tzinfo=UTC))
    assert first["status"] == "INGESTED"
    assert second["status"] == "UNCHANGED"
    assert ops.history_count() == 11


def test_seed_conflict_is_recorded_not_overwritten(env):
    ops, _, _ = env
    seed_from_certified_dataset(ops=ops, games=_seed_games(5),
                                ingested_at=datetime(2026, 11, 25, tzinfo=UTC))
    seed_row = ops.history_games()[0]
    conflicting = {"provider_game_id": seed_row["provider_game_id"], "season": "2026",
                   "home_code": seed_row["home_code"], "away_code": seed_row["away_code"],
                   "scheduled_start_at": seed_row["scheduled_start_utc"],
                   "home_final_score": 1, "away_final_score": 2}
    outcome = ops.ingest_result(conflicting, retrieved_at=datetime(2026, 12, 2, tzinfo=UTC))
    assert outcome["status"] == "CONFLICT"
    assert ops.history_status()["conflicts"] == 1
    # 种子比分没有被改写
    assert ops.history_games()[0]["home_final_score"] == seed_row["home_final_score"]


def test_result_revision_is_traceable(env):
    ops, _, _ = env
    record = {"provider_game_id": "R1", "season": "2026", "home_code": "BOS", "away_code": "LAL",
              "scheduled_start_at": "2026-12-01T00:00:00+00:00",
              "home_final_score": 110, "away_final_score": 99}
    ops.ingest_result(record, retrieved_at=datetime(2026, 12, 2, tzinfo=UTC))
    revised = dict(record, home_final_score=111)
    outcome = ops.ingest_result(revised, retrieved_at=datetime(2026, 12, 2, 2, tzinfo=UTC))
    assert outcome["status"] == "REVISED"
    assert outcome["result_version"] == 2
    kinds = [row["change_kind"] for row in ops.connection.execute(
        "SELECT change_kind FROM history_revisions ORDER BY revision_id")]
    assert kinds == ["INGESTED", "REVISED"]


def test_history_excludes_results_retrieved_after_cutoff(env):
    ops, _, _ = env
    record = {"provider_game_id": "P1", "season": "2026", "home_code": "BOS", "away_code": "LAL",
              "scheduled_start_at": "2026-12-01T00:00:00+00:00",
              "home_final_score": 110, "away_final_score": 99}
    ops.ingest_result(record, retrieved_at=datetime(2026, 12, 3, tzinfo=UTC))
    early = ops.history_games(retrieved_before=datetime(2026, 12, 2, tzinfo=UTC))
    late = ops.history_games(retrieved_before=datetime(2026, 12, 4, tzinfo=UTC))
    assert early == []
    assert len(late) == 1


def test_postseason_games_are_excluded_from_team_state(env):
    ops, _, _ = env
    ops.ingest_result({"provider_game_id": "PO1", "season": "2026", "home_code": "BOS",
                       "away_code": "LAL", "scheduled_start_at": "2026-06-01T00:00:00+00:00",
                       "home_final_score": 110, "away_final_score": 99},
                      retrieved_at=datetime(2026, 6, 2, tzinfo=UTC),
                      competition_type="POSTSEASON")
    assert ops.history_games() == []
    assert ops.history_status()["postseason_games"] == 1


def test_stale_team_state_blocks_prediction(env):
    ops, ledger, _ = env
    # 只种 10 场（低于 min_history_games）→ 必须阻断
    ops.seed_history(_seed_games(10), ingested_at=datetime(2026, 11, 25, tzinfo=UTC))
    result = run_operational_cycle(ops=ops, ledger=ledger, network=FakePort([[_observation()]]),
                                   now=IN_WINDOW, clock_source=CLOCK_INJECTED, authorize_live=True)
    assert result["outcome"] == "BLOCKED_STALE_TEAM_STATE"
    assert result["predictions_inserted"] == 0
    assert ledger.predictions() == []


def test_missing_required_result_blocks_prediction(env):
    ops, _, _ = env
    seed_from_certified_dataset(ops=ops, games=_seed_games(), ingested_at=datetime(2026, 11, 25, tzinfo=UTC))
    # 一场 12-03 02:00Z 开赛的比赛已远超 settle 时长却不在历史里
    stale = _observation("MISSING", kickoff=datetime(2026, 12, 3, 2, 0, tzinfo=UTC))
    ops.observe_schedule([stale], observed_at=IN_WINDOW)
    verdict = assess_team_state_freshness(ops=ops, cutoff=IN_WINDOW)
    assert verdict["verdict"] == "BLOCKED_STALE_TEAM_STATE"
    assert verdict["reason"] == "MISSING_REQUIRED_RESULTS"
    assert verdict["overdue_count"] == 1


def test_fresh_state_passes(env):
    ops, _, _ = env
    seed_from_certified_dataset(ops=ops, games=_seed_games(), ingested_at=datetime(2026, 11, 25, tzinfo=UTC))
    ops.observe_schedule([_observation()], observed_at=IN_WINDOW)
    verdict = assess_team_state_freshness(ops=ops, cutoff=IN_WINDOW)
    assert verdict["verdict"] == "PASS"


# ---------------------------------------------------------------------------
# 请求治理
# ---------------------------------------------------------------------------

def test_daily_budget_exhaustion_blocks_requests(env):
    ops, ledger, _ = env
    ops.seed_history(_seed_games(), ingested_at=datetime(2026, 11, 25, tzinfo=UTC))
    policy = dict(REQUEST_BUDGET_POLICY, max_requests_per_day=0)
    result = run_operational_cycle(ops=ops, ledger=ledger, network=FakePort([[_observation()]]),
                                   now=IN_WINDOW, clock_source=CLOCK_INJECTED, authorize_live=True,
                                   budget_policy=policy)
    assert result["network_requests"] == 0
    assert result["predictions_inserted"] == 0


def test_per_cycle_cap_limits_requests(env):
    ops, ledger, _ = env
    ops.seed_history(_seed_games(), ingested_at=datetime(2026, 11, 25, tzinfo=UTC))
    ops.observe_schedule([_observation("OLD", kickoff=datetime(2026, 12, 3, 2, 0, tzinfo=UTC))],
                         observed_at=IN_WINDOW)
    policy = dict(REQUEST_BUDGET_POLICY, max_requests_per_cycle=1)
    port = FakePort([[_observation()], []])
    result = run_operational_cycle(ops=ops, ledger=ledger, network=port,
                                   now=IN_WINDOW, clock_source=CLOCK_INJECTED, authorize_live=True,
                                   budget_policy=policy)
    assert result["network_requests"] <= 1
    assert len(port.calls) <= 1


def test_rate_limit_opens_circuit_with_backoff(env):
    ops, ledger, _ = env
    ops.record_request(at=IN_WINDOW, cycle_id="c1", kind="SCHEDULE",
                       outcome="HTTP_429", status_code=429)
    status = ops.request_status(IN_WINDOW + timedelta(seconds=1))
    assert status["blocked_until"] is not None
    gate = ops.can_request(IN_WINDOW + timedelta(seconds=5), cycle_id="c2")
    assert gate["allowed"] is False
    assert gate["reason"] == "BACKOFF_ACTIVE"


def test_min_interval_applies_across_cycles_but_not_within_one(env):
    ops, _, _ = env
    ops.record_request(at=IN_WINDOW, cycle_id="c1", kind="SCHEDULE", outcome="OK", status_code=200)
    assert ops.can_request(IN_WINDOW + timedelta(seconds=1), cycle_id="c2")["reason"] == "MIN_INTERVAL"
    assert ops.can_request(IN_WINDOW + timedelta(seconds=1), cycle_id="c1")["allowed"] is True


def test_budget_persists_across_processes(tmp_path):
    path = tmp_path / "ops.sqlite3"
    first = OpsStore(path)
    first.record_request(at=IN_WINDOW, cycle_id="c1", kind="SCHEDULE", outcome="OK", status_code=200)
    first.close()
    second = OpsStore(path)
    try:
        assert second.request_status(IN_WINDOW)["used_today"] == 1
    finally:
        second.close()


def test_circuit_breaker_after_consecutive_failures(env):
    ops, _, _ = env
    for index in range(REQUEST_BUDGET_POLICY["max_consecutive_failures"]):
        ops.record_request(at=IN_WINDOW + timedelta(seconds=20 * index), cycle_id=f"c{index}",
                           kind="SCHEDULE", outcome="TRANSPORT_ERROR")
    gate = ops.can_request(IN_WINDOW + timedelta(hours=1), cycle_id="cx")
    assert gate["allowed"] is False
    assert gate["reason"] == "CIRCUIT_OPEN"


def test_network_port_blocks_redirects_and_reports_429(monkeypatch):
    from tools import nba_shadow_ops

    class Response:
        def __init__(self, status_code, headers=None, payload=None):
            self.status_code = status_code
            self.headers = headers or {}
            self._payload = payload or {}

        def json(self):
            return self._payload

    seen = {}

    def fake_get(url, **kwargs):
        seen.update(kwargs)
        return Response(429, {"Retry-After": "42"})

    monkeypatch.setenv("DSL_SHADOW_LIVE_CAPTURE", "1")
    monkeypatch.setenv("DSL_BDL_API_KEY", "test-key")
    monkeypatch.setattr("requests.get", fake_get)
    port = nba_shadow_ops.LiveSchedulePort()
    result = port.fetch(dates=["2026-12-03"], authorize=True)
    assert seen["allow_redirects"] is False
    assert result["outcome"] == nba_shadow_ops.OUTCOME_429
    assert result["retry_after_seconds"] == 42.0
    assert result["network_requests"] == 1
    assert result["observations"] == []


def test_network_port_blocks_3xx(monkeypatch):
    from tools import nba_shadow_ops

    class Response:
        status_code = 302
        headers = {"Location": "https://elsewhere"}

        def json(self):
            return {}

    monkeypatch.setenv("DSL_SHADOW_LIVE_CAPTURE", "1")
    monkeypatch.setenv("DSL_BDL_API_KEY", "test-key")
    monkeypatch.setattr("requests.get", lambda *a, **k: Response())
    result = nba_shadow_ops.LiveSchedulePort().fetch(dates=["2026-12-03"], authorize=True)
    assert result["outcome"] == nba_shadow_ops.OUTCOME_3XX
    assert result["network_requests"] == 1


def test_network_port_refuses_unfiltered_requests(monkeypatch):
    from tools import nba_shadow_ops

    # 不带日期过滤的 /v1/games 会翻到赛季最早的旧赛事，运营层必须拒绝
    monkeypatch.setenv("DSL_SHADOW_LIVE_CAPTURE", "1")
    monkeypatch.setenv("DSL_BDL_API_KEY", "test-key")
    called = []
    monkeypatch.setattr("requests.get", lambda *a, **k: called.append(1))
    result = nba_shadow_ops.LiveSchedulePort().fetch(dates=[], authorize=True)
    assert result["status"] == nba_shadow_ops.STATUS_BLOCKED
    assert result["reason"] == "DATES_REQUIRED"
    assert result["network_requests"] == 0
    assert called == []


def test_observations_without_kickoff_are_rejected(env):
    ops, _, _ = env
    summary = ops.observe_schedule(
        [{"provider_game_id": "X1", "status_state": "final", "scheduled_start_utc": None}],
        observed_at=IN_WINDOW)
    assert summary["rejected"] == 1
    assert summary["total"] == 0
    assert ops.schedule_games() == []


def test_unauthorized_port_makes_zero_requests(monkeypatch):
    from tools import nba_shadow_ops

    monkeypatch.delenv("DSL_SHADOW_LIVE_CAPTURE", raising=False)
    called = []
    monkeypatch.setattr("requests.get", lambda *a, **k: called.append(1))
    result = nba_shadow_ops.LiveSchedulePort().fetch(dates=[], authorize=True)
    assert result["status"] == nba_shadow_ops.STATUS_DISABLED
    assert result["network_requests"] == 0
    assert called == []


def test_unauthorized_cycle_writes_nothing(env):
    ops, ledger, _ = env
    ops.seed_history(_seed_games(), ingested_at=datetime(2026, 11, 25, tzinfo=UTC))
    result = run_operational_cycle(ops=ops, ledger=ledger, network=DeniedPort(),
                                   now=IN_WINDOW, clock_source=CLOCK_INJECTED, authorize_live=False)
    assert result["predictions_inserted"] == 0
    assert ledger.predictions() == []


# ---------------------------------------------------------------------------
# 生产隔离与证据完整性
# ---------------------------------------------------------------------------

def test_ops_store_never_writes_production_stores(tmp_path):
    from research.ops import DEFAULT_OPS_PATH

    ops = OpsStore(tmp_path / "ops.sqlite3")
    try:
        assert "data" not in Path(ops.path).parts
        assert Path(DEFAULT_OPS_PATH).parent.name == "research-shadow"
    finally:
        ops.close()


def test_scheduler_install_requires_explicit_authorization():
    from tools import nba_shadow_scheduler

    plan = nba_shadow_scheduler.build_plan()
    result = nba_shadow_scheduler.install(plan=plan, authorize=False)
    assert result["status"] == "NOT_AUTHORIZED"
    assert "schtasks" in " ".join(plan["create_argv"])
    assert "refresh" not in " ".join(plan["create_argv"]).lower()
    assert "settle" not in " ".join(plan["create_argv"]).lower()


def test_scheduler_plan_targets_only_the_ops_entry_point():
    from tools import nba_shadow_scheduler

    plan = nba_shadow_scheduler.build_plan()
    assert plan["authorization_required"] is True
    assert "shadow-run-once" in plan["wrapper_contents"]
    # 包装脚本里不得出现生产刷新 / 结算入口
    lowered = plan["wrapper_contents"].lower()
    for forbidden in ("refresh", "settle", "apply", "recover"):
        assert forbidden not in lowered
    assert plan["delete_argv"][:2] == ["schtasks", "/Delete"]


def test_evidence_gate_counts_unique_games_not_model_rows(env):
    ops, ledger, _ = env
    ops.seed_history(_seed_games(), ingested_at=datetime(2026, 11, 25, tzinfo=UTC))
    run_operational_cycle(ops=ops, ledger=ledger, network=FakePort([[_observation()]]),
                          now=IN_WINDOW, clock_source=CLOCK_INJECTED, authorize_live=True)
    assert len(ledger.predictions()) == 2
    assert evaluate_gate(ledger)["completed_paired_games"] == 0
    later = KICKOFF + timedelta(hours=3)
    run_operational_cycle(ops=ops, ledger=ledger,
                          network=FakePort([[_observation(status="final", home_score=110, away_score=101)]]),
                          now=later, clock_source=CLOCK_INJECTED, authorize_live=True)
    gate = evaluate_gate(ledger)
    assert gate["completed_paired_games"] == 1
    assert gate["prospective_evidence"] == "ACCUMULATING"
    assert gate["production_promotion_eligible"] is False


def test_operational_status_exposes_required_sections(env):
    ops, ledger, _ = env
    seed_from_certified_dataset(ops=ops, games=_seed_games(), ingested_at=datetime(2026, 11, 25, tzinfo=UTC))
    status = operational_status(ops=ops, ledger=ledger)
    for key in ("scheduler", "runs", "request_budget", "history", "coverage",
                "evaluation_gate", "thresholds", "model_freeze"):
        assert key in status
    assert status["thresholds"] == {"games": 300, "game_days": 40}
    assert status["calibration_method"] == "identity"


# ---------------------------------------------------------------------------
# 赛程日期 / 时区完整性
# ---------------------------------------------------------------------------

def test_provider_date_uses_dst_rules_not_a_fixed_offset():
    from research.ops import provider_date_of

    # 2026-07-15 是夏令时（EDT=UTC-4）：04:30Z 已是当地 00:30，属于 07-15。
    # 固定 UTC-5 会错误地算成 07-14。
    assert provider_date_of({"scheduled_start_utc": "2026-07-15T04:30:00+00:00"}) == "2026-07-15"
    # 冬季（EST=UTC-5）：04:30Z 是当地前一天 23:30。
    assert provider_date_of({"scheduled_start_utc": "2026-12-02T04:30:00+00:00"}) == "2026-12-01"


def test_provider_date_offset_switches_at_dst_boundary():
    from research.ops import _provider_tz

    tz, degraded = _provider_tz()
    assert degraded is None
    before = datetime(2026, 3, 8, 6, 30, tzinfo=UTC).astimezone(tz)
    after = datetime(2026, 3, 8, 7, 30, tzinfo=UTC).astimezone(tz)
    assert before.utcoffset() == timedelta(hours=-5)   # 春季切换前 EST
    assert after.utcoffset() == timedelta(hours=-4)    # 切换后 EDT


def test_provider_date_prefers_source_date():
    from research.ops import provider_date_of

    observation = {"source_date": "2026-12-01",
                   "scheduled_start_utc": "2026-12-02T00:00:00+00:00"}
    assert provider_date_of(observation) == "2026-12-01"


def test_provider_date_is_none_without_any_time_evidence():
    from research.ops import provider_date_of

    assert provider_date_of({"source_date": None, "scheduled_start_utc": None}) is None


def test_schedule_date_integrity_detects_mismatch(env):
    from research.ops import schedule_date_integrity

    ops, _, _ = env
    # 12-04T00:00Z 在美东是 12-03 19:00，provider_date 应为 12-03
    ops.observe_schedule([_observation()], observed_at=IN_WINDOW)
    game = ops.schedule_games()[0]
    assert game["provider_date"] == "2026-12-03"
    assert schedule_date_integrity(ops)["verdict"] == "PASS"

    ops.connection.execute("UPDATE schedule_games SET provider_date = '2026-12-04'")
    ops.connection.commit()
    result = schedule_date_integrity(ops)
    assert result["verdict"] == "BLOCKED_SCHEDULE_DATE_INTEGRITY"
    assert result["mismatch_count"] == 1


def test_cycle_blocks_capture_when_date_integrity_fails(env):
    ops, ledger, _ = env
    ops.seed_history(_seed_games(), ingested_at=datetime(2026, 11, 25, tzinfo=UTC))
    # 数据源给出的比赛日与开赛时刻在 America/New_York 下对不上 → 不得放行
    bad = dict(_observation(), source_date="2026-12-31")
    result = run_operational_cycle(ops=ops, ledger=ledger,
                                   network=FakePort([[bad]]),
                                   now=IN_WINDOW, clock_source=CLOCK_INJECTED,
                                   authorize_live=True)
    assert result["outcome"] == "BLOCKED_SCHEDULE_DATE_INTEGRITY"
    assert result["predictions_inserted"] == 0
    assert ledger.predictions() == []


# ---------------------------------------------------------------------------
# 请求预算不得被绕过
# ---------------------------------------------------------------------------

def test_rate_limit_headers_are_captured(monkeypatch):
    from tools import nba_shadow_ops

    class Response:
        status_code = 200
        headers = {"x-ratelimit-limit": "5", "x-ratelimit-remaining": "3",
                   "x-request-id": "abc"}

        def json(self):
            return {"data": [], "meta": {}}

    monkeypatch.setenv("DSL_SHADOW_LIVE_CAPTURE", "1")
    monkeypatch.setenv("DSL_BDL_API_KEY", "test-key")
    monkeypatch.setattr("requests.get", lambda *a, **k: Response())
    result = nba_shadow_ops.LiveSchedulePort().fetch(dates=["2026-12-03"], authorize=True)
    assert result["rate_limit_headers"]["x-ratelimit-limit"] == "5"
    assert result["rate_limit_headers"]["x-ratelimit-remaining"] == "3"
    # 不得采集请求头或凭据
    assert all("authorization" not in k.lower() for k in result["rate_limit_headers"])


def test_quota_headers_are_persisted_in_the_request_ledger(env):
    import json as _json

    ops, ledger, _ = env
    ops.seed_history(_seed_games(), ingested_at=datetime(2026, 11, 25, tzinfo=UTC))

    class Port:
        def fetch(self, *, dates=None, authorize):
            return {"status": "ACTIVE", "observations": [_observation()],
                    "network_requests": 1, "outcome": "OK", "status_code": 200,
                    "detail": None, "retry_after_seconds": None,
                    "rate_limit_headers": {"x-ratelimit-remaining": "4"}}

    run_operational_cycle(ops=ops, ledger=ledger, network=Port(), now=IN_WINDOW,
                          clock_source=CLOCK_INJECTED, authorize_live=True)
    row = ops.connection.execute(
        "SELECT detail FROM request_ledger ORDER BY request_id DESC LIMIT 1").fetchone()
    payload = _json.loads(row["detail"])
    assert payload["rate_limit_headers"]["x-ratelimit-remaining"] == "4"


def test_no_http_client_outside_the_network_port():
    """运营入口不得绕过统一预算端口：research/ 与 cli 里不能出现 HTTP 客户端。"""
    from pathlib import Path as _Path

    root = _Path(__file__).resolve().parents[1]
    forbidden = ("import requests", "from requests", "import httpx", "from httpx")
    offenders = []
    for path in list((root / "research").glob("*.py")):
        text = path.read_text(encoding="utf-8")
        for token in forbidden:
            if token in text:
                offenders.append(f"{path.name}:{token}")
    assert offenders == []
    # 网络访问只允许出现在 tools/ 的两个模块里
    allowed = {"nba_shadow_ops.py", "nba_shadow_live.py"}
    for path in (root / "tools").glob("nba_shadow*.py"):
        text = path.read_text(encoding="utf-8")
        if "import requests" in text:
            assert path.name in allowed
