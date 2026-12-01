"""前瞻影子预测采集与不可变账本（Prospective Shadow Evaluation）。

核心契约
--------
**先预测、先冻结、后比赛、再记录结果、最后评价。**

- 预测必须在开赛前生成，且写入后**不可修改**（数据库触发器强制 append-only）。
- 结果独立存放在另一张表，只有比赛被确认为 FINAL 才允许追加。
- 评价只能读取「预测 + 已确认结果」的关联，且使用冻结的指标规则。

默认关闭
--------
``SHADOW_CAPTURE_ENABLED = false``、``LIVE_NETWORK_ENABLED = false``、
``SCHEDULER_ENABLED = false``、``PRODUCTION_WRITE_ENABLED = false``、
``MODEL_PROMOTION_ENABLED = false``。

真实采集必须由操作者显式授权（``--authorize-live-capture`` + 环境变量
``DSL_SHADOW_LIVE_CAPTURE=1``），且只允许调用**只读**赛程/结果端点，
只写入独立的影子账本，绝不触碰七个生产存储。

存储隔离
--------
账本默认位于 ``var/research-shadow/shadow.sqlite3``，与 ``data/`` 和 ``reports/`` 都分离：
清理报告不会删除长期影子数据，影子数据也不会进入 Git。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Sequence

from research import canonical_digest
from research.availability import parse_aware
from research.calibration import (
    METHOD_IDENTITY,
    evaluate_probabilities,
    paired_day_block_bootstrap,
)
from research.errors import ResearchError
from research.models import MODEL_SPECS, production_margin_1
from utils.nba_schedule import BEIJING_TZ
from utils.nba_team_strength import (
    ALL_NBA_CODES,
    NBA_STRENGTH_PARAMS,
    compute_team_strength,
    expected_home_win,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LEDGER_PATH = REPO_ROOT / "var" / "research-shadow" / "shadow.sqlite3"

SHADOW_SCHEMA_VERSION = "basketball-shadow-ledger-1"
CAPTURE_POLICY_VERSION = "basketball-shadow-capture-policy-1"
FEATURE_SCHEMA_VERSION = "basketball-research-1"

#: 冻结的赛前采集策略。任何变更都必须换 policy id 并另建 cohort。
CAPTURE_POLICY: dict = {
    "capture_policy_id": "pregame-t90-w15-lead30",
    "policy_version": CAPTURE_POLICY_VERSION,
    "horizon_minutes": 90,
    "tolerance_minutes": 15,
    "min_lead_minutes": 30,
    "timezone": "Asia/Shanghai",
    "time_reference": "scheduled_start_utc",
    "window_rule": "scheduled_start - horizon - tolerance <= captured_at <= scheduled_start - min_lead",
    "batch_cadence_minutes": 15,
    "rationale": (
        "BALLDONTLIE schedule rows carry an explicit UTC kick-off and a page-level observation "
        "timestamp; a 90-minute horizon with a 15-minute tolerance is reachable by a 15-minute "
        "batch cadence while still leaving 30 minutes of lead time before tip-off"
    ),
    "missed_window_rule": "MISSED_CAPTURE_WINDOW; never backfilled after tip-off",
    "retrospective_backfill_allowed": False,
}

MODEL_IDS = ("elo_probability", "production_margin_1")
CALIBRATION_METHOD = METHOD_IDENTITY

STATUS_VALID = "VALID_PREGAME_CAPTURE"
STATUS_TOO_LATE = "BLOCKED_TEMPORAL_INTEGRITY"
STATUS_TOO_EARLY = "OUTSIDE_CAPTURE_WINDOW_EARLY"
STATUS_NOT_SCHEDULED = "NOT_SCHEDULED"
STATUS_POSTPONED = "POSTPONED"
STATUS_CANCELLED = "CANCELLED"
STATUS_DUPLICATE = "DUPLICATE_EXISTING_CAPTURE"
STATUS_MISSED = "MISSED_CAPTURE_WINDOW"

RESULT_STATUS_FINAL = "FINAL"
RESULT_STATUS_POSTPONED = "POSTPONED"
RESULT_STATUS_CANCELLED = "CANCELLED"

#: 预先冻结的评价门槛（不得为凑 ACCEPTED 而降低）
PRELIMINARY_MIN_GAMES = 300
PRELIMINARY_MIN_GAME_DAYS = 40
STRONGER_MIN_GAMES = 500
STRONGER_MIN_GAME_DAYS = 60
STRONGER_MIN_WINDOWS = 3


# ---------------------------------------------------------------------------
# 冻结清单
# ---------------------------------------------------------------------------

def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def model_code_sha() -> str:
    """模型代码版本：把定义模型行为的源文件按固定顺序摘要。"""
    files = [
        "models/basketball_model.py",
        "research/models.py",
        "utils/nba_team_strength.py",
        "utils/nba_schedule.py",
        "config.py",
    ]
    parts = []
    for name in files:
        path = REPO_ROOT / name
        parts.append({"path": name, "sha256": _sha256_file(path)})
    return canonical_digest(parts)


def model_config_digest() -> str:
    """模型参数版本：Elo 参数与生产模型配置的摘要。"""
    import config

    keys = (
        "basketball_base_total", "basketball_elo_scale", "basketball_home_advantage",
        "basketball_score_std", "basketball_pace", "basketball_base_total_cba",
    )
    payload = {
        "elo_params": {k: NBA_STRENGTH_PARAMS[k] for k in sorted(NBA_STRENGTH_PARAMS)},
        "model_config": {k: config.MODEL_CONFIG.get(k) for k in keys},
    }
    return canonical_digest(payload)


def capture_policy() -> dict:
    policy = dict(CAPTURE_POLICY)
    policy["policy_digest"] = canonical_digest(CAPTURE_POLICY)
    return policy


def model_freeze() -> dict:
    return {
        "freeze_version": "basketball-shadow-model-freeze-1",
        "model_code_sha": model_code_sha(),
        "model_config_digest": model_config_digest(),
        "feature_schema_version": FEATURE_SCHEMA_VERSION,
        "calibration_method": CALIBRATION_METHOD,
        "models": [
            {
                "model_id": model_id,
                "model_version": MODEL_SPECS[model_id].model_version,
                "prediction_task": MODEL_SPECS[model_id].prediction_task,
                "probability_output": MODEL_SPECS[model_id].probability_output,
                "margin_output": MODEL_SPECS[model_id].margin_output,
            }
            for model_id in MODEL_IDS
        ],
        "production_model_modified": False,
        "calibrator_retrained": False,
    }


# ---------------------------------------------------------------------------
# 时间窗口判定
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class WindowDecision:
    status: str
    scheduled_start_at: str | None
    capture_window_start: str | None
    prediction_cutoff_at: str | None
    detail: str = ""

    def as_dict(self) -> dict:
        return {
            "status": self.status,
            "scheduled_start_at": self.scheduled_start_at,
            "capture_window_start": self.capture_window_start,
            "prediction_cutoff_at": self.prediction_cutoff_at,
            "detail": self.detail,
        }


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def decide_window(scheduled_start_utc: str | None, captured_at: datetime,
                  policy: dict | None = None) -> WindowDecision:
    """判定一次采集是否落在冻结的赛前窗口内。"""
    policy = policy or CAPTURE_POLICY
    start = parse_aware(scheduled_start_utc)
    if start is None:
        return WindowDecision(STATUS_NOT_SCHEDULED, None, None, None, "kick-off missing or unparsable")
    window_start = start - timedelta(minutes=policy["horizon_minutes"] + policy["tolerance_minutes"])
    cutoff = start - timedelta(minutes=policy["min_lead_minutes"])
    moment = captured_at.astimezone(timezone.utc)
    if moment >= start:
        return WindowDecision(STATUS_TOO_LATE, _iso(start), _iso(window_start), _iso(cutoff),
                              "captured at or after kick-off")
    if moment > cutoff:
        return WindowDecision(STATUS_TOO_LATE, _iso(start), _iso(window_start), _iso(cutoff),
                              "captured inside the final lead-time buffer")
    if moment < window_start:
        return WindowDecision(STATUS_TOO_EARLY, _iso(start), _iso(window_start), _iso(cutoff),
                              "captured before the registered horizon")
    return WindowDecision(STATUS_VALID, _iso(start), _iso(window_start), _iso(cutoff))


def _game_status(observation: dict) -> str:
    state = str(observation.get("status_state") or "").strip().lower()
    mapped = str(observation.get("game_status") or "").strip().upper()
    if observation.get("postponed") is True or state == "postponed" or mapped == "POSTPONED":
        return STATUS_POSTPONED
    if state in ("canceled", "cancelled") or mapped == "CANCELLED":
        return STATUS_CANCELLED
    if mapped in ("SCHEDULED", "UPCOMING") or state in ("scheduled", ""):
        return STATUS_NOT_SCHEDULED
    return mapped or "UNKNOWN"


def _is_pre_game(observation: dict) -> bool:
    state = str(observation.get("status_state") or "").strip().lower()
    return state in ("", "scheduled") and observation.get("postponed") is not True


# ---------------------------------------------------------------------------
# Elo 状态与预测
# ---------------------------------------------------------------------------

def _normalize_history_game(game: dict) -> dict:
    """把研究层记录（``home_team_code``）转成 ``compute_team_strength`` 认识的字段名。"""
    return {
        "provider_game_id": str(game.get("provider_game_id")),
        "season": game.get("season"),
        "home_code": game.get("home_code") or game.get("home_team_code"),
        "away_code": game.get("away_code") or game.get("away_team_code"),
        "home_final_score": game.get("home_final_score"),
        "away_final_score": game.get("away_final_score"),
        "scheduled_start_utc": game.get("scheduled_start_utc"),
        "overtime_periods": game.get("overtime_periods") or 0,
        "regular_season_eligible": game.get("regular_season_eligible", True),
        "game_status": game.get("game_status") or game.get("status_state") or "final",
    }


def _history_games(certified_games: Sequence[dict], ledger_games: Sequence[dict]) -> list[dict]:
    """认证历史 + 账本内已确认结果，按 provider_game_id 去重（认证优先）。"""
    by_id: dict[str, dict] = {}
    for game in ledger_games:
        by_id[str(game["provider_game_id"])] = _normalize_history_game(game)
    for game in certified_games:
        by_id[str(game["provider_game_id"])] = _normalize_history_game(game)
    return list(by_id.values())


def team_elo_as_of(history: Sequence[dict], as_of: datetime) -> dict[str, float]:
    """按 ``as_of`` 计算 30 队 Elo（复用既有 compute_team_strength）。"""
    strength = compute_team_strength(history, as_of=as_of)
    return {code: float(entry["historical_elo"]) for code, entry in strength["teams"].items()}


def build_predictions(*, observation: dict, captured_at: datetime, history: Sequence[dict],
                      freeze: dict, policy: dict) -> list[dict]:
    """为一场比赛生成两个模型的赛前预测记录（纯函数，不写库）。"""
    start = parse_aware(observation.get("scheduled_start_utc"))
    if start is None:
        raise ResearchError("capture_without_kickoff", detail=str(observation.get("provider_game_id")))
    home_code = _team_code(observation.get("home_team_identifier"))
    away_code = _team_code(observation.get("away_team_identifier"))
    if home_code is None or away_code is None or home_code == away_code:
        raise ResearchError("capture_unknown_team", detail=str(observation.get("provider_game_id")))

    elo = team_elo_as_of(history, captured_at)
    elo_home, elo_away = elo[home_code], elo[away_code]
    elo_probability = expected_home_win(elo_home, elo_away)

    feature_payload = {
        "elo_home": round(elo_home, 10),
        "elo_away": round(elo_away, 10),
        "elo_difference": round(elo_home - elo_away, 10),
        "elo_home_win_probability": round(elo_probability, 10),
        "home_code": home_code,
        "away_code": away_code,
        "scheduled_start_utc": observation.get("scheduled_start_utc"),
    }
    feature_digest = canonical_digest(feature_payload)
    input_snapshot_digest = canonical_digest({
        "observation": observation,
        "history_game_count": len(history),
        "history_digest": canonical_digest(sorted(str(g["provider_game_id"]) for g in history)),
    })
    source_provenance_digest = canonical_digest({
        "observed_at": observation.get("observed_at"),
        "source_reference": observation.get("source_reference"),
        "provider": observation.get("provider"),
    })

    decision = decide_window(observation.get("scheduled_start_utc"), captured_at, policy)
    generated_at = _iso(captured_at)
    records = []
    for model_id in MODEL_IDS:
        spec = MODEL_SPECS[model_id]
        if model_id == "elo_probability":
            p_home = elo_probability
            margin = None
            percent = None
        else:
            synthetic_row = {
                "game": {"home_team_code": home_code, "away_team_code": away_code},
                "features": {"home_elo": elo_home, "away_elo": elo_away},
            }
            result = production_margin_1(synthetic_row)
            if result is None:
                raise ResearchError("production_model_unavailable",
                                    detail=str(observation.get("provider_game_id")))
            p_home = result["p_home"]
            margin = result["margin"]
            percent = result["p_home_percent"]

        payload = {
            "capture_policy": policy,
            "model_freeze": freeze,
            "feature_payload": feature_payload,
            "decision": decision.as_dict(),
        }
        record = {
            "capture_id": canonical_digest({
                "game_id": str(observation.get("provider_game_id")),
                "model_id": model_id,
                "model_version": spec.model_version,
                "capture_policy_id": policy["capture_policy_id"],
            }),
            "game_id": str(observation.get("provider_game_id")),
            "provider_game_id": str(observation.get("provider_game_id")),
            "season": str(observation.get("season") or ""),
            "home_team_id": str(observation.get("home_team_identifier") or ""),
            "away_team_id": str(observation.get("away_team_identifier") or ""),
            "home_code": home_code,
            "away_code": away_code,
            "scheduled_start_at": decision.scheduled_start_at,
            "capture_window_start": decision.capture_window_start,
            "prediction_cutoff_at": decision.prediction_cutoff_at,
            "captured_at": generated_at,
            "prediction_generated_at": generated_at,
            "model_id": model_id,
            "model_version": spec.model_version,
            "model_code_sha": freeze["model_code_sha"],
            "model_config_digest": freeze["model_config_digest"],
            "feature_schema_version": FEATURE_SCHEMA_VERSION,
            "feature_digest": feature_digest,
            "input_snapshot_digest": input_snapshot_digest,
            "source_provenance_digest": source_provenance_digest,
            "capture_policy_id": policy["capture_policy_id"],
            "capture_policy_digest": policy["policy_digest"],
            "elo_home": round(elo_home, 6),
            "elo_away": round(elo_away, 6),
            "elo_difference": round(elo_home - elo_away, 6),
            "raw_home_win_probability": round(float(p_home), 10),
            "raw_away_win_probability": round(1.0 - float(p_home), 10),
            "predicted_winner": "HOME" if p_home > 0.5 else "AWAY",
            "predicted_margin": None if margin is None else round(float(margin), 6),
            "production_probability_percent": percent,
            "calibration_method": CALIBRATION_METHOD,
            "prediction_status": decision.status,
            "payload_json": json.dumps(payload, ensure_ascii=False, sort_keys=True),
        }
        records.append(record)
    return records


def _team_code(identifier) -> str | None:
    from utils.nba_schedule import resolve_provider_team_code

    code = resolve_provider_team_code(identifier)
    if code in ALL_NBA_CODES:
        return code
    return None


# ---------------------------------------------------------------------------
# 账本
# ---------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS predictions (
    capture_id TEXT PRIMARY KEY,
    game_id TEXT NOT NULL,
    provider_game_id TEXT NOT NULL,
    season TEXT,
    home_team_id TEXT,
    away_team_id TEXT,
    home_code TEXT NOT NULL,
    away_code TEXT NOT NULL,
    scheduled_start_at TEXT NOT NULL,
    capture_window_start TEXT,
    prediction_cutoff_at TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    prediction_generated_at TEXT NOT NULL,
    model_id TEXT NOT NULL,
    model_version TEXT NOT NULL,
    model_code_sha TEXT NOT NULL,
    model_config_digest TEXT NOT NULL,
    feature_schema_version TEXT NOT NULL,
    feature_digest TEXT NOT NULL,
    input_snapshot_digest TEXT NOT NULL,
    source_provenance_digest TEXT NOT NULL,
    capture_policy_id TEXT NOT NULL,
    capture_policy_digest TEXT NOT NULL,
    elo_home REAL,
    elo_away REAL,
    elo_difference REAL,
    raw_home_win_probability REAL NOT NULL,
    raw_away_win_probability REAL NOT NULL,
    predicted_winner TEXT NOT NULL,
    predicted_margin REAL,
    production_probability_percent INTEGER,
    calibration_method TEXT NOT NULL,
    prediction_status TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    inserted_at TEXT NOT NULL,
    UNIQUE (game_id, model_id, model_version, capture_policy_id)
);

CREATE TRIGGER IF NOT EXISTS predictions_no_update
BEFORE UPDATE ON predictions
BEGIN SELECT RAISE(ABORT, 'predictions are append-only'); END;

CREATE TRIGGER IF NOT EXISTS predictions_no_delete
BEFORE DELETE ON predictions
BEGIN SELECT RAISE(ABORT, 'predictions are append-only'); END;

CREATE TABLE IF NOT EXISTS outcomes (
    outcome_id TEXT PRIMARY KEY,
    game_id TEXT NOT NULL,
    provider_game_id TEXT NOT NULL,
    home_final_score INTEGER NOT NULL,
    away_final_score INTEGER NOT NULL,
    actual_winner TEXT NOT NULL,
    result_status TEXT NOT NULL,
    result_source TEXT NOT NULL,
    result_available_at TEXT,
    result_retrieved_at TEXT NOT NULL,
    result_digest TEXT NOT NULL,
    result_version INTEGER NOT NULL,
    inserted_at TEXT NOT NULL,
    UNIQUE (game_id, result_version)
);

CREATE TRIGGER IF NOT EXISTS outcomes_no_update
BEFORE UPDATE ON outcomes
BEGIN SELECT RAISE(ABORT, 'outcomes are append-only'); END;

CREATE TRIGGER IF NOT EXISTS outcomes_no_delete
BEFORE DELETE ON outcomes
BEGIN SELECT RAISE(ABORT, 'outcomes are append-only'); END;

CREATE TABLE IF NOT EXISTS capture_attempts (
    attempt_id TEXT PRIMARY KEY,
    game_id TEXT,
    provider_game_id TEXT,
    scheduled_start_at TEXT,
    attempted_at TEXT NOT NULL,
    status TEXT NOT NULL,
    detail TEXT,
    capture_policy_id TEXT NOT NULL,
    inserted_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ledger_events (
    event_id TEXT PRIMARY KEY,
    event_at TEXT NOT NULL,
    event_type TEXT NOT NULL,
    game_id TEXT,
    detail TEXT NOT NULL,
    inserted_at TEXT NOT NULL
);
"""


class ShadowLedger:
    """独立的 append-only 影子账本。"""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else DEFAULT_LEDGER_PATH
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_isolated()
        self.connection = sqlite3.connect(str(self.path), isolation_level=None)
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(_SCHEMA)

    def _ensure_isolated(self) -> None:
        resolved = self.path.resolve()
        data_dir = (REPO_ROOT / "data").resolve()
        if resolved == data_dir or resolved.is_relative_to(data_dir):
            raise ResearchError("shadow_ledger_inside_production_data", detail=str(resolved))
        reports_dir = (REPO_ROOT / "reports").resolve()
        if resolved.is_relative_to(reports_dir):
            raise ResearchError("shadow_ledger_inside_reports", detail=str(resolved))

    def close(self) -> None:
        self.connection.close()

    # -- 写入 ---------------------------------------------------------
    def append_prediction(self, record: dict) -> tuple[bool, str]:
        """幂等插入。返回 (是否新插入, 状态)。已存在且内容一致 → 不重复插入。"""
        columns = [k for k in record if k != "inserted_at"]
        values = [record[k] for k in columns]
        sql = (f"INSERT OR IGNORE INTO predictions ({', '.join(columns)}, inserted_at) "
               f"VALUES ({', '.join('?' for _ in columns)}, ?)")
        cursor = self.connection.execute(sql, values + [_now_iso()])
        if cursor.rowcount == 1:
            return True, "INSERTED"
        existing = self.connection.execute(
            "SELECT * FROM predictions WHERE game_id=? AND model_id=? AND model_version=? "
            "AND capture_policy_id=?",
            (record["game_id"], record["model_id"], record["model_version"],
             record["capture_policy_id"])).fetchone()
        if existing is None:
            return False, "UNEXPECTED_ABSENT"
        if (abs(existing["raw_home_win_probability"] - record["raw_home_win_probability"]) > 1e-12
                or existing["feature_digest"] != record["feature_digest"]):
            self.append_event("DUPLICATE_CAPTURE_CONFLICT", game_id=record["game_id"],
                              detail={"existing_capture_id": existing["capture_id"],
                                      "incoming_capture_id": record["capture_id"]})
            return False, "CONFLICT_PRESERVED_ORIGINAL"
        return False, "IDEMPOTENT_NOOP"

    def append_capture_attempt(self, *, game_id: str | None, provider_game_id: str | None,
                               scheduled_start_at: str | None, attempted_at: str, status: str,
                               detail: str, policy_id: str) -> None:
        # 同一时刻、同一状态的重复尝试只保留一行（attempt_id 由内容决定）
        self.connection.execute(
            "INSERT OR IGNORE INTO capture_attempts (attempt_id, game_id, provider_game_id, "
            "scheduled_start_at, attempted_at, status, detail, capture_policy_id, inserted_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (canonical_digest([game_id, provider_game_id, attempted_at, status, policy_id]),
             game_id, provider_game_id, scheduled_start_at, attempted_at, status, detail,
             policy_id, _now_iso()))

    def append_outcome(self, *, game_id: str, provider_game_id: str, home_final_score: int,
                       away_final_score: int, result_status: str, result_source: str,
                       result_available_at: str | None, result_retrieved_at: str) -> tuple[bool, int]:
        """追加结果。同一比赛的不同版本按 result_version 递增，原版本保留。"""
        latest = self.connection.execute(
            "SELECT * FROM outcomes WHERE game_id=? ORDER BY result_version DESC LIMIT 1",
            (game_id,)).fetchone()
        version = 1 if latest is None else int(latest["result_version"]) + 1
        digest = canonical_digest({
            "game_id": game_id, "home": home_final_score, "away": away_final_score,
            "status": result_status,
        })
        if latest is not None and latest["result_digest"] == digest:
            return False, int(latest["result_version"])
        winner = ("HOME" if home_final_score > away_final_score
                  else "AWAY" if home_final_score < away_final_score else "TIE")
        self.connection.execute(
            "INSERT INTO outcomes (outcome_id, game_id, provider_game_id, home_final_score, "
            "away_final_score, actual_winner, result_status, result_source, result_available_at, "
            "result_retrieved_at, result_digest, result_version, inserted_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (canonical_digest([game_id, version, digest]), game_id, provider_game_id,
             int(home_final_score), int(away_final_score), winner, result_status, result_source,
             result_available_at, result_retrieved_at, digest, version, _now_iso()))
        if version > 1:
            self.append_event("RESULT_REVISED", game_id=game_id,
                              detail={"result_version": version, "digest": digest})
        return True, version

    def append_event(self, event_type: str, *, game_id: str | None = None, detail=None) -> None:
        payload = json.dumps(detail or {}, ensure_ascii=False, sort_keys=True, default=str)
        self.connection.execute(
            "INSERT INTO ledger_events (event_id, event_at, event_type, game_id, detail, inserted_at) "
            "VALUES (?,?,?,?,?,?)",
            (canonical_digest([event_type, game_id, payload, _now_iso()]), _now_iso(),
             event_type, game_id, payload, _now_iso()))

    # -- 读取 ---------------------------------------------------------
    def predictions(self, *, model_id: str | None = None) -> list[dict]:
        sql = "SELECT * FROM predictions"
        params: list = []
        if model_id:
            sql += " WHERE model_id=?"
            params.append(model_id)
        sql += " ORDER BY scheduled_start_at, game_id"
        return [dict(row) for row in self.connection.execute(sql, params)]

    def outcomes(self) -> dict[str, dict]:
        latest: dict[str, dict] = {}
        for row in self.connection.execute("SELECT * FROM outcomes ORDER BY game_id, result_version"):
            latest[row["game_id"]] = dict(row)
        return latest

    def capture_attempts(self) -> list[dict]:
        return [dict(row) for row in
                self.connection.execute("SELECT * FROM capture_attempts ORDER BY attempted_at")]

    def events(self) -> list[dict]:
        return [dict(row) for row in
                self.connection.execute("SELECT * FROM ledger_events ORDER BY event_at")]

    def status(self) -> dict:
        predictions = self.predictions()
        outcomes = self.outcomes()
        final_ids = {gid for gid, row in outcomes.items() if row["result_status"] == RESULT_STATUS_FINAL}
        games = {row["game_id"] for row in predictions}
        attempts = self.capture_attempts()
        return {
            "ledger_path": str(self.path),
            "schema_version": SHADOW_SCHEMA_VERSION,
            "capture_policy_id": CAPTURE_POLICY["capture_policy_id"],
            "prediction_rows": len(predictions),
            "distinct_games": len(games),
            "final_games": len(final_ids & games),
            "pending_games": len(games - final_ids),
            "capture_attempts": len(attempts),
            "missed_capture_window": sum(1 for a in attempts if a["status"] == STATUS_MISSED),
            "blocked_temporal_integrity": sum(
                1 for a in attempts if a["status"] == STATUS_TOO_LATE),
            "models": sorted({row["model_id"] for row in predictions}),
            "model_versions": sorted({f"{row['model_id']}@{row['model_version']}"
                                      for row in predictions}),
            "first_scheduled_start_at": min((row["scheduled_start_at"] for row in predictions),
                                            default=None),
            "last_scheduled_start_at": max((row["scheduled_start_at"] for row in predictions),
                                           default=None),
            "events": len(self.events()),
        }

    def audit(self) -> dict:
        """完整性审计：重复、时序、模型版本混杂、结果越界。"""
        predictions = self.predictions()
        outcomes = self.outcomes()
        duplicates = []
        seen: set[tuple] = set()
        for row in predictions:
            key = (row["game_id"], row["model_id"], row["model_version"], row["capture_policy_id"])
            if key in seen:
                duplicates.append(key)
            seen.add(key)

        temporal_violations = []
        for row in predictions:
            captured = parse_aware(row["captured_at"])
            start = parse_aware(row["scheduled_start_at"])
            cutoff = parse_aware(row["prediction_cutoff_at"])
            if captured is None or start is None or cutoff is None or captured > cutoff:
                temporal_violations.append(row["capture_id"])

        # 只检测「同一模型在同一场比赛上出现多个版本」，不同模型各自的版本不算混杂
        mixed_versions = []
        by_game_model: dict[tuple[str, str], set[str]] = {}
        for row in predictions:
            by_game_model.setdefault((row["game_id"], row["model_id"]), set()).add(
                row["model_version"])
        for (game_id, model_id), versions in by_game_model.items():
            if len(versions) > 1:
                mixed_versions.append({"game_id": game_id, "model_id": model_id,
                                       "versions": sorted(versions)})

        result_before_prediction = []
        for game_id, outcome in outcomes.items():
            rows = [r for r in predictions if r["game_id"] == game_id]
            if not rows:
                continue
            retrieved = parse_aware(outcome["result_retrieved_at"])
            for row in rows:
                captured = parse_aware(row["captured_at"])
                if retrieved is not None and captured is not None and retrieved < captured:
                    result_before_prediction.append(game_id)

        return {
            "prediction_rows": len(predictions),
            "duplicate_unique_keys": duplicates,
            "temporal_violations": temporal_violations,
            "mixed_model_versions": mixed_versions,
            "result_retrieved_before_prediction": result_before_prediction,
            "PASS": not (duplicates or temporal_violations or mixed_versions
                         or result_before_prediction),
        }

    def export(self) -> dict:
        return {
            "schema_version": SHADOW_SCHEMA_VERSION,
            "capture_policy": capture_policy(),
            "model_freeze": model_freeze(),
            "predictions": self.predictions(),
            "outcomes": self.outcomes(),
            "capture_attempts": self.capture_attempts(),
            "events": self.events(),
        }


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# 采集
# ---------------------------------------------------------------------------

def capture_cycle(ledger: ShadowLedger, *, observations: Sequence[dict],
                  history: Sequence[dict], captured_at: datetime,
                  policy: dict | None = None, freeze: dict | None = None) -> dict:
    """对一个赛程观测批次执行采集（纯本地，无网络）。

    每场比赛只处理一次；已存在的记录走幂等路径；错过窗口的记为 MISSED。
    """
    policy = policy or capture_policy()
    freeze = freeze or model_freeze()
    ledger_games = _ledger_history_games(ledger)
    merged_history = _history_games(history, ledger_games)
    counts: dict[str, int] = {}
    details = []
    for observation in observations:
        game_id = str(observation.get("provider_game_id") or "")
        decision = decide_window(observation.get("scheduled_start_utc"), captured_at, policy)
        game_state = _game_status(observation)
        if game_state in (STATUS_POSTPONED, STATUS_CANCELLED):
            ledger.append_capture_attempt(
                game_id=game_id, provider_game_id=game_id,
                scheduled_start_at=observation.get("scheduled_start_utc"),
                attempted_at=_iso(captured_at), status=game_state,
                detail="provider reports a non-playable state", policy_id=policy["capture_policy_id"])
            counts[game_state] = counts.get(game_state, 0) + 1
            details.append({"game_id": game_id, "status": game_state})
            continue
        if decision.status != STATUS_VALID:
            ledger.append_capture_attempt(
                game_id=game_id, provider_game_id=game_id,
                scheduled_start_at=observation.get("scheduled_start_utc"),
                attempted_at=_iso(captured_at), status=decision.status,
                detail=decision.detail, policy_id=policy["capture_policy_id"])
            counts[decision.status] = counts.get(decision.status, 0) + 1
            details.append({"game_id": game_id, "status": decision.status})
            continue
        records = build_predictions(observation=observation, captured_at=captured_at,
                                    history=merged_history, freeze=freeze, policy=policy)
        for record in records:
            inserted, status = ledger.append_prediction(record)
            counts[status] = counts.get(status, 0) + 1
            details.append({"game_id": game_id, "model_id": record["model_id"], "status": status})
    return {
        "captured_at": _iso(captured_at),
        "observations": len(observations),
        "outcome_counts": dict(sorted(counts.items())),
        "details": details,
        "capture_policy_id": policy["capture_policy_id"],
    }


def _ledger_history_games(ledger: ShadowLedger) -> list[dict]:
    """把账本内已确认结果转成 compute_team_strength 可消费的比赛记录。"""
    outcomes = ledger.outcomes()
    predictions = {row["game_id"]: row for row in ledger.predictions()}
    games = []
    for game_id, outcome in outcomes.items():
        row = predictions.get(game_id)
        if row is None or outcome["result_status"] != RESULT_STATUS_FINAL:
            continue
        start = parse_aware(row["scheduled_start_at"])
        if start is None:
            continue
        games.append({
            "provider_game_id": game_id,
            "season": int(row["season"]) if str(row["season"]).isdigit() else None,
            "home_code": row["home_code"],
            "away_code": row["away_code"],
            "home_final_score": int(outcome["home_final_score"]),
            "away_final_score": int(outcome["away_final_score"]),
            "scheduled_start_utc": row["scheduled_start_at"],
            "overtime_periods": 0,
            "regular_season_eligible": True,
            "game_status": "final",
        })
    return games


def reconcile_outcomes(ledger: ShadowLedger, *, results: Sequence[dict],
                       retrieved_at: datetime) -> dict:
    """把已确认 FINAL 的结果追加到账本。非 FINAL 结果不进入评价。"""
    outcomes = ledger.outcomes()
    predictions = {row["game_id"]: row for row in ledger.predictions()}
    appended, skipped, rejected = [], [], []
    for result in results:
        game_id = str(result.get("provider_game_id") or result.get("game_id") or "")
        row = predictions.get(game_id)
        if row is None:
            rejected.append({"game_id": game_id, "reason": "NO_MATCHING_PREDICTION"})
            continue
        state = str(result.get("status_state") or "").strip().lower()
        postponed = result.get("postponed") is True
        if postponed or state in ("postponed", "canceled", "cancelled"):
            status = RESULT_STATUS_CANCELLED if state in ("canceled", "cancelled") else RESULT_STATUS_POSTPONED
            ledger.append_event("RESULT_NOT_FINAL", game_id=game_id, detail={"state": state})
            skipped.append({"game_id": game_id, "reason": status})
            continue
        if state != "final":
            skipped.append({"game_id": game_id, "reason": "NOT_FINAL"})
            continue
        home = result.get("home_final_score")
        away = result.get("away_final_score")
        if type(home) is not int or type(away) is not int or home < 0 or away < 0 or home == away:
            rejected.append({"game_id": game_id, "reason": "INVALID_SCORE"})
            continue
        inserted, version = ledger.append_outcome(
            game_id=game_id, provider_game_id=game_id,
            home_final_score=home, away_final_score=away,
            result_status=RESULT_STATUS_FINAL,
            result_source=str(result.get("result_source") or "PROVIDER_FINAL"),
            result_available_at=result.get("result_available_at"),
            result_retrieved_at=_iso(retrieved_at))
        if inserted:
            appended.append({"game_id": game_id, "result_version": version})
        else:
            skipped.append({"game_id": game_id, "reason": "UNCHANGED"})
    return {
        "retrieved_at": _iso(retrieved_at),
        "appended": appended,
        "skipped": skipped,
        "rejected": rejected,
        "final_outcomes_in_ledger": sum(
            1 for row in ledger.outcomes().values() if row["result_status"] == RESULT_STATUS_FINAL),
    }


# ---------------------------------------------------------------------------
# 评价
# ---------------------------------------------------------------------------

def evaluate_shadow(ledger: ShadowLedger, *, bootstrap_iterations: int = 2000,
                    seed: int = 20261201) -> dict:
    """前瞻评价。只使用「预测 + 已确认 FINAL 结果」的关联。"""
    predictions = ledger.predictions()
    outcomes = ledger.outcomes()
    final = {gid: row for gid, row in outcomes.items()
             if row["result_status"] == RESULT_STATUS_FINAL}

    per_model: dict[str, list[dict]] = {}
    for row in predictions:
        outcome = final.get(row["game_id"])
        if outcome is None:
            continue
        per_model.setdefault(row["model_id"], []).append({
            "game_id": row["game_id"],
            "game_date": (row["scheduled_start_at"] or "")[:10],
            "p_home": float(row["raw_home_win_probability"]),
            "y": 1 if outcome["actual_winner"] == "HOME" else 0,
            "predicted_margin": row["predicted_margin"],
            "actual_margin": int(outcome["home_final_score"]) - int(outcome["away_final_score"]),
        })

    common_ids = None
    for rows in per_model.values():
        ids = {r["game_id"] for r in rows}
        common_ids = ids if common_ids is None else (common_ids & ids)
    common_ids = common_ids or set()

    metrics = {}
    for model_id, rows in per_model.items():
        cohort = [r for r in rows if r["game_id"] in common_ids]
        pairs = [(r["p_home"], r["y"]) for r in cohort]
        entry = {
            "model_id": model_id,
            "scored_games": len(cohort),
            "coverage_of_completed": (round(len(rows) / len(final), 6) if final else None),
            "metrics": evaluate_probabilities(pairs) if pairs else {"sample_count": 0},
        }
        margins = [(r["predicted_margin"], r["actual_margin"]) for r in cohort
                   if r["predicted_margin"] is not None]
        if margins:
            n = len(margins)
            errors = [p - a for p, a in margins]
            entry["margin_errors"] = {
                "sample_count": n,
                "margin_mae": round(sum(abs(e) for e in errors) / n, 6),
                "margin_rmse": round(math.sqrt(sum(e * e for e in errors) / n), 6),
                "mean_error": round(sum(errors) / n, 6),
            }
        metrics[model_id] = entry

    game_days = sorted({r["game_date"] for rows in per_model.values() for r in rows
                        if r["game_id"] in common_ids})
    windows = _calendar_windows(game_days)
    completed = len(common_ids)

    bootstrap = None
    if "elo_probability" in per_model and "production_margin_1" in per_model and completed:
        reference = [r for r in per_model["elo_probability"] if r["game_id"] in common_ids]
        other = [r for r in per_model["production_margin_1"] if r["game_id"] in common_ids]
        bootstrap = paired_day_block_bootstrap(
            [{"game_id": r["game_id"], "beijing_date": r["game_date"], "p": r["p_home"], "y": r["y"]}
             for r in reference],
            [{"game_id": r["game_id"], "beijing_date": r["game_date"], "p": r["p_home"], "y": r["y"]}
             for r in other],
            iterations=bootstrap_iterations, seed=seed)
        bootstrap["reference_model"] = "elo_probability"
        bootstrap["compared_model"] = "production_margin_1"

    preliminary = (completed >= PRELIMINARY_MIN_GAMES
                   and len(game_days) >= PRELIMINARY_MIN_GAME_DAYS)
    stronger = (completed >= STRONGER_MIN_GAMES
                and len(game_days) >= STRONGER_MIN_GAME_DAYS
                and len(windows) >= STRONGER_MIN_WINDOWS)
    return {
        "evaluation_kind": "PROSPECTIVE_SHADOW_EVALUATION",
        "calibration_method": CALIBRATION_METHOD,
        "capture_policy_id": CAPTURE_POLICY["capture_policy_id"],
        "completed_games_in_ledger": len(final),
        "common_cohort_games": completed,
        "distinct_game_days": len(game_days),
        "calendar_windows": windows,
        "per_model": metrics,
        "bootstrap": bootstrap,
        "thresholds": {
            "preliminary_min_games": PRELIMINARY_MIN_GAMES,
            "preliminary_min_game_days": PRELIMINARY_MIN_GAME_DAYS,
            "stronger_min_games": STRONGER_MIN_GAMES,
            "stronger_min_game_days": STRONGER_MIN_GAME_DAYS,
            "stronger_min_windows": STRONGER_MIN_WINDOWS,
        },
        "PRELIMINARY_EVALUATION_STATUS": "READY" if preliminary else "INSUFFICIENT_PROSPECTIVE_EVIDENCE",
        "TEMPORAL_STABILITY_STATUS": "READY" if stronger else "INSUFFICIENT_PROSPECTIVE_EVIDENCE",
        "production_promotion_eligible": False,
        "production_store_write": False,
    }


def _calendar_windows(game_days: Sequence[str]) -> list[dict]:
    """把比赛日按自然月分组，作为时间稳定性窗口。"""
    buckets: dict[str, list[str]] = {}
    for day in game_days:
        buckets.setdefault(day[:7], []).append(day)
    return [
        {"window": month, "game_days": len(days), "first_day": days[0], "last_day": days[-1]}
        for month, days in sorted(buckets.items())
    ]
