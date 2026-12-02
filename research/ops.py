"""自动化影子运营：运营状态存储、赛程生命周期、增量历史、请求预算与单周期编排。

职责边界
--------
本模块**不联网**（沿用 ``research/`` 不导入 HTTP 客户端的不变量）。网络访问由
``tools/nba_shadow_ops.py`` 实现并通过 ``network`` 端口注入，测试用假端口替换。

两个数据库的分工
----------------
| 文件 | 语义 | 可变性 |
| --- | --- | --- |
| ``shadow.sqlite3`` | 预测与结果证据 | append-only（触发器强制） |
| ``ops.sqlite3`` | 运营状态（赛程、历史、预算、运行记录） | 可变，但每次变更留审计行 |

把运营状态与证据分开，是为了让「预测账本」保持纯追加语义：调度器每次运行都要更新
赛程状态与请求计数，如果混在同一个库里，append-only 审计会被这些正常的状态更新淹没。
"""
from __future__ import annotations

import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

from research.availability import parse_aware
from research.errors import ResearchError
from research.shadow import (
    CALIBRATION_METHOD,
    DEFAULT_LEDGER_PATH,
    FEATURE_SCHEMA_VERSION,
    MODEL_IDS,
    STATUS_MISSED,
    STATUS_VALID,
    capture_policy,
    capture_cycle,
    decide_window,
    model_freeze,
    reconcile_outcomes,
    team_elo_as_of,
)
from research import canonical_digest

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OPS_PATH = REPO_ROOT / "var" / "research-shadow" / "ops.sqlite3"
SHADOW_DIR = REPO_ROOT / "var" / "research-shadow"
LOCK_NAME = ".shadow-runner.lock"

OPS_SCHEMA_VERSION = "basketball-shadow-ops-1"
REQUEST_BUDGET_VERSION = "basketball-shadow-request-budget-1"
FRESHNESS_VERSION = "basketball-shadow-team-state-freshness-1"
SCHEDULE_POLICY_VERSION = "basketball-shadow-schedule-policy-1"

#: 请求预算（冻结）。所有物理请求——含失败请求——都计入。
REQUEST_BUDGET_POLICY = {
    "policy_version": REQUEST_BUDGET_VERSION,
    "max_requests_per_cycle": 3,
    "max_requests_per_day": 20,
    "min_interval_seconds": 60.0,
    "max_consecutive_failures": 5,
    "backoff_base_seconds": 300,
    "backoff_max_seconds": 7200,
    "honor_retry_after": True,
    "implicit_retry_allowed": False,
    "allow_redirects": False,
    "note": ("12.1s 是既有实现基线，但实测证明它**不足以**避免限流：2026-12-02 13:05-13:09Z "
             "共 5 次请求后即返回 HTTP 429（间隔 50-81s）。因此把间隔提高到 60s、每日上限降到 20，"
             "并在 429 后按指数退避熔断。失败请求同样占用预算，不允许用重试绕过上限。"),
}

#: 球队状态新鲜度（冻结）。
FRESHNESS_POLICY = {
    "policy_version": FRESHNESS_VERSION,
    "result_settle_hours": 6,
    "max_state_age_days": 10,
    "min_history_games": 100,
    "note": ("已知赛程中开赛超过 result_settle_hours 的比赛必须已进入历史，否则说明结果采集有缺口，"
             "此时禁止生成有效前瞻预测（BLOCKED_STALE_TEAM_STATE）。"),
}

#: 赛程策略（冻结）。
SCHEDULE_POLICY = {
    "policy_version": SCHEDULE_POLICY_VERSION,
    "schedule_cache_seconds": 900,
    "discovery_days_ahead": 3,
    "history_lookback_days": 4,
    "max_result_dates_per_cycle": 2,
    "note": ("15 分钟周期不等于 15 分钟必发请求：赛程缓存 900 秒，只有在缓存过期或窗口临近时才刷新。"),
}

GAME_STATUS_SCHEDULED = "SCHEDULED"
GAME_STATUS_FINAL = "FINAL"
GAME_STATUS_POSTPONED = "POSTPONED"
GAME_STATUS_CANCELLED = "CANCELLED"

CAPTURE_PENDING = "PENDING"
CAPTURE_WINDOW_OPEN = "WINDOW_OPEN"
CAPTURE_COMPLETE = "CAPTURED_COMPLETE"
CAPTURE_PARTIAL = "CAPTURED_PARTIAL"
CAPTURE_MISSED = "MISSED"
CAPTURE_POSTPONED = "POSTPONED"
CAPTURE_CANCELLED = "CANCELLED"

REASON_NO_CYCLE = "NO_CYCLE_RAN_DURING_WINDOW"
REASON_LATE_DISCOVERY = "DISCOVERED_AFTER_WINDOW_CLOSED"
REASON_CYCLE_FAILED = "CYCLE_FAILED_DURING_WINDOW"
REASON_BLOCKED = "CYCLE_BLOCKED_BY_TEMPORAL_GUARD"

RUN_OK = "OK"
RUN_NO_OP = "NO_OP"
RUN_BLOCKED_BUDGET = "BLOCKED_REQUEST_BUDGET"
RUN_BLOCKED_BACKOFF = "BLOCKED_BACKOFF"
RUN_BLOCKED_CLOCK = "BLOCKED_CLOCK_INTEGRITY"
RUN_BLOCKED_STALE = "BLOCKED_STALE_TEAM_STATE"
RUN_BLOCKED_SCHEDULE_DATE = "BLOCKED_SCHEDULE_DATE_INTEGRITY"
RUN_FAILED = "FAILED"

CLOCK_LIVE = "SYSTEM_CLOCK_LIVE"
CLOCK_INJECTED = "INJECTED_REPLAY"

BASIS_SOURCE_DATE = "SOURCE_DATE"
BASIS_DERIVED_KICKOFF = "DERIVED_KICKOFF"

COMPETITION_REGULAR = "REGULAR"
COMPETITION_POSTSEASON = "POSTSEASON"
COMPETITION_UNVERIFIED = "UNVERIFIED"

_SOURCE_SEED = "CERTIFIED_SEED"
_SOURCE_LIVE = "BALLDONTLIE_LIVE"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schedule_games (
    provider_game_id     TEXT PRIMARY KEY,
    season               TEXT,
    home_team_id         TEXT,
    away_team_id         TEXT,
    home_code            TEXT,
    away_code            TEXT,
    scheduled_start_at   TEXT,
    provider_date        TEXT,
    provider_date_basis  TEXT,
    first_observed_at    TEXT NOT NULL,
    latest_observed_at   TEXT NOT NULL,
    schedule_revision    INTEGER NOT NULL DEFAULT 1,
    game_status          TEXT NOT NULL,
    capture_window_start TEXT,
    capture_window_end   TEXT,
    capture_status       TEXT NOT NULL,
    capture_reason       TEXT,
    last_transition_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS schedule_revisions (
    revision_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    provider_game_id   TEXT NOT NULL,
    revision           INTEGER NOT NULL,
    observed_at        TEXT NOT NULL,
    scheduled_start_at TEXT,
    game_status        TEXT,
    change_kind        TEXT NOT NULL,
    detail             TEXT
);

CREATE TABLE IF NOT EXISTS history_games (
    provider_game_id     TEXT PRIMARY KEY,
    season               TEXT,
    home_code            TEXT NOT NULL,
    away_code            TEXT NOT NULL,
    scheduled_start_at   TEXT NOT NULL,
    home_final_score     INTEGER NOT NULL,
    away_final_score     INTEGER NOT NULL,
    overtime_periods     INTEGER NOT NULL DEFAULT 0,
    competition_type     TEXT NOT NULL,
    result_status        TEXT NOT NULL,
    source               TEXT NOT NULL,
    source_observed_at   TEXT,
    result_retrieved_at  TEXT NOT NULL,
    source_content_digest TEXT NOT NULL,
    result_version       INTEGER NOT NULL DEFAULT 1,
    seed_batch_id        TEXT,
    ingested_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS history_revisions (
    revision_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    provider_game_id   TEXT NOT NULL,
    result_version     INTEGER NOT NULL,
    at                 TEXT NOT NULL,
    change_kind        TEXT NOT NULL,
    home_final_score   INTEGER,
    away_final_score   INTEGER,
    detail             TEXT
);

CREATE TABLE IF NOT EXISTS history_conflicts (
    conflict_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    provider_game_id TEXT NOT NULL,
    at               TEXT NOT NULL,
    reason           TEXT NOT NULL,
    detail           TEXT
);

CREATE TABLE IF NOT EXISTS request_ledger (
    request_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    at          TEXT NOT NULL,
    cycle_id    TEXT,
    kind        TEXT NOT NULL,
    outcome     TEXT NOT NULL,
    status_code INTEGER,
    detail      TEXT
);

CREATE TABLE IF NOT EXISTS runner_runs (
    run_id                TEXT PRIMARY KEY,
    started_at            TEXT NOT NULL,
    finished_at           TEXT,
    outcome               TEXT,
    clock_source          TEXT,
    requests_used         INTEGER NOT NULL DEFAULT 0,
    schedule_observations INTEGER NOT NULL DEFAULT 0,
    predictions_inserted  INTEGER NOT NULL DEFAULT 0,
    outcomes_appended     INTEGER NOT NULL DEFAULT 0,
    history_ingested      INTEGER NOT NULL DEFAULT 0,
    next_run_at           TEXT,
    detail_json           TEXT
);

CREATE TABLE IF NOT EXISTS runner_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scheduler_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def _bj_date(moment: datetime) -> str:
    return (moment.astimezone(timezone.utc) + timedelta(hours=8)).date().isoformat()


# ---------------------------------------------------------------------------
# 运营状态存储
# ---------------------------------------------------------------------------

class OpsStore:
    """运营状态库。所有写操作都同时写一条审计行（revisions / conflicts）。"""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path or DEFAULT_OPS_PATH)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(str(self.path), timeout=30.0)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.executescript(_SCHEMA)
        self._migrate()
        self.connection.commit()

    def _migrate(self) -> None:
        """向后兼容的列迁移：已存在的库补齐新列，不改动任何既有行。"""
        columns = {row[1] for row in self.connection.execute("PRAGMA table_info(schedule_games)")}
        if "provider_date" not in columns:
            self.connection.execute("ALTER TABLE schedule_games ADD COLUMN provider_date TEXT")
        if "provider_date_basis" not in columns:
            self.connection.execute(
                "ALTER TABLE schedule_games ADD COLUMN provider_date_basis TEXT")
        # 补列前写入的行没有 provider_date：用开赛时刻按数据源时区回填，
        # 但标记为 DERIVED_KICKOFF —— 它不能当作"数据源日期"的证据。
        pending = [dict(row) for row in self.connection.execute(
            "SELECT provider_game_id, scheduled_start_at FROM schedule_games"
            " WHERE provider_date IS NULL AND scheduled_start_at IS NOT NULL")]
        for row in pending:
            derived = provider_date_of({"scheduled_start_utc": row["scheduled_start_at"]})
            if derived:
                self.connection.execute(
                    "UPDATE schedule_games SET provider_date = ?, provider_date_basis = ?"
                    " WHERE provider_game_id = ?",
                    (derived, BASIS_DERIVED_KICKOFF, row["provider_game_id"]))

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> "OpsStore":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- 赛程生命周期 ------------------------------------------------------

    def observe_schedule(self, observations: Sequence[dict], *, observed_at: datetime,
                         policy: dict | None = None,
                         first_seen_hint: dict[str, str] | None = None) -> dict:
        """记录一批赛程观测：新发现 / 时间调整 / 状态变化都留版本。

        已冻结的预测记录永远不会被赛程变化覆盖——这里只动 ``schedule_games``。
        """
        policy = policy or capture_policy()
        stamp = _iso(observed_at)
        hint = first_seen_hint or {}
        discovered = revised = unchanged = rejected = 0
        for observation in observations:
            game_id = str(observation.get("provider_game_id") or "").strip()
            if not game_id:
                rejected += 1
                continue
            # 没有可解析开赛时间的记录无法定义采集窗口，入库只会污染生命周期
            if parse_aware(observation.get("scheduled_start_utc")) is None:
                rejected += 1
                continue
            decision = decide_window(observation.get("scheduled_start_utc"), observed_at, policy)
            status = _game_status_of(observation)
            existing = self.connection.execute(
                "SELECT * FROM schedule_games WHERE provider_game_id = ?", (game_id,)).fetchone()
            if existing is None:
                first = min(filter(None, [stamp, hint.get(game_id)]))
                self.connection.execute(
                    "INSERT INTO schedule_games (provider_game_id, season, home_team_id, away_team_id,"
                    " home_code, away_code, scheduled_start_at, provider_date, provider_date_basis,"
                    " first_observed_at, latest_observed_at, schedule_revision, game_status,"
                    " capture_window_start, capture_window_end, capture_status, capture_reason,"
                    " last_transition_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (game_id, str(observation.get("season") or ""),
                     str(observation.get("home_team_identifier") or ""),
                     str(observation.get("away_team_identifier") or ""),
                     observation.get("home_code"), observation.get("away_code"),
                     decision.scheduled_start_at, provider_date_of(observation),
                     _provider_date_basis(observation), first, stamp, 1, status,
                     decision.capture_window_start, decision.prediction_cutoff_at,
                     CAPTURE_PENDING, None, stamp))
                self._append_schedule_revision(game_id, 1, stamp, decision.scheduled_start_at,
                                               status, "DISCOVERED", None)
                discovered += 1
                continue

            changed_fields = []
            if decision.scheduled_start_at and decision.scheduled_start_at != existing["scheduled_start_at"]:
                changed_fields.append(("scheduled_start_at", decision.scheduled_start_at))
            if status != existing["game_status"]:
                changed_fields.append(("game_status", status))
            derived_date = provider_date_of(observation)
            basis = _provider_date_basis(observation)
            # 观察到 source_date 时，即使日期值没变也要把依据升级为 SOURCE_DATE，
            # 否则回填行永远无法成为"数据源日期语义正确"的证据。
            if derived_date and (derived_date != existing["provider_date"]
                                 or basis != existing["provider_date_basis"]):
                changed_fields.append(("provider_date", derived_date))
                changed_fields.append(("provider_date_basis", basis))
            if changed_fields:
                revision = int(existing["schedule_revision"]) + 1
                assignments = ", ".join(f"{name} = ?" for name, _ in changed_fields)
                values = [value for _, value in changed_fields]
                self.connection.execute(
                    f"UPDATE schedule_games SET {assignments}, schedule_revision = ?,"
                    " capture_window_start = ?, capture_window_end = ?, latest_observed_at = ?,"
                    " last_transition_at = ? WHERE provider_game_id = ?",
                    (*values, revision, decision.capture_window_start, decision.prediction_cutoff_at,
                     stamp, stamp, game_id))
                kind = ("KICKOFF_MOVED" if any(n == "scheduled_start_at" for n, _ in changed_fields)
                        else "STATUS_CHANGED")
                self._append_schedule_revision(game_id, revision, stamp, decision.scheduled_start_at,
                                               status, kind, dict(changed_fields))
                revised += 1
            else:
                self.connection.execute(
                    "UPDATE schedule_games SET latest_observed_at = ? WHERE provider_game_id = ?",
                    (stamp, game_id))
                unchanged += 1
        self.connection.commit()
        return {"discovered": discovered, "revised": revised, "unchanged": unchanged,
                "rejected": rejected, "observed_at": stamp,
                "total": discovered + revised + unchanged}

    def _append_schedule_revision(self, game_id: str, revision: int, at: str, kickoff: str | None,
                                  status: str, kind: str, detail: Any) -> None:
        self.connection.execute(
            "INSERT INTO schedule_revisions (provider_game_id, revision, observed_at,"
            " scheduled_start_at, game_status, change_kind, detail) VALUES (?,?,?,?,?,?,?)",
            (game_id, revision, at, kickoff, status, kind,
             None if detail is None else json.dumps(detail, ensure_ascii=False, sort_keys=True)))

    def schedule_games(self) -> list[dict]:
        return [dict(row) for row in self.connection.execute(
            "SELECT * FROM schedule_games ORDER BY scheduled_start_at, provider_game_id")]

    def schedule_revisions(self) -> list[dict]:
        return [dict(row) for row in self.connection.execute(
            "SELECT * FROM schedule_revisions ORDER BY revision_id")]

    # -- 增量历史 ----------------------------------------------------------

    def seed_history(self, games: Sequence[dict], *, ingested_at: datetime,
                     batch_id: str | None = None) -> dict:
        """以既有认证历史数据初始化增量历史库（只插入不存在的比赛）。"""
        stamp = _iso(ingested_at)
        batch = batch_id or f"seed-{stamp}"
        inserted = skipped = 0
        for game in games:
            gid = str(game.get("provider_game_id") or "")
            home = game.get("home_code") or game.get("home_team_code")
            away = game.get("away_code") or game.get("away_team_code")
            hs, aws = game.get("home_final_score"), game.get("away_final_score")
            if not gid or not home or not away or type(hs) is not int or type(aws) is not int:
                skipped += 1
                continue
            exists = self.connection.execute(
                "SELECT 1 FROM history_games WHERE provider_game_id = ?", (gid,)).fetchone()
            if exists:
                skipped += 1
                continue
            eligible = game.get("regular_season_eligible", True)
            self.connection.execute(
                "INSERT INTO history_games (provider_game_id, season, home_code, away_code,"
                " scheduled_start_at, home_final_score, away_final_score, overtime_periods,"
                " competition_type, result_status, source, source_observed_at, result_retrieved_at,"
                " source_content_digest, result_version, seed_batch_id, ingested_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (gid, str(game.get("season") or ""), home, away,
                 str(game.get("scheduled_start_utc") or ""), hs, aws,
                 int(game.get("overtime_periods") or 0),
                 COMPETITION_REGULAR if eligible is not False else COMPETITION_POSTSEASON,
                 "FINAL", _SOURCE_SEED, str(game.get("source_observed_at") or ""),
                 stamp, canonical_digest({"seed": gid, "hs": hs, "aws": aws}),
                 1, batch, stamp))
            inserted += 1
        self.connection.commit()
        return {"batch_id": batch, "inserted": inserted, "skipped": skipped,
                "ingested_at": stamp, "total_in_store": self.history_count()}

    def ingest_result(self, game: dict, *, retrieved_at: datetime,
                      competition_type: str = COMPETITION_REGULAR) -> dict:
        """把一场已确认 FINAL 的真实结果追加进历史。重复结果不重复写入。"""
        stamp = _iso(retrieved_at)
        gid = str(game.get("provider_game_id") or "")
        home, away = game.get("home_code"), game.get("away_code")
        hs, aws = game.get("home_final_score"), game.get("away_final_score")
        if not gid or not home or not away:
            return {"status": "REJECTED", "reason": "INCOMPLETE_IDENTITY", "game_id": gid}
        if type(hs) is not int or type(aws) is not int or hs < 0 or aws < 0 or hs == aws:
            return {"status": "REJECTED", "reason": "INVALID_SCORE", "game_id": gid}
        kickoff = str(game.get("scheduled_start_at") or game.get("scheduled_start_utc") or "")
        if not kickoff:
            return {"status": "REJECTED", "reason": "MISSING_KICKOFF", "game_id": gid}

        digest = canonical_digest({"gid": gid, "hs": hs, "aws": aws, "kickoff": kickoff})
        existing = self.connection.execute(
            "SELECT * FROM history_games WHERE provider_game_id = ?", (gid,)).fetchone()
        if existing is None:
            self.connection.execute(
                "INSERT INTO history_games (provider_game_id, season, home_code, away_code,"
                " scheduled_start_at, home_final_score, away_final_score, overtime_periods,"
                " competition_type, result_status, source, source_observed_at, result_retrieved_at,"
                " source_content_digest, result_version, seed_batch_id, ingested_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (gid, str(game.get("season") or ""), home, away, kickoff, hs, aws,
                 int(game.get("overtime_periods") or 0), competition_type, "FINAL", _SOURCE_LIVE,
                 str(game.get("source_observed_at") or ""), stamp, digest, 1, None, stamp))
            self.connection.execute(
                "INSERT INTO history_revisions (provider_game_id, result_version, at, change_kind,"
                " home_final_score, away_final_score, detail) VALUES (?,?,?,?,?,?,?)",
                (gid, 1, stamp, "INGESTED", hs, aws, None))
            self.connection.commit()
            return {"status": "INGESTED", "game_id": gid, "result_version": 1}

        if existing["source_content_digest"] == digest:
            return {"status": "UNCHANGED", "game_id": gid,
                    "result_version": existing["result_version"]}
        if existing["source"] == _SOURCE_SEED and (
                existing["home_final_score"], existing["away_final_score"]) != (hs, aws):
            # 认证种子与线上结果冲突：不覆盖，留冲突记录，交人工裁决
            self.connection.execute(
                "INSERT INTO history_conflicts (provider_game_id, at, reason, detail) VALUES (?,?,?,?)",
                (gid, stamp, "SEED_CONFLICT",
                 json.dumps({"seed": [existing["home_final_score"], existing["away_final_score"]],
                             "live": [hs, aws]}, ensure_ascii=False)))
            self.connection.commit()
            return {"status": "CONFLICT", "game_id": gid, "reason": "SEED_CONFLICT"}
        revision = int(existing["result_version"]) + 1
        self.connection.execute(
            "UPDATE history_games SET home_final_score = ?, away_final_score = ?,"
            " result_version = ?, result_retrieved_at = ?, source_content_digest = ?,"
            " source = ?, ingested_at = ? WHERE provider_game_id = ?",
            (hs, aws, revision, stamp, digest, _SOURCE_LIVE, stamp, gid))
        self.connection.execute(
            "INSERT INTO history_revisions (provider_game_id, result_version, at, change_kind,"
            " home_final_score, away_final_score, detail) VALUES (?,?,?,?,?,?,?)",
            (gid, revision, stamp, "REVISED", hs, aws,
             json.dumps({"previous": [existing["home_final_score"], existing["away_final_score"]]},
                        ensure_ascii=False)))
        self.connection.commit()
        return {"status": "REVISED", "game_id": gid, "result_version": revision}

    def history_count(self) -> int:
        return int(self.connection.execute("SELECT COUNT(*) FROM history_games").fetchone()[0])

    def history_games(self, *, retrieved_before: datetime | None = None,
                      include_postseason: bool = False) -> list[dict]:
        """按时间可用性返回可消费的历史比赛（PIT 门禁在此处生效）。"""
        rows = [dict(row) for row in self.connection.execute(
            "SELECT * FROM history_games ORDER BY scheduled_start_at, provider_game_id")]
        cutoff = None if retrieved_before is None else _iso(retrieved_before)
        games = []
        for row in rows:
            if cutoff is not None and row["result_retrieved_at"] >= cutoff:
                continue
            if not include_postseason and row["competition_type"] == COMPETITION_POSTSEASON:
                continue
            games.append({
                "provider_game_id": row["provider_game_id"],
                "season": int(row["season"]) if str(row["season"]).isdigit() else row["season"],
                "home_code": row["home_code"],
                "away_code": row["away_code"],
                "home_final_score": row["home_final_score"],
                "away_final_score": row["away_final_score"],
                "scheduled_start_utc": row["scheduled_start_at"],
                "overtime_periods": row["overtime_periods"],
                "regular_season_eligible": row["competition_type"] != COMPETITION_POSTSEASON,
                "game_status": "final",
                "result_retrieved_at": row["result_retrieved_at"],
                "source": row["source"],
            })
        return games

    def history_status(self) -> dict:
        row = self.connection.execute(
            "SELECT COUNT(*) AS n, MAX(scheduled_start_at) AS latest, MAX(result_retrieved_at) AS retrieved"
            " FROM history_games").fetchone()
        by_source = {r["source"]: r["n"] for r in self.connection.execute(
            "SELECT source, COUNT(*) AS n FROM history_games GROUP BY source")}
        return {
            "games": int(row["n"] or 0),
            "latest_scheduled_start_at": row["latest"],
            "latest_result_retrieved_at": row["retrieved"],
            "by_source": by_source,
            "revisions": int(self.connection.execute(
                "SELECT COUNT(*) FROM history_revisions").fetchone()[0]),
            "conflicts": int(self.connection.execute(
                "SELECT COUNT(*) FROM history_conflicts").fetchone()[0]),
            "postseason_games": int(self.connection.execute(
                "SELECT COUNT(*) FROM history_games WHERE competition_type = ?",
                (COMPETITION_POSTSEASON,)).fetchone()[0]),
        }

    # -- 请求预算 ----------------------------------------------------------

    def request_status(self, now: datetime, policy: dict | None = None) -> dict:
        policy = policy or REQUEST_BUDGET_POLICY
        today = _bj_date(now)
        # 预算按**北京日**结算：at 存的是 UTC，必须先换算成北京日的 UTC 区间再比较，
        # 否则北京 00:00-08:00 的请求会被算到前一天。
        day_start = datetime.fromisoformat(today).replace(tzinfo=timezone.utc) - timedelta(hours=8)
        day_end = day_start + timedelta(days=1)
        used_today = int(self.connection.execute(
            "SELECT COUNT(*) FROM request_ledger WHERE at >= ? AND at < ?",
            (_iso(day_start), _iso(day_end))).fetchone()[0])
        last = self.connection.execute(
            "SELECT at, cycle_id FROM request_ledger ORDER BY request_id DESC LIMIT 1").fetchone()
        blocked_until = self.state_get("blocked_until")
        failures = int(self.state_get("consecutive_failures") or 0)
        return {
            "policy_version": policy["policy_version"],
            "day": today,
            "used_today": used_today,
            "max_per_day": policy["max_requests_per_day"],
            "remaining_today": max(0, policy["max_requests_per_day"] - used_today),
            "last_request_at": last["at"] if last else None,
            "last_request_cycle_id": last["cycle_id"] if last else None,
            "min_interval_seconds": policy["min_interval_seconds"],
            "blocked_until": blocked_until,
            "consecutive_failures": failures,
            "max_consecutive_failures": policy["max_consecutive_failures"],
        }

    def can_request(self, now: datetime, *, used_this_cycle: int = 0,
                    cycle_id: str | None = None,
                    policy: dict | None = None) -> dict:
        policy = policy or REQUEST_BUDGET_POLICY
        status = self.request_status(now, policy)
        if used_this_cycle >= policy["max_requests_per_cycle"]:
            return {"allowed": False, "reason": "CYCLE_CAP_REACHED", **status}
        if status["used_today"] >= policy["max_requests_per_day"]:
            return {"allowed": False, "reason": "DAILY_CAP_REACHED", **status}
        if status["consecutive_failures"] >= policy["max_consecutive_failures"]:
            return {"allowed": False, "reason": "CIRCUIT_OPEN", **status}
        blocked = status["blocked_until"]
        if blocked:
            until = parse_aware(blocked)
            if until is not None and now < until:
                return {"allowed": False, "reason": "BACKOFF_ACTIVE", **status}
        last = parse_aware(status["last_request_at"]) if status["last_request_at"] else None
        # 最小间隔是**跨周期**约束：同一周期内的请求由 max_requests_per_cycle 约束，
        # 否则一个周期里的第二次请求会被自己的第一次请求挡掉。
        same_cycle = cycle_id is not None and status.get("last_request_cycle_id") == cycle_id
        if last is not None and not same_cycle:
            elapsed = (now - last).total_seconds()
            if elapsed < policy["min_interval_seconds"]:
                return {"allowed": False, "reason": "MIN_INTERVAL",
                        "wait_seconds": round(policy["min_interval_seconds"] - elapsed, 3), **status}
        return {"allowed": True, "reason": "OK", **status}

    def record_request(self, *, at: datetime, cycle_id: str | None, kind: str,
                       outcome: str, status_code: int | None = None,
                       detail: str | None = None, policy: dict | None = None) -> None:
        policy = policy or REQUEST_BUDGET_POLICY
        self.connection.execute(
            "INSERT INTO request_ledger (at, cycle_id, kind, outcome, status_code, detail)"
            " VALUES (?,?,?,?,?,?)", (_iso(at), cycle_id, kind, outcome, status_code, detail))
        if outcome == "OK":
            self.connection.execute("DELETE FROM runner_state WHERE key = 'consecutive_failures'")
            self.connection.execute("DELETE FROM runner_state WHERE key = 'blocked_until'")
        else:
            failures = int(self.state_get("consecutive_failures") or 0) + 1
            self.state_set("consecutive_failures", str(failures))
            if outcome == "HTTP_429":
                delay = policy["backoff_base_seconds"] * (2 ** max(0, failures - 1))
                delay = min(delay, policy["backoff_max_seconds"])
                self.state_set("blocked_until", _iso(at + timedelta(seconds=delay)))
            elif failures >= policy["max_consecutive_failures"]:
                self.state_set("blocked_until",
                               _iso(at + timedelta(seconds=policy["backoff_max_seconds"])))
        self.connection.commit()

    # -- 运行记录 ----------------------------------------------------------

    def state_get(self, key: str) -> str | None:
        row = self.connection.execute(
            "SELECT value FROM runner_state WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def state_set(self, key: str, value: str) -> None:
        self.connection.execute(
            "INSERT INTO runner_state (key, value) VALUES (?,?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
        self.connection.commit()

    def start_run(self, *, started_at: datetime, clock_source: str) -> str:
        run_id = f"run-{_iso(started_at)}-{uuid.uuid4().hex[:8]}"
        self.connection.execute(
            "INSERT INTO runner_runs (run_id, started_at, clock_source) VALUES (?,?,?)",
            (run_id, _iso(started_at), clock_source))
        self.connection.commit()
        return run_id

    def finish_run(self, run_id: str, *, finished_at: datetime, outcome: str,
                   requests_used: int = 0, schedule_observations: int = 0,
                   predictions_inserted: int = 0, outcomes_appended: int = 0,
                   history_ingested: int = 0, next_run_at: datetime | None = None,
                   detail: dict | None = None) -> None:
        self.connection.execute(
            "UPDATE runner_runs SET finished_at = ?, outcome = ?, requests_used = ?,"
            " schedule_observations = ?, predictions_inserted = ?, outcomes_appended = ?,"
            " history_ingested = ?, next_run_at = ?, detail_json = ? WHERE run_id = ?",
            (_iso(finished_at), outcome, requests_used, schedule_observations,
             predictions_inserted, outcomes_appended, history_ingested,
             None if next_run_at is None else _iso(next_run_at),
             None if detail is None else json.dumps(detail, ensure_ascii=False, sort_keys=True),
             run_id))
        if outcome in (RUN_OK, RUN_NO_OP):
            self.state_set("last_success_at", _iso(finished_at))
        self.state_set("last_run_at", _iso(finished_at))
        self.state_set("last_outcome", outcome)
        if next_run_at is not None:
            self.state_set("next_run_at", _iso(next_run_at))
        self.connection.commit()

    def runs(self, limit: int = 50) -> list[dict]:
        return [dict(row) for row in self.connection.execute(
            "SELECT * FROM runner_runs ORDER BY started_at DESC LIMIT ?", (limit,))]

    def runs_between(self, start: datetime, end: datetime) -> list[dict]:
        return [dict(row) for row in self.connection.execute(
            "SELECT * FROM runner_runs WHERE started_at >= ? AND started_at <= ?"
            " ORDER BY started_at", (_iso(start), _iso(end)))]

    # -- 调度器状态 --------------------------------------------------------

    def scheduler_state(self) -> dict:
        return {row["key"]: row["value"] for row in self.connection.execute(
            "SELECT key, value FROM scheduler_state")}

    def set_scheduler_state(self, **values: Any) -> None:
        for key, value in values.items():
            self.connection.execute(
                "INSERT INTO scheduler_state (key, value) VALUES (?,?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, str(value)))
        self.connection.commit()


def _game_status_of(observation: dict) -> str:
    state = str(observation.get("status_state") or "").strip().lower()
    if observation.get("postponed") is True or state == "postponed":
        return GAME_STATUS_POSTPONED
    if state in ("canceled", "cancelled"):
        return GAME_STATUS_CANCELLED
    if state == "final":
        return GAME_STATUS_FINAL
    return GAME_STATUS_SCHEDULED


#: 数据源的 ``dates`` 参数按**美国东部比赛日**过滤（实测请求 ``2026-12-02`` 返回的是
#: UTC ``2026-12-03T00:00Z`` 开赛的比赛，对应美东 ``12-01 19:00``）。
#: 因此日期换算必须用带夏令时规则的 IANA 时区，**不能**用固定 UTC-5：
#: 夏季（EDT=UTC-4）的 UTC 04:00-05:00 区间会差一天。
PROVIDER_DATE_TIMEZONE = "America/New_York"
PROVIDER_DATE_FALLBACK_HOURS = 5  # 仅在没有 tzdata 时降级使用，且会被标记为 degraded


def _provider_tz():
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(PROVIDER_DATE_TIMEZONE), None
    except Exception:  # noqa: BLE001 - 缺 tzdata 时降级，但不静默
        return timezone(timedelta(hours=-PROVIDER_DATE_FALLBACK_HOURS)), "TZDATA_UNAVAILABLE"


def _provider_date_basis(observation: dict) -> str:
    explicit = observation.get("source_date")
    if isinstance(explicit, str) and len(explicit.strip()) == 10:
        return BASIS_SOURCE_DATE
    return BASIS_DERIVED_KICKOFF


def provider_date_of(observation: dict) -> str | None:
    """数据源比赛日：优先用 ``source_date``，缺失时按 America/New_York 换算。"""
    explicit = observation.get("source_date")
    if isinstance(explicit, str) and len(explicit.strip()) == 10:
        return explicit.strip()
    start = parse_aware(observation.get("scheduled_start_utc"))
    if start is None:
        return None
    tz, _degraded = _provider_tz()
    return start.astimezone(tz).date().isoformat()


def schedule_date_integrity(ops: "OpsStore") -> dict:
    """核对 ``provider_date`` 与开赛时刻是否自洽。

    只要有一条记录对不上，就说明日期映射假设不成立，此时不得放行预测。
    """
    mismatches = []
    checked = 0
    derived_rows = 0
    for game in ops.schedule_games():
        if not game.get("provider_date"):
            continue
        start = parse_aware(game["scheduled_start_at"])
        if start is None:
            continue
        if game.get("provider_date_basis") != BASIS_SOURCE_DATE:
            # 回填得到的日期不能作为"数据源日期语义正确"的证据
            derived_rows += 1
            continue
        checked += 1
        expected = provider_date_of({"scheduled_start_utc": game["scheduled_start_at"]})
        if expected and expected != game["provider_date"]:
            mismatches.append({"provider_game_id": game["provider_game_id"],
                               "provider_date": game["provider_date"],
                               "derived_from_kickoff": expected,
                               "scheduled_start_at": game["scheduled_start_at"]})
    _tz, degraded = _provider_tz()
    verdict = "PASS" if (checked and not mismatches and not degraded) else (
        "BLOCKED_SCHEDULE_DATE_INTEGRITY" if (mismatches or degraded or not checked) else "PASS")
    return {
        "verdict": verdict,
        "timezone": PROVIDER_DATE_TIMEZONE,
        "tzdata_degraded": degraded,
        "checked_games": checked,
        "derived_rows_not_evidence": derived_rows,
        "mismatch_count": len(mismatches),
        "mismatches": mismatches[:10],
        "note": ("provider_date 来自数据源 source_date；此检查把它与开赛时刻在 "
                 "America/New_York 下的日期对比，用于证明日期映射假设成立"),
    }


def competition_type_of(observation: dict) -> str:
    """常规赛 / 季后赛判定，来自数据源的 ``postseason`` 字段。"""
    value = observation.get("postseason")
    if value is True:
        return COMPETITION_POSTSEASON
    if value is False:
        return COMPETITION_REGULAR
    # 字段缺失时保守处理：5-9 月属季后赛/休赛期，未确认就排除，避免污染球队实力；
    # 10-4 月标为 UNVERIFIED 并在健康报告里计数，而不是静默当成常规赛。
    start = parse_aware(observation.get("scheduled_start_utc"))
    if start is not None and start.month in (5, 6, 7, 8, 9):
        return COMPETITION_POSTSEASON
    return COMPETITION_UNVERIFIED


@contextmanager
def single_instance(lock_name: str = LOCK_NAME, *, timeout: float = 0.0,
                    directory: Path | None = None):
    """跨进程单实例保护（复用 ``utils.concurrency.acquire_sidecar_lock``）。

    锁文件放在影子目录，不碰 ``data/``，也不占用生产 refresh 的锁——
    影子运营与生产刷新可以并行，互不阻塞。
    """
    from utils.concurrency import SidecarLockBusy, acquire_sidecar_lock

    target = Path(directory or SHADOW_DIR)
    target.mkdir(parents=True, exist_ok=True)
    try:
        with acquire_sidecar_lock(lock_name, data_dir=str(target), timeout=timeout) as lock_path:
            yield lock_path
    except SidecarLockBusy as exc:
        raise ResearchError("shadow_runner_already_running", detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# 数据新鲜度与时钟
# ---------------------------------------------------------------------------

def assess_team_state_freshness(*, ops: OpsStore, cutoff: datetime,
                                policy: dict | None = None) -> dict:
    """预测前的数据新鲜度门禁。

    判据不是「历史最后一场有多新」，而是「**已知**的、开赛已超过 settle 时长的比赛
    是否都进了历史」。后者能抓到「结果采集断了两天」这种真实缺口，前者不能。
    """
    policy = policy or FRESHNESS_POLICY
    settle = cutoff - timedelta(hours=policy["result_settle_hours"])
    history_ids = {row["provider_game_id"] for row in ops.connection.execute(
        "SELECT provider_game_id FROM history_games")}
    schedule = ops.schedule_games()
    overdue, unverified = [], 0
    for game in schedule:
        start = parse_aware(game["scheduled_start_at"])
        if start is None or start > settle:
            continue
        if game["game_status"] in (GAME_STATUS_POSTPONED, GAME_STATUS_CANCELLED):
            continue
        if game["provider_game_id"] not in history_ids:
            overdue.append({"provider_game_id": game["provider_game_id"],
                            "scheduled_start_at": game["scheduled_start_at"],
                            "game_status": game["game_status"]})
    unverified = int(ops.connection.execute(
        "SELECT COUNT(*) FROM history_games WHERE competition_type = ?",
        (COMPETITION_UNVERIFIED,)).fetchone()[0])
    status = ops.history_status()
    total = status["games"]
    if total < policy["min_history_games"]:
        verdict, reason = "BLOCKED_STALE_TEAM_STATE", "INSUFFICIENT_HISTORY"
    elif overdue:
        verdict, reason = "BLOCKED_STALE_TEAM_STATE", "MISSING_REQUIRED_RESULTS"
    else:
        verdict, reason = "PASS", "OK"
    latest = parse_aware(status["latest_scheduled_start_at"]) if status["latest_scheduled_start_at"] else None
    age_days = None if latest is None else round((cutoff - latest).total_seconds() / 86400.0, 3)
    if verdict == "PASS" and age_days is not None and age_days > policy["max_state_age_days"] \
            and not overdue:
        # 没有已知缺口时，长时间无比赛是合法休赛期，不阻断，但如实标注
        reason = "NO_RECENT_GAMES_BUT_NO_KNOWN_GAP"
    return {
        "policy_version": policy["policy_version"],
        "verdict": verdict,
        "reason": reason,
        "history_games": total,
        "latest_history_start_at": status["latest_scheduled_start_at"],
        "state_age_days": age_days,
        "overdue_games": overdue[:20],
        "overdue_count": len(overdue),
        "eligibility_unverified_games": unverified,
        "cutoff": _iso(cutoff),
        "settle_hours": policy["result_settle_hours"],
    }


def resolve_clock(now: datetime | None, *, mode: str) -> dict:
    """真实运营必须用系统时钟；注入时间只允许用于离线重放。"""
    if mode == CLOCK_LIVE:
        if now is not None:
            raise ResearchError(
                "injected_clock_forbidden_in_live_mode",
                detail="真实运营模式不接受外部传入时间，必须使用系统时钟")
        moment = datetime.now(timezone.utc)
        return {"clock_source": CLOCK_LIVE, "now": moment, "injected": False}
    if now is None:
        raise ResearchError("injected_clock_required", detail="重放模式必须显式提供时间")
    if now.tzinfo is None:
        raise ResearchError("naive_clock_rejected", detail="时间必须带时区")
    return {"clock_source": CLOCK_INJECTED, "now": now.astimezone(timezone.utc), "injected": True}


def detect_clock_regression(*, ops: OpsStore, now: datetime) -> dict:
    """检测系统时钟回拨：新时间早于上一次成功运行时间即视为异常。"""
    last = parse_aware(ops.state_get("last_run_at") or "")
    if last is None:
        return {"regression": False, "last_run_at": None, "delta_seconds": None}
    delta = (now - last).total_seconds()
    return {"regression": delta < 0, "last_run_at": _iso(last), "delta_seconds": round(delta, 3)}


# ---------------------------------------------------------------------------
# 采集状态（漏采独立推导）
# ---------------------------------------------------------------------------

def refresh_capture_status(*, ops: OpsStore, predictions: Sequence[dict],
                           now: datetime, policy: dict | None = None) -> dict:
    """由「赛程生命周期 + 预测记录 + 运行记录」独立推导每场比赛的采集状态。

    这是对前序 ``missed_capture_window`` 计数器盲区的修复：计数器只在「窗口打开时
    跑过周期」才递增，若整段窗口内一次都没跑，计数器保持 0 而比赛已永久不可采集。
    """
    policy = policy or capture_policy()
    by_game: dict[str, set[str]] = {}
    for row in predictions:
        by_game.setdefault(row["game_id"], set()).add(row["model_id"])

    runs = [row for row in ops.connection.execute(
        "SELECT started_at, outcome FROM runner_runs WHERE finished_at IS NOT NULL")]
    run_points = [(parse_aware(r["started_at"]), r["outcome"]) for r in runs]
    run_points = [(t, o) for t, o in run_points if t is not None]

    counts: dict[str, int] = {}
    reasons: dict[str, int] = {}
    updates = []
    for game in ops.schedule_games():
        window_start = parse_aware(game["capture_window_start"])
        window_end = parse_aware(game["capture_window_end"])
        models = by_game.get(game["provider_game_id"], set())
        status, reason = CAPTURE_PENDING, None
        if game["game_status"] == GAME_STATUS_POSTPONED:
            status, reason = CAPTURE_POSTPONED, None
        elif game["game_status"] == GAME_STATUS_CANCELLED:
            status, reason = CAPTURE_CANCELLED, None
        elif len(models) >= len(MODEL_IDS):
            status = CAPTURE_COMPLETE
        elif models:
            status, reason = CAPTURE_PARTIAL, "SINGLE_MODEL_ONLY"
        elif window_end is not None and now >= window_end:
            first_seen = parse_aware(game["first_observed_at"])
            in_window = [o for t, o in run_points
                         if window_start is not None and window_start <= t <= window_end]
            if first_seen is not None and first_seen > window_end:
                status, reason = CAPTURE_MISSED, REASON_LATE_DISCOVERY
            elif not in_window:
                status, reason = CAPTURE_MISSED, REASON_NO_CYCLE
            elif any(o.startswith("BLOCKED") for o in in_window):
                status, reason = CAPTURE_MISSED, REASON_BLOCKED
            elif any(o == RUN_FAILED for o in in_window):
                status, reason = CAPTURE_MISSED, REASON_CYCLE_FAILED
            else:
                status, reason = CAPTURE_MISSED, REASON_BLOCKED
        elif window_start is not None and now >= window_start:
            status = CAPTURE_WINDOW_OPEN
        counts[status] = counts.get(status, 0) + 1
        if reason:
            reasons[reason] = reasons.get(reason, 0) + 1
        if status != game["capture_status"] or reason != game["capture_reason"]:
            updates.append((status, reason, game["provider_game_id"]))
    for status, reason, game_id in updates:
        ops.connection.execute(
            "UPDATE schedule_games SET capture_status = ?, capture_reason = ?"
            " WHERE provider_game_id = ?", (status, reason, game_id))
    ops.connection.commit()
    return {"status_counts": dict(sorted(counts.items())),
            "missed_reasons": dict(sorted(reasons.items())),
            "updated_rows": len(updates)}


# ---------------------------------------------------------------------------
# 下一次执行时间
# ---------------------------------------------------------------------------

def plan_next_run(*, ops: OpsStore, now: datetime,
                  policy: dict | None = None) -> dict:
    """根据赛程窗口与缓存时效计算下一次建议执行时间（不依赖硬编码比赛时间）。"""
    policy = policy or SCHEDULE_POLICY
    cadence = timedelta(seconds=policy["schedule_cache_seconds"])
    candidate = now + cadence
    reason = "SCHEDULE_CACHE_EXPIRY"
    upcoming = []
    for game in ops.schedule_games():
        window_start = parse_aware(game["capture_window_start"])
        window_end = parse_aware(game["capture_window_end"])
        if window_start is None or window_end is None:
            continue
        if window_start <= now <= window_end:
            return {"next_run_at": _iso(now + timedelta(seconds=60)),
                    "reason": "CAPTURE_WINDOW_OPEN", "window_games": [game["provider_game_id"]]}
        if window_start > now:
            upcoming.append((window_start, game["provider_game_id"]))
    if upcoming:
        upcoming.sort()
        earliest = upcoming[0][0]
        if earliest < candidate:
            candidate = earliest
            reason = "CAPTURE_WINDOW_OPENS"
    if candidate <= now:
        candidate = now + timedelta(seconds=60)
    return {"next_run_at": _iso(candidate), "reason": reason,
            "upcoming_windows": [{"opens_at": _iso(t), "game_id": g} for t, g in upcoming[:5]]}


# ---------------------------------------------------------------------------
# 单周期编排
# ---------------------------------------------------------------------------

def _result_record(observation: dict) -> dict:
    return {
        "provider_game_id": str(observation.get("provider_game_id")),
        "status_state": observation.get("status_state"),
        "postponed": observation.get("postponed"),
        "home_final_score": observation.get("home_team_score"),
        "away_final_score": observation.get("away_team_score"),
        "result_source": "BALLDONTLIE_SCHEDULE_PAYLOAD",
    }


def _history_record(observation: dict) -> dict | None:
    from utils.nba_schedule import resolve_provider_team_code

    home = resolve_provider_team_code(observation.get("home_team_identifier"))
    away = resolve_provider_team_code(observation.get("away_team_identifier"))
    if not home or not away or home == away:
        return None
    return {
        "provider_game_id": str(observation.get("provider_game_id")),
        "season": str(observation.get("season") or ""),
        "home_code": home,
        "away_code": away,
        "scheduled_start_at": observation.get("scheduled_start_utc"),
        "home_final_score": observation.get("home_team_score"),
        "away_final_score": observation.get("away_team_score"),
        "overtime_periods": int(observation.get("overtime_periods") or 0),
        "source_observed_at": observation.get("observed_at"),
    }


def _dates_needing_results(ops: OpsStore, *, now: datetime, policy: dict) -> list[str]:
    """找出「已经开赛足够久、但历史里还没有」的北京日期，用于增量补结果。"""
    settle = now - timedelta(hours=FRESHNESS_POLICY["result_settle_hours"])
    lookback = now - timedelta(days=policy["history_lookback_days"])
    history_ids = {row["provider_game_id"] for row in ops.connection.execute(
        "SELECT provider_game_id FROM history_games")}
    dates: list[str] = []
    for game in ops.schedule_games():
        start = parse_aware(game["scheduled_start_at"])
        if start is None or start > settle or start < lookback:
            continue
        if game["game_status"] in (GAME_STATUS_POSTPONED, GAME_STATUS_CANCELLED):
            continue
        if game["provider_game_id"] in history_ids:
            continue
        day = game.get("provider_date") or provider_date_of(
            {"scheduled_start_utc": game["scheduled_start_at"]})
        if day not in dates:
            dates.append(day)
    return sorted(dates)[:policy["max_result_dates_per_cycle"]]


def discovery_dates(now: datetime, policy: dict | None = None) -> list[str]:
    """赛程发现窗口：北京"昨天"到"未来 N 天"，一次请求覆盖。"""
    policy = policy or SCHEDULE_POLICY
    today = datetime.fromisoformat(_bj_date(now))
    return [(today + timedelta(days=offset)).date().isoformat()
            for offset in range(-1, policy["discovery_days_ahead"] + 1)]


def _needs_schedule_refresh(ops: OpsStore, *, now: datetime, policy: dict) -> bool:
    last = parse_aware(ops.state_get("last_schedule_refresh_at") or "")
    if last is None:
        return True
    # 上一次刷新没有留下任何可用赛程（例如载荷被整体拒绝）时，缓存不能当成"已刷新"
    if not ops.schedule_games():
        return True
    if (now - last).total_seconds() >= policy["schedule_cache_seconds"]:
        return True
    for game in ops.schedule_games():
        window_start = parse_aware(game["capture_window_start"])
        window_end = parse_aware(game["capture_window_end"])
        if window_start is None or window_end is None:
            continue
        # 窗口临近或正打开时必须拿最新赛程（可能改期）
        if now >= window_start - timedelta(seconds=policy["schedule_cache_seconds"]):
            return True
    return False


def run_operational_cycle(*, ops: OpsStore, ledger, network, now: datetime,
                          clock_source: str, authorize_live: bool,
                          policy: dict | None = None,
                          freshness_policy: dict | None = None,
                          schedule_policy: dict | None = None,
                          budget_policy: dict | None = None,
                          dry_run: bool = False) -> dict:
    """执行一个完整运营周期。

    ``network`` 只需提供 ``fetch(dates=[...], authorize=bool) -> dict``。
    真实模式拒绝注入时间；重放模式的一切写入都带 ``INJECTED_REPLAY`` 标记。
    """
    policy = policy or capture_policy()
    schedule_policy = schedule_policy or SCHEDULE_POLICY
    budget_policy = budget_policy or REQUEST_BUDGET_POLICY
    freshness_policy = freshness_policy or FRESHNESS_POLICY

    regression = detect_clock_regression(ops=ops, now=now)
    if regression["regression"]:
        return {"outcome": RUN_BLOCKED_CLOCK, "detail": regression,
                "predictions_inserted": 0, "network_requests": 0}

    run_id = ops.start_run(started_at=now, clock_source=clock_source)
    requests_used = 0
    observations: dict[str, dict] = {}
    fetch_log: list[dict] = []

    def _fetch(dates: list[str], kind: str) -> list[dict]:
        nonlocal requests_used
        gate = ops.can_request(now, used_this_cycle=requests_used, cycle_id=run_id,
                               policy=budget_policy)
        if not gate["allowed"]:
            fetch_log.append({"kind": kind, "dates": dates, "blocked": gate["reason"]})
            return []
        result = network.fetch(dates=dates, authorize=authorize_live)
        if result.get("status") != "ACTIVE":
            fetch_log.append({"kind": kind, "dates": dates,
                              "status": result.get("status"), "reason": result.get("reason")})
            return []
        made = int(result.get("network_requests") or 0)
        requests_used += made
        if made:
            # 配额相关响应头随请求一起入库，作为 G3 授权证据；不含请求头与凭据
            headers = result.get("rate_limit_headers") or {}
            detail_payload = {"detail": result.get("detail"),
                              "retry_after_seconds": result.get("retry_after_seconds"),
                              "rate_limit_headers": headers}
            ops.record_request(at=now, cycle_id=run_id, kind=kind,
                               outcome=str(result.get("outcome") or "OK"),
                               status_code=result.get("status_code"),
                               detail=json.dumps(detail_payload, ensure_ascii=False,
                                                 sort_keys=True),
                               policy=budget_policy)
        fetch_log.append({"kind": kind, "dates": dates, "status": "ACTIVE",
                          "requests": made, "observations": len(result.get("observations") or [])})
        return list(result.get("observations") or [])

    # 0) 首次发现时间取更早的真实证据（账本里的历史采集尝试）
    first_seen_hint: dict[str, str] = {}
    for attempt in ledger.capture_attempts():
        gid = attempt["game_id"]
        stamp = attempt["attempted_at"]
        if gid and (gid not in first_seen_hint or stamp < first_seen_hint[gid]):
            first_seen_hint[gid] = stamp

    # 1) 赛程刷新（先落库，后续步骤才能依据最新赛程决定要补哪些日期的结果）
    schedule_refreshed = False
    if _needs_schedule_refresh(ops, now=now, policy=schedule_policy):
        fetched = _fetch(discovery_dates(now, schedule_policy), "SCHEDULE")
        if fetched:
            schedule_refreshed = True
            for observation in fetched:
                observations[str(observation.get("provider_game_id"))] = observation
            ops.state_set("last_schedule_refresh_at", _iso(now))
            ops.observe_schedule(fetched, observed_at=now, policy=policy,
                                 first_seen_hint=first_seen_hint)

    # 2) 增量历史（先补结果，再算 Elo）
    history_ingested = 0
    history_rejected: dict[str, int] = {}

    def _absorb(observation: dict) -> None:
        nonlocal history_ingested
        if _game_status_of(observation) != GAME_STATUS_FINAL:
            return
        record = _history_record(observation)
        if record is None:
            history_rejected["INCOMPLETE_IDENTITY"] = history_rejected.get("INCOMPLETE_IDENTITY", 0) + 1
            return
        outcome = ops.ingest_result(record, retrieved_at=now,
                                    competition_type=competition_type_of(observation))
        if outcome["status"] in ("INGESTED", "REVISED"):
            history_ingested += 1
        elif outcome["status"] in ("REJECTED", "CONFLICT"):
            key = f"{outcome['status']}:{outcome.get('reason', '')}"
            history_rejected[key] = history_rejected.get(key, 0) + 1

    # 2a) 本周期已取到的观测里就有最近完赛结果——不额外发请求
    for observation in list(observations.values()):
        _absorb(observation)

    # 2b) 发现窗口覆盖不到的更早缺口，按数据源比赛日补
    for day in _dates_needing_results(ops, now=now, policy=schedule_policy):
        fetched = _fetch([day], "RESULTS")
        for observation in fetched:
            observations[str(observation.get("provider_game_id"))] = observation
            _absorb(observation)

    # 3) 结果观测也更新赛程生命周期（状态可能已变成 FINAL）
    if observations:
        ops.observe_schedule(list(observations.values()), observed_at=now, policy=policy,
                             first_seen_hint=first_seen_hint)

    # 4) 门禁（在预测之前）：日期映射必须自洽，球队状态必须新鲜
    date_integrity = schedule_date_integrity(ops)
    freshness = assess_team_state_freshness(ops=ops, cutoff=now, policy=freshness_policy)

    # 5) 采集
    capture_summary = {"outcome_counts": {}, "details": []}
    predictions_inserted = 0
    if date_integrity["verdict"] != "PASS":
        capture_summary = {"outcome_counts": {RUN_BLOCKED_SCHEDULE_DATE: 1}, "details": [],
                           "blocked": date_integrity}
    elif freshness["verdict"] != "PASS":
        capture_summary = {"outcome_counts": {RUN_BLOCKED_STALE: 1}, "details": [],
                           "blocked": freshness}
    else:
        history = ops.history_games(retrieved_before=now)
        in_window = [o for o in observations.values()
                     if decide_window(o.get("scheduled_start_utc"), now, policy).status == STATUS_VALID]
        if in_window and not dry_run:
            capture_summary = capture_cycle(ledger, observations=in_window, history=history,
                                            captured_at=now, policy=policy)
            predictions_inserted = sum(
                count for status, count in capture_summary["outcome_counts"].items()
                if status in ("INSERTED", "IDEMPOTENT_NOOP"))

    # 6) 结果关联（复用本周期已取到的观测，零额外请求）
    outcomes_appended = 0
    reconcile_summary = {"appended": [], "skipped": [], "rejected": []}
    if observations and not dry_run:
        existing = ledger.outcomes()
        pending = [row for row in ledger.predictions() if row["game_id"] not in existing]
        results = [_result_record(observations[row["game_id"]]) for row in pending
                   if row["game_id"] in observations]
        if results:
            reconcile_summary = reconcile_outcomes(ledger, results=results, retrieved_at=now)
            outcomes_appended = len(reconcile_summary["appended"])

    # 7) 采集状态推导（含漏采）
    capture_status = refresh_capture_status(ops=ops, predictions=ledger.predictions(),
                                            now=now, policy=policy)

    # 8) 下一次执行时间
    plan = plan_next_run(ops=ops, now=now, policy=schedule_policy)
    next_run_at = parse_aware(plan["next_run_at"])

    outcome = RUN_OK if (schedule_refreshed or history_ingested or predictions_inserted
                         or outcomes_appended) else RUN_NO_OP
    if date_integrity["verdict"] != "PASS":
        outcome = RUN_BLOCKED_SCHEDULE_DATE
    elif freshness["verdict"] != "PASS":
        outcome = RUN_BLOCKED_STALE

    detail = {
        "run_id": run_id,
        "clock_source": clock_source,
        "schedule_refreshed": schedule_refreshed,
        "history_ingested": history_ingested,
        "history_rejected": history_rejected,
        "freshness": freshness,
        "schedule_date_integrity": date_integrity,
        "capture": capture_summary,
        "reconcile": {k: len(v) for k, v in reconcile_summary.items() if isinstance(v, list)},
        "final_outcomes_in_ledger": reconcile_summary.get("final_outcomes_in_ledger"),
        "capture_status": capture_status,
        "fetch_log": fetch_log,
        "next_run": plan,
        "request_budget": ops.request_status(now, budget_policy),
    }
    if not dry_run:
        ops.finish_run(run_id, finished_at=now, outcome=outcome, requests_used=requests_used,
                       schedule_observations=len(observations),
                       predictions_inserted=predictions_inserted,
                       outcomes_appended=outcomes_appended, history_ingested=history_ingested,
                       next_run_at=next_run_at, detail=detail)
    return {
        "outcome": outcome,
        "run_id": run_id,
        "clock_source": clock_source,
        "network_requests": requests_used,
        "schedule_refreshed": schedule_refreshed,
        "schedule_observations": len(observations),
        "history_ingested": history_ingested,
        "history_rejected": history_rejected,
        "predictions_inserted": predictions_inserted,
        "outcomes_appended": outcomes_appended,
        "capture_outcome_counts": capture_summary.get("outcome_counts", {}),
        "freshness": freshness,
        "schedule_date_integrity": date_integrity,
        "capture_status": capture_status,
        "next_run_at": plan["next_run_at"],
        "next_run_reason": plan["reason"],
        "fetch_log": fetch_log,
        "dry_run": dry_run,
    }


# ---------------------------------------------------------------------------
# 覆盖率与运营状态
# ---------------------------------------------------------------------------

def coverage_report(*, ops: OpsStore, ledger) -> dict:
    """采集覆盖率。分母是**已观测赛程**，不是「跑过预测的比赛」。"""
    predictions = ledger.predictions()
    by_game: dict[str, set[str]] = {}
    for row in predictions:
        by_game.setdefault(row["game_id"], set()).add(row["model_id"])
    games = ops.schedule_games()
    counts: dict[str, int] = {}
    reasons: dict[str, int] = {}
    for game in games:
        counts[game["capture_status"]] = counts.get(game["capture_status"], 0) + 1
        if game["capture_reason"]:
            reasons[game["capture_reason"]] = reasons.get(game["capture_reason"], 0) + 1
    complete = counts.get(CAPTURE_COMPLETE, 0)
    partial = counts.get(CAPTURE_PARTIAL, 0)
    closed = complete + partial + counts.get(CAPTURE_MISSED, 0)
    return {
        "unique_scheduled_games": len(games),
        "unique_scheduled_game_days": len({_bj_date(parse_aware(g["scheduled_start_at"]))
                                           for g in games if g["scheduled_start_at"]}),
        "windows_closed": closed,
        "valid_prospective_games": complete + partial,
        "complete_dual_model_games": complete,
        "partial_model_games": partial,
        "missed_games": counts.get(CAPTURE_MISSED, 0),
        "pending_games": counts.get(CAPTURE_PENDING, 0),
        "window_open_games": counts.get(CAPTURE_WINDOW_OPEN, 0),
        "postponed_games": counts.get(CAPTURE_POSTPONED, 0),
        "cancelled_games": counts.get(CAPTURE_CANCELLED, 0),
        "missed_reasons": dict(sorted(reasons.items())),
        "capture_coverage": (round((complete + partial) / closed, 6) if closed else None),
        "status_counts": dict(sorted(counts.items())),
        "elo_prediction_rows": sum(1 for r in predictions if r["model_id"] == "elo_probability"),
        "production_model_prediction_rows": sum(
            1 for r in predictions if r["model_id"] == "production_margin_1"),
    }


def operational_status(*, ops: OpsStore, ledger) -> dict:
    from research.shadow import PRELIMINARY_MIN_GAMES, PRELIMINARY_MIN_GAME_DAYS

    coverage = coverage_report(ops=ops, ledger=ledger)
    evaluation = evaluate_gate(ledger)
    budget = ops.request_status(datetime.now(timezone.utc))
    runs = ops.runs(limit=10)
    return {
        "schema_version": OPS_SCHEMA_VERSION,
        "ops_path": str(ops.path),
        "ledger_path": str(DEFAULT_LEDGER_PATH),
        "scheduler": ops.scheduler_state() or {"installed": "false", "enabled": "false"},
        "runs": {"total": len(ops.runs(limit=100000)),
                 "recent": runs[:5],
                 "last_success_at": ops.state_get("last_success_at"),
                 "last_run_at": ops.state_get("last_run_at"),
                 "last_outcome": ops.state_get("last_outcome"),
                 "next_run_at": ops.state_get("next_run_at"),
                 "consecutive_failures": int(ops.state_get("consecutive_failures") or 0)},
        "request_budget": budget,
        "history": ops.history_status(),
        "schedule_date_integrity": schedule_date_integrity(ops),
        "coverage": coverage,
        "evaluation_gate": evaluation,
        "thresholds": {"games": PRELIMINARY_MIN_GAMES, "game_days": PRELIMINARY_MIN_GAME_DAYS},
        "capture_policy_id": capture_policy()["capture_policy_id"],
        "model_freeze": model_freeze(),
        "calibration_method": CALIBRATION_METHOD,
        "feature_schema_version": FEATURE_SCHEMA_VERSION,
    }


def evaluate_gate(ledger) -> dict:
    """前瞻证据门槛（冻结）。同一比赛两个模型只算一场。"""
    from research.shadow import (PRELIMINARY_MIN_GAMES, PRELIMINARY_MIN_GAME_DAYS,
                                 STRONGER_MIN_GAMES, STRONGER_MIN_GAME_DAYS, STRONGER_MIN_WINDOWS)

    outcomes = ledger.outcomes()
    predictions = {row["game_id"]: row for row in ledger.predictions()}
    paired = [gid for gid, outcome in outcomes.items()
              if gid in predictions and outcome["result_status"] == "FINAL"]
    days = sorted({(parse_aware(predictions[gid]["scheduled_start_at"]) or datetime.now(timezone.utc))
                   .astimezone(timezone.utc).date().isoformat() for gid in paired})
    total = len(paired)
    return {
        "completed_paired_games": total,
        "game_days": len(days),
        "preliminary_threshold_met": total >= PRELIMINARY_MIN_GAMES
                                     and len(days) >= PRELIMINARY_MIN_GAME_DAYS,
        "stronger_threshold_met": total >= STRONGER_MIN_GAMES
                                  and len(days) >= STRONGER_MIN_GAME_DAYS,
        "remaining_games_to_preliminary": max(0, PRELIMINARY_MIN_GAMES - total),
        "remaining_game_days_to_preliminary": max(0, PRELIMINARY_MIN_GAME_DAYS - len(days)),
        "remaining_games_to_stronger": max(0, STRONGER_MIN_GAMES - total),
        "prospective_evidence": ("READY_FOR_EVALUATION"
                                 if total >= PRELIMINARY_MIN_GAMES
                                 and len(days) >= PRELIMINARY_MIN_GAME_DAYS
                                 else ("ACCUMULATING" if total else "INSUFFICIENT")),
        "windows_required_for_stronger": STRONGER_MIN_WINDOWS,
        "production_promotion_eligible": False,
    }


def seed_from_certified_dataset(*, ops: OpsStore, games: Sequence[dict],
                                ingested_at: datetime) -> dict:
    """从已认证研究数据集初始化历史库，并记录种子摘要。"""
    result = ops.seed_history(games, ingested_at=ingested_at)
    result["seed_digest"] = canonical_digest(
        sorted((g.get("provider_game_id"), g.get("home_final_score"), g.get("away_final_score"))
               for g in games))
    ops.state_set("history_seed_digest", result["seed_digest"])
    ops.state_set("history_seed_batch", result["batch_id"])
    return result
