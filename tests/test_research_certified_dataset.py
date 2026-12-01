"""研究数据集适配器的输入契约测试（Workstream B / I1）。"""
from __future__ import annotations

import json

import pytest

from research.certified_dataset import (
    build_research_dataset,
    load_certified_dataset,
    normalize_research_games,
    validate_games,
)
from research.errors import ResearchError


def _ids(games):
    return [g["provider_game_id"] for g in games]


# ---------------------------------------------------------------------------
# 合法输入
# ---------------------------------------------------------------------------

def test_valid_pair_binds_and_normalizes(make_nba_game, certified_pair):
    games = [make_nba_game("1001", kickoff="2026-11-02T00:00:00.000Z"),
             make_nba_game("1002", home="LAL", away="GSW", kickoff="2026-11-03T00:00:00.000Z")]
    dataset_path, cert_path = certified_pair(games)

    binding = load_certified_dataset(dataset_path, cert_path)
    assert binding.certification_verdict == "VERIFIED"
    assert binding.games_digest == binding.certification_games_digest
    assert binding.regular_season_count == 2

    records = normalize_research_games(binding.raw_games, binding=binding)
    assert _ids(records) == ["1001", "1002"]
    assert all(r["actual_start_utc"] is None and r["actual_end_utc"] is None for r in records)
    assert records[0]["dataset_digest"] == binding.games_digest
    assert records[0]["provider_team_id_namespace"] == "balldontlie"


def test_manifest_counts_and_cross_season(make_nba_game, certified_pair):
    first = [make_nba_game("2001", kickoff="2025-11-02T00:00:00.000Z", season=2025),
             make_nba_game("2002", home="LAL", away="GSW",
                           kickoff="2025-11-03T00:00:00.000Z", season=2025)]
    second = [make_nba_game("3001", kickoff="2026-11-02T00:00:00.000Z", season=2026),
              make_nba_game("3002", home="LAL", away="GSW",
                            kickoff="2026-11-03T00:00:00.000Z", season=2026)]
    p1 = certified_pair(first, season=2025, name="s2025")
    p2 = certified_pair(second, season=2026, name="s2026")
    bindings = [load_certified_dataset(*p1), load_certified_dataset(*p2)]

    research = build_research_dataset(bindings, expected_total=4, expected_seasons=2, expected_teams=4)
    manifest = research["manifest"]
    assert manifest["game_count"] == 4
    assert manifest["unique_provider_game_id_count"] == 4
    assert manifest["season_count"] == 2
    assert manifest["cross_season_overlap"] == []
    assert manifest["non_final_games"] == 0 and manifest["non_regular_games"] == 0
    assert manifest["production_store_write"] is False


# ---------------------------------------------------------------------------
# 失败即拒绝
# ---------------------------------------------------------------------------

def test_wrong_dataset_hash_rejected(make_nba_game, certified_pair):
    dataset_path, cert_path = certified_pair([make_nba_game("1001")])
    with pytest.raises(ResearchError) as exc:
        load_certified_dataset(dataset_path, cert_path, expected_dataset_sha256="0" * 64)
    assert exc.value.reason == "dataset_sha256_mismatch"


def test_certification_dataset_binding_mismatch_rejected(make_nba_game, certified_pair, tmp_path):
    dataset_path, cert_path = certified_pair([make_nba_game("1001")])
    payload = json.loads(cert_path.read_text(encoding="utf-8"))
    payload["dataset"]["games"][0]["home_final_score"] = 999
    cert_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(ResearchError) as exc:
        load_certified_dataset(dataset_path, cert_path)
    assert exc.value.reason == "certification_dataset_binding_failed"


def test_unverified_certification_rejected(make_nba_game, certified_pair):
    dataset_path, cert_path = certified_pair([make_nba_game("1001")],
                                             verdict="UNRESOLVED", reasons=["PARTITION_INCOMPLETE"])
    with pytest.raises(ResearchError) as exc:
        load_certified_dataset(dataset_path, cert_path)
    assert exc.value.reason == "certification_not_verified"


def test_certification_with_reasons_rejected(make_nba_game, certified_pair):
    dataset_path, cert_path = certified_pair([make_nba_game("1001")], reasons=["X"])
    payload = json.loads(cert_path.read_text(encoding="utf-8"))
    payload["CURRENT_SEASON_WINDOW_COMPLETE"] = "VERIFIED"
    payload["window_complete"] = True
    cert_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ResearchError) as exc:
        load_certified_dataset(dataset_path, cert_path)
    assert exc.value.reason == "certification_has_reasons"


def test_duplicate_game_id_rejected(make_nba_game, certified_pair):
    game = make_nba_game("1001")
    dataset_path, cert_path = certified_pair([game, dict(game)])
    binding = load_certified_dataset(dataset_path, cert_path)
    problems = validate_games(binding.raw_games, binding=binding)
    assert any("DUPLICATE_GAME_ID" in p for p in problems)
    with pytest.raises(ResearchError) as exc:
        normalize_research_games(binding.raw_games, binding=binding)
    assert exc.value.reason == "research_dataset_invalid"


def test_cross_dataset_id_conflict_rejected(make_nba_game, certified_pair):
    first = [make_nba_game("5001", kickoff="2025-11-02T00:00:00.000Z", season=2025)]
    second = [make_nba_game("5001", kickoff="2026-11-02T00:00:00.000Z", season=2026, home_score=99)]
    p1 = certified_pair(first, season=2025, name="a")
    p2 = certified_pair(second, season=2026, name="b")
    bindings = [load_certified_dataset(*p1), load_certified_dataset(*p2)]
    with pytest.raises(ResearchError) as exc:
        build_research_dataset(bindings)
    assert exc.value.reason == "duplicate_provider_game_id_across_datasets"


def test_non_regular_competition_rejected(make_nba_game, certified_pair):
    game = make_nba_game("1001", competition_type="PLAYOFF")
    dataset_path, cert_path = certified_pair([game])
    binding = load_certified_dataset(dataset_path, cert_path)
    problems = validate_games(binding.raw_games, binding=binding)
    assert any("NON_REGULAR_COMPETITION" in p for p in problems)
    assert any("NOT_REGULAR_ELIGIBLE" in p for p in problems)


def test_non_final_game_rejected(make_nba_game, certified_pair):
    game = make_nba_game("1001", status="scheduled")
    dataset_path, cert_path = certified_pair([game])
    binding = load_certified_dataset(dataset_path, cert_path)
    problems = validate_games(binding.raw_games, binding=binding)
    assert any("NOT_FINAL" in p for p in problems)


def test_unknown_team_code_rejected(make_nba_game, certified_pair):
    game = make_nba_game("1001")
    game["home_code"] = "XXX"
    dataset_path, cert_path = certified_pair([game])
    binding = load_certified_dataset(dataset_path, cert_path)
    problems = validate_games(binding.raw_games, binding=binding)
    assert any("UNKNOWN_TEAM_CODE" in p for p in problems)


def test_home_away_direction_error_rejected(make_nba_game, certified_pair):
    game = make_nba_game("1001")
    game["nba_home_team_id"], game["nba_away_team_id"] = (
        game["nba_away_team_id"], game["nba_home_team_id"])
    dataset_path, cert_path = certified_pair([game])
    binding = load_certified_dataset(dataset_path, cert_path)
    problems = validate_games(binding.raw_games, binding=binding)
    assert any("TEAM_CODE_ID_MISMATCH" in p for p in problems)


def test_same_team_both_sides_rejected(make_nba_game, certified_pair):
    game = make_nba_game("1001", home="BOS", away="BOS")
    dataset_path, cert_path = certified_pair([game])
    binding = load_certified_dataset(dataset_path, cert_path)
    problems = validate_games(binding.raw_games, binding=binding)
    assert any("SAME_TEAM_BOTH_SIDES" in p for p in problems)


def test_invalid_timestamp_rejected(make_nba_game, certified_pair):
    game = make_nba_game("1001")
    game["scheduled_start_utc"] = "not-a-timestamp"
    dataset_path, cert_path = certified_pair([game])
    binding = load_certified_dataset(dataset_path, cert_path)
    problems = validate_games(binding.raw_games, binding=binding)
    assert any("INVALID_SCHEDULED_START" in p for p in problems)


def test_missing_evidence_rejected(make_nba_game, certified_pair):
    game = make_nba_game("1001")
    game["source_content_digest"] = ""
    game["source_observed_at"] = None
    dataset_path, cert_path = certified_pair([game])
    binding = load_certified_dataset(dataset_path, cert_path)
    problems = validate_games(binding.raw_games, binding=binding)
    assert any("MISSING_SOURCE_CONTENT_DIGEST" in p for p in problems)
    assert any("MISSING_SOURCE_OBSERVED_AT" in p for p in problems)


def test_tied_score_rejected(make_nba_game, certified_pair):
    game = make_nba_game("1001", home_score=100, away_score=100)
    dataset_path, cert_path = certified_pair([game])
    binding = load_certified_dataset(dataset_path, cert_path)
    problems = validate_games(binding.raw_games, binding=binding)
    assert any("TIED_SCORE" in p for p in problems)


def test_after_cutoff_game_rejected(make_nba_game, certified_pair):
    game = make_nba_game("1001", kickoff="2026-12-02T00:00:00.000Z")
    dataset_path, cert_path = certified_pair([game])
    binding = load_certified_dataset(dataset_path, cert_path)
    problems = validate_games(binding.raw_games, binding=binding)
    assert any("AFTER_CUTOFF" in p for p in problems)


def test_missing_dataset_file_rejected(tmp_path, certified_pair, make_nba_game):
    dataset_path, cert_path = certified_pair([make_nba_game("1001")])
    with pytest.raises(ResearchError) as exc:
        load_certified_dataset(tmp_path / "nope.json", cert_path)
    assert exc.value.reason == "dataset_path_not_found"
