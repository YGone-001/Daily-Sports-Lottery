"""历史市场数据可用性审计（只读）。

本模块**只读** ``data/odds_snapshots.json``，不写入、不改写、不做 Canonical Merge / Repair，
也不把赔率快照数量当作独立比赛数量。

审计要回答的是：一条赔率快照能不能在**严格赛前**条件下关联到一场已认证研究比赛。
关联链条只有两个可用证据：

    竞彩中文队名  -> utils.nba_schedule.resolve_canonical_team_code
    竞彩比赛日期  -> 研究记录的 beijing_date

没有任何一条赔率快照携带 ``provider_game_id``，所以关联必然是**派生**的，
必须逐条判定而不是假定成立。

判定结果
--------
``VERIFIED_MAPPING``      唯一比赛、方向一致、捕获时刻严格早于开赛、市场类型可识别
``AMBIGUOUS_MAPPING``     多场候选，或主客方向反转（方向反转意味着身份风险，不按"翻转即可"处理）
``NO_MATCH``              队名无法映射，或该日期没有对应比赛
``TIMESTAMP_UNVERIFIED``  捕获时刻缺失/不可解析，无法证明赛前可得
``POST_CUTOFF_ODDS``      捕获时刻不早于开赛时刻
``UNSUPPORTED_MARKET``    非篮球，或盘口键位无法识别
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from research import canonical_digest
from research.availability import parse_aware
from research.errors import ResearchError
from utils.nba_schedule import resolve_canonical_team_code

STATUS_VERIFIED = "VERIFIED_MAPPING"
STATUS_AMBIGUOUS = "AMBIGUOUS_MAPPING"
STATUS_NO_MATCH = "NO_MATCH"
STATUS_TIMESTAMP_UNVERIFIED = "TIMESTAMP_UNVERIFIED"
STATUS_POST_CUTOFF = "POST_CUTOFF_ODDS"
STATUS_UNSUPPORTED_MARKET = "UNSUPPORTED_MARKET"

#: 竞彩篮球两种受支持玩法：胜负（sf）与大小分（dxf）。
SUPPORTED_MARKET_KEYS = frozenset({"home_win", "away_win", "over", "under", "total_line"})


@dataclass(frozen=True)
class MarketMapping:
    snapshot_id: str
    status: str
    reason: str
    match_id: str | None
    provider_game_id: str | None
    home_code: str | None
    away_code: str | None
    direction_reversed: bool
    captured_at: str | None
    kickoff_utc: str | None
    market_keys: tuple[str, ...]

    def as_dict(self) -> dict:
        return {
            "snapshot_id": self.snapshot_id,
            "status": self.status,
            "reason": self.reason,
            "match_id": self.match_id,
            "provider_game_id": self.provider_game_id,
            "home_code": self.home_code,
            "away_code": self.away_code,
            "direction_reversed": self.direction_reversed,
            "captured_at": self.captured_at,
            "kickoff_utc": self.kickoff_utc,
            "market_keys": list(self.market_keys),
        }


def _load_snapshots(path: str | Path) -> list[dict]:
    file = Path(path)
    if not file.is_file():
        raise ResearchError("odds_store_not_found", detail=str(file))
    payload = json.loads(file.read_text(encoding="utf-8"))
    snapshots = payload.get("snapshots") if isinstance(payload, dict) else None
    if not isinstance(snapshots, dict):
        raise ResearchError("odds_store_unexpected_shape", detail=str(file))
    records = []
    for key, value in snapshots.items():
        if not isinstance(value, dict):
            continue
        records.append({"snapshot_id": str(value.get("snapshot_id") or key), **value})
    records.sort(key=lambda r: (str(r.get("match_date") or ""), str(r["snapshot_id"])))
    return records


def _index_games(games: Iterable[dict]) -> dict[tuple[str, str, str], list[dict]]:
    index: dict[tuple[str, str, str], list[dict]] = {}
    for game in games:
        key = (str(game["game"]["beijing_date"]), game["game"]["home_team_code"],
               game["game"]["away_team_code"])
        index.setdefault(key, []).append(game)
    return index


def audit_market_mapping(
    feature_rows: Iterable[dict],
    *,
    odds_store_path: str | Path,
    basketball_only: bool = True,
) -> dict:
    """逐条判定赔率快照到研究比赛的映射可用性。"""
    feature_rows = list(feature_rows)
    index = _index_games(feature_rows)
    snapshots = _load_snapshots(odds_store_path)

    mappings: list[MarketMapping] = []
    for snapshot in snapshots:
        sport = str(snapshot.get("sport") or "").strip().lower()
        market_keys = tuple(sorted((snapshot.get("odds") or {}).keys()))
        if basketball_only and sport != "basketball":
            mappings.append(MarketMapping(snapshot["snapshot_id"], STATUS_UNSUPPORTED_MARKET,
                                          "NON_BASKETBALL_SPORT", None, None, None, None, False,
                                          snapshot.get("captured_at"), None, market_keys))
            continue

        home_code = resolve_canonical_team_code(snapshot.get("home_team"))
        away_code = resolve_canonical_team_code(snapshot.get("away_team"))
        if not home_code or not away_code:
            mappings.append(MarketMapping(snapshot["snapshot_id"], STATUS_NO_MATCH,
                                          "UNRESOLVED_TEAM_NAME", snapshot.get("match_id"),
                                          None, home_code, away_code, False,
                                          snapshot.get("captured_at"), None, market_keys))
            continue

        match_date = str(snapshot.get("match_date") or "")
        candidates = index.get((match_date, home_code, away_code), [])
        reversed_candidates = index.get((match_date, away_code, home_code), [])
        if not candidates and not reversed_candidates:
            mappings.append(MarketMapping(snapshot["snapshot_id"], STATUS_NO_MATCH,
                                          "NO_CERTIFIED_GAME_ON_DATE", snapshot.get("match_id"),
                                          None, home_code, away_code, False,
                                          snapshot.get("captured_at"), None, market_keys))
            continue
        if len(candidates) + len(reversed_candidates) > 1:
            mappings.append(MarketMapping(snapshot["snapshot_id"], STATUS_AMBIGUOUS,
                                          "MULTIPLE_CANDIDATE_GAMES", snapshot.get("match_id"),
                                          None, home_code, away_code, False,
                                          snapshot.get("captured_at"), None, market_keys))
            continue
        if not candidates:
            game = reversed_candidates[0]
            mappings.append(MarketMapping(snapshot["snapshot_id"], STATUS_AMBIGUOUS,
                                          "HOME_AWAY_DIRECTION_REVERSED", snapshot.get("match_id"),
                                          game["game"]["provider_game_id"], home_code, away_code, True,
                                          snapshot.get("captured_at"),
                                          game["temporal"]["scheduled_start_utc"], market_keys))
            continue

        game = candidates[0]
        captured = parse_aware(snapshot.get("captured_at"))
        if captured is None:
            mappings.append(MarketMapping(snapshot["snapshot_id"], STATUS_TIMESTAMP_UNVERIFIED,
                                          "CAPTURED_AT_MISSING_OR_UNPARSABLE", snapshot.get("match_id"),
                                          game["game"]["provider_game_id"], home_code, away_code, False,
                                          snapshot.get("captured_at"),
                                          game["temporal"]["scheduled_start_utc"], market_keys))
            continue
        kickoff = parse_aware(game["temporal"]["scheduled_start_utc"])
        if kickoff is not None and captured >= kickoff:
            mappings.append(MarketMapping(snapshot["snapshot_id"], STATUS_POST_CUTOFF,
                                          "CAPTURED_AT_NOT_BEFORE_KICKOFF", snapshot.get("match_id"),
                                          game["game"]["provider_game_id"], home_code, away_code, False,
                                          snapshot.get("captured_at"),
                                          game["temporal"]["scheduled_start_utc"], market_keys))
            continue
        if not set(market_keys) & SUPPORTED_MARKET_KEYS:
            mappings.append(MarketMapping(snapshot["snapshot_id"], STATUS_UNSUPPORTED_MARKET,
                                          "UNRECOGNISED_MARKET_KEYS", snapshot.get("match_id"),
                                          game["game"]["provider_game_id"], home_code, away_code, False,
                                          snapshot.get("captured_at"),
                                          game["temporal"]["scheduled_start_utc"], market_keys))
            continue

        mappings.append(MarketMapping(snapshot["snapshot_id"], STATUS_VERIFIED,
                                      "UNIQUE_GAME_DIRECTION_MATCH_PREGAME", snapshot.get("match_id"),
                                      game["game"]["provider_game_id"], home_code, away_code, False,
                                      snapshot.get("captured_at"),
                                      game["temporal"]["scheduled_start_utc"], market_keys))

    status_counts: dict[str, int] = {}
    for mapping in mappings:
        status_counts[mapping.status] = status_counts.get(mapping.status, 0) + 1

    verified = [m for m in mappings if m.status == STATUS_VERIFIED]
    verified_matches = {m.provider_game_id for m in verified}
    verified_snapshots = len(verified)
    multi_snapshot_matches = _multi_snapshot_count(verified)

    return {
        "dataset_kind": "HISTORICAL_MARKET_MAPPING_AUDIT",
        "odds_store_path": str(odds_store_path),
        "snapshot_count": len(mappings),
        "distinct_match_id_count": len({m.match_id for m in mappings if m.match_id}),
        "status_counts": dict(sorted(status_counts.items())),
        "verified_prematch_snapshot_count": verified_snapshots,
        "verified_prematch_distinct_games": len(verified_matches),
        "multi_snapshot_games": multi_snapshot_matches,
        "join_keys": ["chinese_team_name -> canonical_team_code", "match_date -> beijing_date"],
        "provider_game_id_binding_present": False,
        "mapping_is_derived_not_declared": True,
        "research_game_coverage_ratio": (
            round(len(verified_matches) / len(feature_rows), 6) if feature_rows else None
        ),
        "covers_all_research_games": False,
        "roi_or_profitability_computed": False,
        "production_store_write": False,
        "mapping_digest": canonical_digest([m.as_dict() for m in mappings]),
        "mappings": [m.as_dict() for m in mappings],
        "notes": [
            "odds snapshot count is not a match count: several snapshots can describe the same fixture",
            "a verified mapping only means the identity and the pre-kickoff timestamp are supported; "
            "it does not assert the odds are complete or efficient",
            "no ROI, staking or profitability analysis is performed in this phase",
        ],
    }


def _multi_snapshot_count(verified: list[MarketMapping]) -> int:
    counts: dict[str, int] = {}
    for mapping in verified:
        if mapping.provider_game_id:
            counts[mapping.provider_game_id] = counts.get(mapping.provider_game_id, 0) + 1
    return sum(1 for value in counts.values() if value > 1)
