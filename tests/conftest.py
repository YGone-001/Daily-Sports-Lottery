"""
pytest 公共夹具
==============
把运行时数据目录隔离到临时目录，避免测试污染真实的 `data/` 内容。
同时保证仓库根目录在 `sys.path` 上，使 `import config` / `import utils.*` 可用。
"""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


@pytest.fixture()
def isolated_data_dir(tmp_path, monkeypatch):
    """将 config.DATA_DIR 指向临时目录，并清空球队实力内存缓存。"""
    import config
    from utils import team_strength

    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))
    team_strength.reload()
    yield tmp_path
    team_strength.reload()


@pytest.fixture()
def make_match():
    """构造一场合成比赛（默认：2030 年、未开赛、足球）。"""
    def _make(**overrides):
        match = {
            "id": "500w-2030-01-01-0",
            "sport": "football",
            "league": "英超",
            "date": "2030-01-01",
            "time": "20:00",
            "status": "upcoming",
            "home": "曼城",
            "away": "阿森纳",
            "odds": {"home_win": 1.9, "draw": 3.5, "away_win": 4.0},
        }
        match.update(overrides)
        return match

    return _make


# ---------------------------------------------------------------------------
# 篮球研究夹具（合成数据；绝不依赖本机 reports/ 里的真实运营证据）
# ---------------------------------------------------------------------------

def _bdl_team_ids() -> dict:
    from utils.nba_schedule import NBA_FRANCHISE_MAPPINGS

    return {entry.canonical_code: entry.balldontlie_team_id for entry in NBA_FRANCHISE_MAPPINGS}


def _team_name(code: str) -> str:
    from utils.nba_schedule import NBA_FRANCHISE_MAPPINGS

    for entry in NBA_FRANCHISE_MAPPINGS:
        if entry.canonical_code == code:
            return entry.official_name
    return code


@pytest.fixture()
def make_nba_game():
    """构造一条已认证的规范化 NBA 比赛记录（默认 2026-27、完赛、常规赛）。"""
    ids = _bdl_team_ids()

    def _make(game_id: str, *, home: str = "BOS", away: str = "NYK",
              kickoff: str = "2026-11-02T00:00:00.000Z", season: int = 2026,
              home_score: int = 110, away_score: int = 100,
              ist_stage=None, competition_type: str = "NORMAL_REGULAR",
              observed: str = "2026-12-01T00:00:00+08:00",
              status: str = "final", game_date: str | None = None) -> dict:
        from utils.nba_schedule import convert_utc_to_beijing

        _iso, bj_date, _dt, _reason = convert_utc_to_beijing(kickoff)
        date = game_date or (bj_date or "2026-11-02")
        return {
            "provider": "balldontlie_nba_games",
            "provider_game_id": str(game_id),
            "nba_home_team_id": ids[home],
            "nba_away_team_id": ids[away],
            "home_code": home,
            "away_code": away,
            "home_team_name": _team_name(home),
            "away_team_name": _team_name(away),
            "season": season,
            "season_label": f"{season}-{str(season + 1)[-2:]}",
            "game_date": date,
            "scheduled_start_utc": kickoff,
            "beijing_date": bj_date,
            "game_status": status,
            "home_final_score": home_score,
            "away_final_score": away_score,
            "period": 4,
            "overtime_periods": 0,
            "postseason_flag": False,
            "ist_stage": ist_stage,
            "season_type": None,
            "source_observed_at": observed,
            "source_reference": "https://example.invalid/games",
            "source_content_digest": f"digest-{game_id}",
            "competition_type": competition_type,
            "regular_season_eligible": competition_type in ("NORMAL_REGULAR", "NBA_CUP_REGULAR"),
            "classification_source": "test_fixture",
            "classification_reason": "synthetic fixture",
            "official_rule": "synthetic fixture",
        }

    return _make


@pytest.fixture()
def certified_pair(tmp_path):
    """写出一对自洽的 dataset.json + certification.json，返回 (dataset_path, cert_path)。"""
    import json

    def _write(games: list[dict], *, season: int = 2026, name: str = "pair",
               verdict: str = "VERIFIED", reasons=None, plan_sha256: str = "a" * 64,
               excluded: list[dict] | None = None, cutoff: str = "2026-11-30T12:00:00+00:00") -> tuple:
        excluded = excluded or []
        dataset = {
            "dataset_kind": "nba_historical_completed_games",
            "provider": "balldontlie_nba_games",
            "requested_seasons": [season],
            "season_labels": {str(season): f"{season}-{str(season + 1)[-2:]}"},
            "regular_season_only": True,
            "cutoff_utc": cutoff,
            "game_count": len(games),
            "regular_season_count": len(games),
            "excluded_competition_count": len(excluded),
            "total_completed_games": len(games) + len(excluded),
            "distinct_team_count": len({g["home_code"] for g in games} | {g["away_code"] for g in games}),
            "competition_breakdown": {},
            "date_range": {"min": "2026-10-20", "max": "2026-11-29"},
            "excluded_post_cutoff": 0,
            "conflicting_game_ids": [],
            "production_store_write": False,
            "canonical_market_modified": False,
            "games": games,
            "excluded_competitions": excluded,
        }
        certification = {
            "season": season,
            "season_label": f"{season}-{str(season + 1)[-2:]}",
            "historical_cutoff": cutoff,
            "plan_sha256": plan_sha256,
            "CURRENT_SEASON_WINDOW_COMPLETE": verdict,
            "window_complete": verdict == "VERIFIED",
            "reasons": list(reasons or []),
            "regular_season_games": len(games),
            "dataset": dataset,
            "production_store_write": False,
        }
        dataset_path = tmp_path / f"{name}-dataset.json"
        cert_path = tmp_path / f"{name}-certification.json"
        dataset_path.write_text(json.dumps(dataset, ensure_ascii=False, indent=2), encoding="utf-8")
        cert_path.write_text(json.dumps(certification, ensure_ascii=False, indent=2), encoding="utf-8")
        return dataset_path, cert_path

    return _write
