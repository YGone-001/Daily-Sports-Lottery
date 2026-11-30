"""Tests for the reusable football historical-result matcher and preview."""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import pytest

import config
from tools import football_result_workflow as cli
from utils import football_result_history as history
from utils.evaluation_rows import evaluation_id_for
from utils.prediction_snapshots import snapshot_id_for
from utils.settlements import settlement_id_for

ROOT = Path(__file__).resolve().parents[1]
STORES = (
    "daily_matches.json", "prediction_snapshots.json", "odds_snapshots.json",
    "settlements.json", "evaluation_rows.json", "team_strength.json", "calibrated.json",
)


def _match(mid, *, date="2026-01-02", home="主队", away="客队", status="finished",
           score=None, sport="football", league="测试联赛"):
    return {
        "id": mid, "sport": sport, "league": league, "date": date,
        "time": "20:00", "kickoff_time_known": True, "status": status,
        "home": home, "away": away, "score": score, "odds": None,
    }


def _snap(match, *, generated="2026-01-02T10:00:00+08:00",
          kickoff="2026-01-02T20:00:00+08:00"):
    sid = snapshot_id_for(match["id"], config.MODEL_VERSIONS["football"])
    return {
        "snapshot_id": sid, "match_id": match["id"], "sport": "football",
        "league": match["league"], "home_team": match["home"], "away_team": match["away"],
        "model_name": "elo-poisson-dixon-coles",
        "model_version": config.MODEL_VERSIONS["football"],
        "generated_at": generated, "kickoff_at": kickoff,
        "model_probabilities": {"home_win": 45, "draw": 30, "away_win": 25},
        "market_odds": {}, "market_implied_probabilities": {},
        "expected_values": {}, "expected_score_data": {},
    }


def _source_row(match, *, score=(2, 1), status="finished", date=None,
                home=None, away=None, row_id="500w-2026-01-02-0",
                time_override=None, league_override=None):
    return {
        "id": row_id, "sport": "football", "league": league_override or match.get("league"),
        "date": date or match["date"], "time": time_override or "20:00",
        "kickoff_time_known": True, "status": status,
        "home": home if home is not None else match["home"],
        "away": away if away is not None else match["away"],
        "score": {"ft": list(score)} if score is not None else None,
        "odds": None,
    }


def _write_stores(data_dir: Path, matches, snapshots=None, settlements=None):
    data_dir.mkdir(parents=True, exist_ok=True)
    snapshots = snapshots or {}
    settlements = settlements or {}
    payloads = {
        "daily_matches.json": {"matches": matches, "meta": {"total": len(matches)}},
        "prediction_snapshots.json": {"version": 1,
                                      "snapshots": {s["snapshot_id"]: s for s in snapshots.values()}},
        "odds_snapshots.json": {"version": 1, "snapshots": {}},
        "settlements.json": {"version": 1, "settlements": settlements},
        "evaluation_rows.json": {"version": 1, "rows": {}},
        "team_strength.json": {"teams": {}},
        "calibrated.json": {"ids": []},
        ".refresh_state.json": {"generation": 7, "status": "COMPLETED", "stores": {}},
    }
    for name, value in payloads.items():
        (data_dir / name).write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def _hashes(data_dir: Path):
    return {name: hashlib.sha256((data_dir / name).read_bytes()).hexdigest() for name in STORES}


@pytest.fixture
def base(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    match = _match("500l-2026-01-02-1001")
    snap = _snap(match)
    _write_stores(data_dir, [match], {snap["snapshot_id"]: snap})
    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    return data_dir, match, snap


def test_select_pending_targets_separates_snapshot_availability(base):
    data_dir, match, snap = base
    no_snap = _match("500l-2026-01-02-1002", home="甲队", away="乙队")
    valid = _match("500l-2026-01-02-1003", home="丙队", away="丁队",
                   score={"ft": [1, 0]})
    upcoming = _match("500l-2026-01-02-1004", home="戊队", away="己队", status="upcoming")
    basket = _match("500l-2026-01-02-1005", home="庚队", away="辛队", sport="basketball")
    _write_stores(data_dir, [match, no_snap, valid, upcoming, basket],
                  {snap["snapshot_id"]: snap})
    result = history.select_pending_targets(
        [match, no_snap, valid, upcoming, basket],
        {snap["snapshot_id"]: snap}, {}, max_targets=1,
    )
    assert result["status"] == "OK"
    assert result["eligible_total"] == 1
    assert result["target_count"] == 1
    assert result["targets"][0]["match_id"] == match["id"]
    assert result["not_selected_eligible"] == 0
    assert result["counts"]["no_pregame_snapshot"] == 1


def test_eligible_candidate_uses_existing_identity_functions(base):
    data_dir, match, snap = base
    source = _source_row(match)
    result = history.match_source_rows([source], [match], {snap["snapshot_id"]: snap}, {})
    assert result["status"] == "OK"
    assert result["counts"]["candidates"] == 1
    candidate = result["candidates"][0]
    assert candidate["match_id"] == match["id"]
    assert candidate["snapshot_id"] == snap["snapshot_id"]
    assert candidate["settlement_id"] == settlement_id_for(snap["snapshot_id"])
    assert candidate["evaluation_id"] == evaluation_id_for(
        snap["snapshot_id"], settlement_id_for(snap["snapshot_id"]))
    assert candidate["final_score"] == {"home": 2, "away": 1}
    assert candidate["actual_outcome"] == "home_win"


def test_reversed_orientation_is_rejected_not_swapped(base):
    data_dir, match, snap = base
    source = _source_row(match, home=match["away"], away=match["home"])
    result = history.match_source_rows([source], [match], {snap["snapshot_id"]: snap}, {})
    assert result["status"] == "BLOCKED"
    assert result["rejected"][0]["reason"] == history.STATUS_ORIENTATION
    assert result["candidates"] == []


def test_ambiguous_canonical_pair_is_rejected(base):
    data_dir, match, snap = base
    duplicate = dict(match)
    duplicate["id"] = "500l-2026-01-02-1001-dup"
    result = history.match_source_rows(
        [_source_row(match)], [match, duplicate], {snap["snapshot_id"]: snap}, {})
    assert result["status"] == "BLOCKED"
    assert result["rejected"][0]["reason"] == history.STATUS_AMBIGUOUS
    assert sorted(result["rejected"][0]["canonical_ids"]) == sorted(
        [match["id"], duplicate["id"]])


def test_no_pregame_snapshot_is_rejected(tmp_path):
    match = _match("500l-2026-01-02-1001")
    result = history.match_source_rows([_source_row(match)], [match], {}, {})
    assert result["status"] == "BLOCKED"
    assert result["rejected"][0]["reason"] == history.STATUS_NO_SNAPSHOT


def test_already_settled_is_rejected(base):
    data_dir, match, snap = base
    settlement = {
        "settlement_id": settlement_id_for(snap["snapshot_id"]),
        "snapshot_id": snap["snapshot_id"],
        "match_id": match["id"],
    }
    result = history.match_source_rows(
        [_source_row(match)], [match], {snap["snapshot_id"]: snap},
        {settlement["settlement_id"]: settlement})
    assert result["status"] == "BLOCKED"
    assert result["rejected"][0]["reason"] == history.STATUS_ALREADY_SETTLED


def test_duplicate_and_conflicting_source_rows_are_rejected(base):
    data_dir, match, snap = base
    duplicate = history.match_source_rows(
        [_source_row(match, row_id="500w-0"), _source_row(match, row_id="500w-1")],
        [match], {snap["snapshot_id"]: snap}, {})
    assert duplicate["rejected"][0]["reason"] == history.STATUS_DUPLICATE_SOURCE
    conflict = history.match_source_rows(
        [_source_row(match, score=(2, 1), row_id="500w-0"),
         _source_row(match, score=(0, 0), row_id="500w-1")],
        [match], {snap["snapshot_id"]: snap}, {})
    assert conflict["rejected"][0]["reason"] == history.STATUS_RESULT_CONFLICT


def test_non_final_and_invalid_score_are_rejected(base):
    data_dir, match, snap = base
    not_final = history.match_source_rows(
        [_source_row(match, status="live")], [match], {snap["snapshot_id"]: snap}, {})
    assert not_final["rejected"][0]["reason"] == history.STATUS_NOT_FINAL
    invalid = history.match_source_rows(
        [_source_row(match, score=None)], [match], {snap["snapshot_id"]: snap}, {})
    assert invalid["rejected"][0]["reason"] == history.STATUS_INVALID_SCORE


def test_canonical_result_conflict_is_rejected(base):
    data_dir, match, snap = base
    finished = dict(match, score={"ft": [1, 0]})
    result = history.match_source_rows(
        [_source_row(match, score=(2, 1))], [finished], {snap["snapshot_id"]: snap}, {})
    assert result["status"] == "BLOCKED"
    assert result["rejected"][0]["reason"] == history.STATUS_RESULT_CONFLICT


def test_preview_is_deterministic_and_read_only(base):
    data_dir, match, snap = base
    before = _hashes(data_dir)
    first = history.build_preview([_source_row(match)], data_dir,
                                  source_observed_at="2026-01-03T00:00:00+08:00")
    second = history.build_preview([_source_row(match)], data_dir,
                                   source_observed_at="2026-01-03T00:00:00+08:00")
    assert first["status"] == "PASS"
    assert first["preview_sha256"] == second["preview_sha256"]
    assert first["preview"]["generation"] == 7
    assert first["preview"]["network_requests"] == 0
    assert first["preview"]["canonical_reconciliation"] is False
    assert _hashes(data_dir) == before


def test_cli_select_and_preview_are_read_only(base, tmp_path, monkeypatch):
    data_dir, match, snap = base
    before = _hashes(data_dir)
    output = tmp_path / "select.json"
    assert cli.main(["select", "--data-dir", str(data_dir),
                     "--output", str(output)]) == 0
    selected = json.loads(output.read_text(encoding="utf-8"))
    assert selected["target_count"] == 1
    evidence = tmp_path / "evidence.json"
    evidence.write_text(json.dumps({"source_observed_at": "2026-01-03T00:00:00+08:00",
                                    "rows": [_source_row(match)]}, ensure_ascii=False),
                        encoding="utf-8")
    preview_out = tmp_path / "preview.json"
    exit_code = cli.main(["preview", "--data-dir", str(data_dir),
                          "--evidence", str(evidence),
                          "--evidence-dir", str(tmp_path / "evidence-dir"),
                          "--output", str(preview_out)])
    assert exit_code == 0
    preview = json.loads(preview_out.read_text(encoding="utf-8"))
    assert preview["status"] == "PASS"
    assert preview["target_count"] == 1
    assert _hashes(data_dir) == before


def test_cli_acquire_requires_explicit_network_authorization(base, tmp_path, monkeypatch):
    data_dir, match, snap = base
    called = []
    from utils import fetcher_500
    monkeypatch.setattr(fetcher_500, "fetch_finished_matches",
                        lambda date=None: called.append(date) or [])
    output = tmp_path / "blocked.json"
    code = cli.main(["acquire", "--data-dir", str(data_dir),
                     "--date", "2026-01-02",
                     "--evidence-dir", str(tmp_path / "evidence"),
                     "--output", str(output)])
    assert code == 2
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["reason"] == "NETWORK_AUTHORIZATION_REQUIRED"
    assert payload["requests_performed"] == 0
    assert called == []


def test_cli_acquire_with_mock_retains_evidence_without_data_writes(base, tmp_path, monkeypatch):
    data_dir, match, snap = base
    before = _hashes(data_dir)
    from utils import fetcher_500
    monkeypatch.setattr(fetcher_500, "fetch_finished_matches",
                        lambda date=None: [_source_row(match)])
    monkeypatch.setattr(fetcher_500, "source_diagnostics", lambda: {"wanchang": {"status": "ok"}})
    evidence_dir = tmp_path / "evidence"
    output = tmp_path / "acquire.json"
    code = cli.main(["acquire", "--data-dir", str(data_dir),
                     "--date", "2026-01-02", "--allow-network", "--max-requests", "1",
                     "--evidence-dir", str(evidence_dir), "--output", str(output)])
    assert code == 0
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["requests_performed"] == 1
    assert payload["row_count"] == 1
    assert (evidence_dir / "manifest.json").is_file()
    assert list(evidence_dir.glob("*.rows.json"))
    assert _hashes(data_dir) == before


# ---------------------------------------------------------------------------
# Phase 6-B Workstream B：目标集绑定、严格证据门、原始证据留存
# ---------------------------------------------------------------------------

def test_out_of_scope_target_is_rejected_not_silently_kept(base):
    data_dir, match, snap = base
    source = _source_row(match)
    result = history.match_source_rows(
        [source], [match], {snap["snapshot_id"]: snap}, {},
        target_match_ids={"500l-OTHER-ID"},
    )
    assert result["candidates"] == []
    reasons = {r["reason"] for r in result["rejected"]}
    assert history.STATUS_OUT_OF_SCOPE in reasons
    in_scope = history.match_source_rows(
        [source], [match], {snap["snapshot_id"]: snap}, {},
        target_match_ids={match["id"]},
    )
    assert len(in_scope["candidates"]) == 1


def test_prediction_must_be_strictly_before_kickoff(base):
    data_dir, match, snap = base
    source = _source_row(match)
    equal_time = dict(snap, generated_at="2026-01-02T20:00:00+08:00")
    result = history.match_source_rows(
        [source], [match], {equal_time["snapshot_id"]: equal_time}, {})
    assert result["candidates"] == []
    assert history.STATUS_NOT_STRICTLY_PREGAME in {r["reason"] for r in result["rejected"]}

    naive = dict(snap, generated_at="2026-01-02T10:00:00")  # naive -> fail closed
    result2 = history.match_source_rows(
        [source], [match], {naive["snapshot_id"]: naive}, {})
    assert history.STATUS_NOT_STRICTLY_PREGAME in {r["reason"] for r in result2["rejected"]}

    missing = dict(snap, kickoff_at=None)
    result3 = history.match_source_rows(
        [source], [match], {missing["snapshot_id"]: missing}, {})
    # 快照侧缺 kickoff 时既有快照有效性门先拒绝（同样 fail closed）
    assert {history.STATUS_NOT_STRICTLY_PREGAME, history.STATUS_NO_SNAPSHOT} & \
        {r["reason"] for r in result3["rejected"]}


def test_snapshot_identity_mismatch_is_rejected(base):
    data_dir, match, snap = base
    source = _source_row(match)
    wrong_home = dict(snap, home_team="别的队")
    result = history.match_source_rows(
        [source], [match], {wrong_home["snapshot_id"]: wrong_home}, {})
    assert history.STATUS_SNAPSHOT_IDENTITY in {r["reason"] for r in result["rejected"]}

    wrong_sport = dict(snap, sport="basketball")
    result2 = history.match_source_rows(
        [source], [match], {wrong_sport["snapshot_id"]: wrong_sport}, {})
    assert history.STATUS_SNAPSHOT_IDENTITY in {r["reason"] for r in result2["rejected"]}


def test_source_kickoff_and_competition_evidence_required(base):
    data_dir, match, snap = base
    source = _source_row(match)
    mismatched_time = _source_row(match, time_override="21:00")
    result = history.match_source_rows(
        [mismatched_time], [match], {snap["snapshot_id"]: snap}, {})
    assert history.STATUS_KICKOFF_CONFLICT in {r["reason"] for r in result["rejected"]}

    unknown_time = _source_row(match)
    unknown_time["kickoff_time_known"] = False
    result2 = history.match_source_rows(
        [unknown_time], [match], {snap["snapshot_id"]: snap}, {})
    assert history.STATUS_KICKOFF_UNAVAILABLE in {r["reason"] for r in result2["rejected"]}

    other_league = _source_row(match, league_override="另一个联赛")
    result3 = history.match_source_rows(
        [other_league], [match], {snap["snapshot_id"]: snap}, {})
    assert history.STATUS_COMPETITION_CONFLICT in {r["reason"] for r in result3["rejected"]}


def test_preview_target_scope_is_explicit(base):
    data_dir, match, snap = base
    source = _source_row(match)
    unbound = history.build_preview([source], data_dir)
    assert unbound["preview"]["target_scope"] == "UNBOUND"
    assert unbound["preview"]["approved_target_match_ids"] is None
    bound = history.build_preview([source], data_dir,
                                  target_match_ids={match["id"], "500l-OTHER"})
    assert bound["preview"]["target_scope"] == "BOUND"
    assert bound["preview"]["approved_target_match_ids"] == sorted({match["id"], "500l-OTHER"})
    assert bound["preview"]["parser_version"] == history.PARSER_VERSION


def test_preview_consumed_evidence_enters_digest(base):
    data_dir, match, snap = base
    source = _source_row(match)
    plain = history.build_preview([source], data_dir)
    with_evidence = history.build_preview(
        [source], data_dir,
        consumed_evidence=[{"path": "x.rows.json", "sha256": "ab" * 32,
                            "verified_against_manifest": True}])
    assert plain["preview_sha256"] != with_evidence["preview_sha256"]
    assert with_evidence["preview"]["consumed_evidence"][0]["sha256"] == "ab" * 32


def test_acquire_binds_targets_and_rejects_unknown_ids(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    match = _match("500l-2026-01-02-1001")
    _write_stores(data_dir, [match])
    evidence_dir = tmp_path / "evidence"
    evidence_dir.mkdir()
    result = cli._acquire(data_dir, evidence_dir, ["2026-01-02"],
                          allow_network=False, max_requests=1,
                          match_ids=["500l-DOES-NOT-EXIST"])
    assert result["status"] == "BLOCKED"
    assert result["reason"] == "NETWORK_AUTHORIZATION_REQUIRED"
    # 超预算前先拒绝网络，但显式目标超限在授权网络时必须拒绝
    result2 = cli._acquire(data_dir, evidence_dir, ["2026-01-02"],
                           allow_network=True, max_requests=1,
                           match_ids=[f"500l-x-{i}" for i in range(50)])
    assert result2["status"] == "BLOCKED"
    assert result2["reason"] == "TARGET_LIMIT_EXCEEDED"


def test_acquire_persists_raw_response_with_metadata(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    match = _match("500l-2026-01-02-1001")
    _write_stores(data_dir, [match])
    evidence_dir = tmp_path / "evidence"
    evidence_dir.mkdir()

    from utils import fetcher_500
    fake_rows = [{
        "id": "500w-0", "sport": "football", "league": "测试联赛", "round": "",
        "date": "2026-01-02", "time": "20:00", "kickoff_time_known": True,
        "status": "finished", "home": "主队", "away": "客队",
        "score": {"ft": [2, 1]}, "odds": None,
    }]
    fake_raw = {
        "requested_date": "2026-01-02",
        "request_started_at": "2026-01-02T10:00:00+08:00",
        "response_observed_at": "2026-01-02T10:00:01+08:00",
        "http_status": 200, "error_type": None,
        "final_url": "https://live.500.com/wanchang.php?e=2026-01-02",
        "redirect_count": 0,
        "response_sha256": "cd" * 32,
        "response_byte_count": 11,
        "response_bytes": b"<html>ok</html>",
    }
    monkeypatch.setattr(fetcher_500, "fetch_finished_matches", lambda date=None: fake_rows)
    monkeypatch.setattr(fetcher_500, "last_wanchang_raw_observation", lambda: dict(fake_raw))
    monkeypatch.setattr(fetcher_500, "wanchang_raw_response_bytes", lambda: fake_raw["response_bytes"])
    monkeypatch.setattr(fetcher_500, "source_diagnostics",
                        lambda: {"wanchang": {"status": "ok"}})

    result = cli._acquire(data_dir, evidence_dir, ["2026-01-02"],
                          allow_network=True, max_requests=1, match_ids=[match["id"]])
    assert result["status"] == "OK"
    entry = result["requests"][0]
    for key in ("actual_request_started_at", "actual_response_observed_at", "http_status",
                "response_sha256", "redirect_count", "parser_version", "observed_date_window"):
        assert key in entry
    assert entry["observed_date_window"]["min"] == "2026-01-02"
    assert result["approved_target_match_ids"] == [match["id"]]
    raw_path = Path(entry["raw_evidence_path"])
    assert raw_path.is_file() and raw_path.read_bytes() == b"<html>ok</html>"

    # 预览从 manifest 绑定目标集并复核证据摘要
    preview = cli._preview(data_dir, evidence_dir, None)
    assert preview["target_scope"] == "BOUND_MANIFEST"
    assert preview["preview"]["target_scope"] == "BOUND"
    assert preview["preview"]["consumed_evidence"][0]["verified_against_manifest"] is True


def test_preview_fails_closed_on_evidence_digest_mismatch(tmp_path):
    data_dir = tmp_path / "data"
    match = _match("500l-2026-01-02-1001")
    _write_stores(data_dir, [match])
    evidence_dir = tmp_path / "evidence"
    evidence_dir.mkdir()
    manifest = {
        "approved_target_match_ids": [match["id"]],
        "evidence_files": [str(evidence_dir / "stub.rows.json")],
        "requests": [{"evidence_path": str(evidence_dir / "stub.rows.json"),
                      "evidence_sha256": "00" * 32}],
    }
    (evidence_dir / "manifest.json").write_text(
        json.dumps(manifest), encoding="utf-8", )
    (evidence_dir / "stub.rows.json").write_text('{"rows": [], "source_observed_at": null}',
                                                 encoding="utf-8")
    result = cli._preview(data_dir, evidence_dir, None)
    assert result["status"] == "BLOCKED"
    assert result["reason"] == "EVIDENCE_DIGEST_MISMATCH"


def test_fetcher_raw_observation_defaults_empty_and_is_read_only():
    from utils import fetcher_500
    snapshot_before = dict(fetcher_500._LAST_WANCHANG_RAW)
    meta = fetcher_500.last_wanchang_raw_observation()
    assert "response_bytes" not in meta
    assert dict(fetcher_500._LAST_WANCHANG_RAW) == snapshot_before


# ---------------------------------------------------------------------------
# Phase 7-C Workstream A：受控历史足球结算执行测试（完全隔离临时夹具）
# ---------------------------------------------------------------------------

def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _build_pk_html(entries: list[tuple[str, str, str, str, int, int]]) -> bytes:
    """构造含真实 pk 全场结构行的 GBK HTML（可被 _parse_wanchang 确定性重放）。"""
    rows = []
    for idx, (league, mmdd_hhmm, home, away, hg, ag) in enumerate(entries):
        rows.append(
            f'<tr id="a{idx}">'
            f'<td>{league}</td><td>第1轮</td><td>{mmdd_hhmm}</td><td><span>完</span></td>'
            f'<td><span class="mainName">{home}</span></td>'
            f'<td><div class="pk"><a class="clt1">{hg}</a><a class="fhuise">平手</a><a class="clt3">{ag}</a></div></td>'
            f'<td><span class="clientName">{away}</span></td>'
            f'<td>0 - 0</td><td></td><td>析</td></tr>'
        )
    return ("<html><table>" + "".join(rows) + "</table></html>").encode("gb18030")


def _setup_exec_scene(tmp_path: Path, monkeypatch, *, replay_mode: bool = False):
    """构建隔离的 7-store + 原始 HTML + 清单 + EXECUTION_GRADE 预览测试夹具。"""
    from utils import evaluation_rows as er_mod, refresh_state, settlements as st_mod
    from utils.daily_loader import BEIJING_TZ, override_beijing_now
    from utils.fetcher_500 import _parse_wanchang
    from datetime import datetime

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    m1 = _match("500l-2026-10-29-3004", date="2026-10-29", home="帕德博恩", away="斯图加特",
                league="德国杯", status="finished", score=None)
    m1["time"] = "01:00"
    m1["round"] = "第二圈"
    m1["jczq_no"] = "3004"
    m1["odds"] = {"home_win": 2.5, "draw": 3.58, "away_win": 2.22, "matchnum": "3004"}
    m1["market_tracked"] = True

    m2 = _match("500l-2026-10-29-3005", date="2026-10-29", home="威尼斯", away="国际米兰",
                league="意甲", status="finished", score=None)
    m2["time"] = "01:30"
    m2["round"] = "第9轮"
    m2["jczq_no"] = "3005"
    m2["odds"] = {"home_win": 6.0, "draw": 4.2, "away_win": 1.38, "matchnum": "3005"}
    m2["market_tracked"] = True

    unrelated = _match("500l-2026-10-29-3099", date="2026-10-29", home="甲队", away="乙队",
                       league="法甲", status="upcoming", score=None)
    unrelated["market_tracked"] = True

    s1 = _snap(m1, generated="2026-10-28T23:00:00+08:00", kickoff="2026-10-29T01:00:00+08:00")
    s2 = _snap(m2, generated="2026-10-28T23:00:00+08:00", kickoff="2026-10-29T01:30:00+08:00")

    stores_payloads = {
        "daily_matches.json": {"matches": [m1, m2, unrelated], "meta": {"total": 3}},
        "prediction_snapshots.json": {"version": 1, "snapshots": {s1["snapshot_id"]: s1, s2["snapshot_id"]: s2}},
        "odds_snapshots.json": {"version": 1, "snapshots": {"o1": {"match_id": m1["id"]}}},
        "settlements.json": {"version": 1, "settlements": {}},
        "evaluation_rows.json": {"version": 1, "rows": {}},
        "team_strength.json": {"teams": {"帕德博恩": {"elo": 1600}}},
        "calibrated.json": {"ids": ["seed"]},
    }
    for name, payload in stores_payloads.items():
        (data_dir / name).write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True), encoding="utf-8")

    owner = refresh_state.owner_record("synthetic-setup")
    gen = refresh_state.begin(str(data_dir), owner=owner)
    refresh_state.complete(str(data_dir), owner=owner, generation=gen, outcome="COMPLETED")
    digests = refresh_state.store_digests(str(data_dir))
    hashes_file = tmp_path / "expected-store-hashes.json"
    hashes_file.write_text(json.dumps({"generation": gen, "store_digests": digests}, indent=2), encoding="utf-8")

    raw_bytes = _build_pk_html([
        ("德国杯", "10-29 01:00", "帕德博恩", "斯图加特", 0, 1),
        ("意甲", "10-29 01:30", "威尼斯", "国际米兰", 0, 2),
    ])
    observed_iso = "2026-10-29T10:00:00+08:00"
    parsed_rows = _parse_wanchang(raw_bytes.decode("gb18030", errors="replace"))
    assert len(parsed_rows) == 2

    orig_dir = tmp_path / "orig-evidence"
    orig_dir.mkdir()
    orig_raw = orig_dir / "wanchang-2026-10-28.raw.html"
    orig_raw.write_bytes(raw_bytes)
    orig_rows_file = orig_dir / "wanchang-2026-10-28.rows.json"
    orig_rows_file.write_text(
        json.dumps({"source_observed_at": observed_iso, "rows": parsed_rows}, ensure_ascii=False),
        encoding="utf-8",
    )
    orig_manifest_path = orig_dir / "manifest.json"
    orig_manifest = {
        "status": "OK",
        "provider": "500_com_wanchang",
        "parser_version": history.PARSER_VERSION,
        "approved_target_count": 2,
        "approved_target_match_ids": [m1["id"], m2["id"]],
        "evidence_files": [str(orig_rows_file)],
        "requests": [{
            "date": "2026-10-28",
            "observed_at": observed_iso,
            "parser_version": history.PARSER_VERSION,
            "evidence_path": str(orig_rows_file),
            "evidence_sha256": _sha256_file(orig_rows_file),
            "raw_evidence_path": str(orig_raw),
            "raw_evidence_sha256": _sha256_file(orig_raw),
            "response_sha256": _sha256_file(orig_raw),
        }],
    }
    orig_manifest_path.write_text(json.dumps(orig_manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    if replay_mode:
        evidence_dir = tmp_path / "replay-evidence"
        evidence_dir.mkdir()
        replay_raw = evidence_dir / "wanchang-2026-10-28.raw.html"
        replay_raw.write_bytes(raw_bytes)
        replay_rows = evidence_dir / "wanchang-2026-10-28-replayed.rows.json"
        replay_rows.write_text(
            json.dumps({"source_observed_at": observed_iso, "rows": parsed_rows}, ensure_ascii=False),
            encoding="utf-8",
        )
        replay_manifest_path = evidence_dir / "manifest.json"
        replay_manifest = {
            "manifest_kind": "OFFLINE_CORRECTED_REPLAY",
            "status": "OK",
            "provider": "500_com_wanchang",
            "parser_version": history.PARSER_VERSION,
            "original_acquisition_manifest_sha256": _sha256_file(orig_manifest_path),
            "approved_target_count": 2,
            "approved_target_match_ids": [m1["id"], m2["id"]],
            "evidence_files": [str(replay_rows)],
            "requests": [{
                "date": "2026-10-28",
                "observed_at": observed_iso,
                "parser_version": history.PARSER_VERSION,
                "derived_from_original_response": True,
                "evidence_path": str(replay_rows),
                "evidence_sha256": _sha256_file(replay_rows),
                "raw_evidence_path": str(replay_raw),
                "raw_evidence_sha256": _sha256_file(replay_raw),
                "original_response_sha256": _sha256_file(orig_raw),
            }],
        }
        replay_manifest_path.write_text(json.dumps(replay_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        evidence_dir = orig_dir
        replay_manifest_path = orig_manifest_path

    preview = cli._preview(data_dir, evidence_dir, None)
    assert preview["status"] == "PASS"
    assert preview["preview_grade"] == "EXECUTION_GRADE"
    assert preview["execution_eligible"] is True

    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "RUNTIME_WRITES_ENABLED", True)
    return {
        "tmp_path": tmp_path,
        "data_dir": data_dir,
        "evidence_dir": evidence_dir,
        "preview_path": evidence_dir / "preview.json",
        "preview": preview,
        "target_manifest_path": orig_manifest_path,
        "target_manifest_sha256": _sha256_file(orig_manifest_path),
        "replay_manifest_path": replay_manifest_path,
        "replay_manifest_sha256": _sha256_file(replay_manifest_path),
        "hashes_file": hashes_file,
        "generation": gen,
        "before_hashes": digests,
        "matches": [m1, m2, unrelated],
        "snapshots": [s1, s2],
        "st_mod": st_mod,
        "er_mod": er_mod,
        "refresh_state": refresh_state,
        "override_now": override_beijing_now(datetime(2026, 11, 30, 21, 0, tzinfo=BEIJING_TZ)),
    }


def _exec_cli_args(scene, *, confirm: bool = True, receipt: Path | None = None,
                   backup_dir: Path | None = None, extra: list[str] | None = None) -> list[str]:
    argv = [
        "execute",
        "--data-dir", str(scene["data_dir"]),
        "--evidence-dir", str(scene["evidence_dir"]),
        "--preview", str(scene["preview_path"]),
        "--expected-preview-sha256", scene["preview"]["preview_sha256"],
        "--target-manifest", str(scene["target_manifest_path"]),
        "--expected-target-manifest-sha256", scene["target_manifest_sha256"],
        "--expected-generation", str(scene["generation"]),
        "--expected-store-hashes", str(scene["hashes_file"]),
    ]
    if scene["replay_manifest_path"] != scene["target_manifest_path"]:
        argv.extend([
            "--replay-manifest", str(scene["replay_manifest_path"]),
            "--expected-replay-manifest-sha256", scene["replay_manifest_sha256"],
        ])
    if confirm:
        argv.append("--confirm-production-write")
    if receipt is not None:
        argv.extend(["--receipt", str(receipt)])
    if backup_dir is not None:
        argv.extend(["--backup-dir", str(backup_dir)])
    if extra:
        argv.extend(extra)
    return argv


@pytest.mark.parametrize("replay_mode", [False, True])
def test_execute_succeeds_on_isolated_fixture_with_three_store_boundary(tmp_path, monkeypatch, replay_mode):
    """受控执行只改写三库、保持其余四库逐字节不变、不伪造刷新标记、留存精确备份与回执。"""
    scene = _setup_exec_scene(tmp_path, monkeypatch, replay_mode=replay_mode)
    receipt = tmp_path / "exec-receipt.json"
    backup_dir = tmp_path / "exec-backups"
    out = tmp_path / "exec-out.json"
    with scene["override_now"]:
        code = cli.main(_exec_cli_args(scene, receipt=receipt, backup_dir=backup_dir, extra=["--output", str(out)]))
    assert code == 0
    res = json.loads(out.read_text(encoding="utf-8"))
    assert res["status"] == history.EXEC_CREATED
    assert res["execution_completed"] is True
    assert res["authorized_targets"] == 2
    assert res["canonical_scores_updated"] == 2
    assert res["settlement_records_created"] == 2
    assert res["evaluation_rows_created"] == 2
    assert res["already_identical_records"] == 0
    assert res["rejected_targets"] == 0
    assert res["conflicting_targets"] == 0
    assert sorted(res["unchanged_protected_stores"]) == sorted(history.UNCHANGED_PROTECTED_STORES)

    # 其余四库逐字节不变；三库备份与原摘要逐字节一致
    after_hashes = scene["refresh_state"].store_digests(str(scene["data_dir"]))
    for name in history.UNCHANGED_PROTECTED_STORES:
        assert after_hashes[name] == scene["before_hashes"][name]
    for name in history.WRITE_SCOPE:
        assert after_hashes[name] != scene["before_hashes"][name]
        bak = backup_dir / f"{name}.bak"
        assert bak.is_file() and _sha256_file(bak) == scene["before_hashes"][name]

    # 刷新标记未被伪造完成：诚实报告 STALE_EXPECTED_TARGETED_MUTATION
    rms = res["refresh_marker_state"]
    assert rms["lease_begin_called"] is False
    assert rms["lease_complete_called"] is False
    assert rms["generation_after"] == scene["generation"]
    assert rms["consistency_after"] is False
    assert rms["expected_targeted_mutation_state"] == "STALE_EXPECTED_TARGETED_MUTATION"
    assert rms["protected_runtime_integrity"] == "EXPECTED_TARGETED_MUTATION_MARKER_STALE"

    # Canonical 无关字段与无关比赛完全保全
    post_matches = json.loads((scene["data_dir"] / "daily_matches.json").read_text(encoding="utf-8"))["matches"]
    assert len(post_matches) == 3
    by_id = {m["id"]: m for m in post_matches}
    assert by_id["500l-2026-10-29-3004"]["score"] == {"ft": [0, 1]}
    assert by_id["500l-2026-10-29-3004"]["odds"] == scene["matches"][0]["odds"]
    assert by_id["500l-2026-10-29-3005"]["score"] == {"ft": [0, 2]}
    assert by_id["500l-2026-10-29-3099"] == scene["matches"][2]

    # 既有 API 幂等性：再次调用 settle_snapshot / capture_evaluation_row 不新建重复记录
    s_rec, s_created = scene["st_mod"].settle_snapshot(scene["snapshots"][0], by_id["500l-2026-10-29-3004"])
    e_rec, e_created = scene["er_mod"].capture_evaluation_row(scene["snapshots"][0], s_rec)
    assert s_created is False and e_created is False
    assert e_rec["settlement_id"] == s_rec["settlement_id"]

    # 用旧预览再次执行被 STALE_STORES 拒绝且零写入；再次预览被 ALREADY_SETTLED 拒绝
    receipt2 = tmp_path / "exec-receipt-2.json"
    code2 = cli.main(_exec_cli_args(scene, receipt=receipt2))
    assert code2 == cli.EXIT_BLOCKED
    assert not receipt2.exists()
    assert scene["refresh_state"].store_digests(str(scene["data_dir"])) == after_hashes
    repreview = cli._preview(scene["data_dir"], scene["evidence_dir"], None)
    assert repreview["status"] == "BLOCKED"
    assert repreview["preview"]["counts"]["candidates"] == 0


def test_execute_gates_require_confirm_write_flag_and_no_cli_expansion(tmp_path, monkeypatch):
    """缺 --confirm-production-write、写开关关闭、或 CLI --match-id 试图扩界一律零写入拒绝。"""
    scene = _setup_exec_scene(tmp_path, monkeypatch)
    r1 = tmp_path / "r1.json"
    assert cli.main(_exec_cli_args(scene, confirm=False, receipt=r1)) == cli.EXIT_BLOCKED
    assert not r1.exists()
    assert scene["refresh_state"].store_digests(str(scene["data_dir"])) == scene["before_hashes"]

    monkeypatch.setattr(config, "RUNTIME_WRITES_ENABLED", False)
    assert cli.main(_exec_cli_args(scene, confirm=True, receipt=r1)) == cli.EXIT_BLOCKED
    assert scene["refresh_state"].store_digests(str(scene["data_dir"])) == scene["before_hashes"]

    monkeypatch.setattr(config, "RUNTIME_WRITES_ENABLED", True)
    out_expand = tmp_path / "expand.json"
    code = cli.main(_exec_cli_args(
        scene, receipt=r1,
        extra=["--match-id", "500l-2026-10-29-3004", "--match-id", "500l-2026-10-29-3005",
               "--match-id", "500l-2026-10-29-3099", "--output", str(out_expand)],
    ))
    assert code == cli.EXIT_BLOCKED
    assert json.loads(out_expand.read_text(encoding="utf-8"))["reason"] == "UNAUTHORIZED_TARGET_EXPANSION"
    assert scene["refresh_state"].store_digests(str(scene["data_dir"])) == scene["before_hashes"]


def test_execute_rejects_research_only_stale_or_tampered_evidence_zero_writes(tmp_path, monkeypatch):
    """RESEARCH_ONLY 预览（模拟 D1 现存态）、过期预览/代号、摘要变更、重放不符全部零写入拒绝。"""
    scene = _setup_exec_scene(tmp_path, monkeypatch, replay_mode=True)

    # 1. RESEARCH_ONLY 预览拒绝（不得升格执行）
    research_preview = copy.deepcopy(scene["preview"])
    research_preview["preview_grade"] = "RESEARCH_ONLY"
    research_preview["execution_eligible"] = False
    research_path = tmp_path / "research-preview.json"
    research_path.write_text(json.dumps(research_preview), encoding="utf-8")
    out = tmp_path / "out.json"
    res = history.execute_historical_settlement(
        data_dir=scene["data_dir"], evidence_dir=scene["evidence_dir"],
        preview_path=research_path, expected_preview_sha256=research_preview["preview_sha256"],
        target_manifest_path=scene["target_manifest_path"],
        expected_target_manifest_sha256=scene["target_manifest_sha256"],
        replay_manifest_path=scene["replay_manifest_path"],
        expected_replay_manifest_sha256=scene["replay_manifest_sha256"],
        expected_generation=scene["generation"],
        expected_store_hashes_path=scene["hashes_file"],
        confirm_production_write=True, code_sha=cli._code_sha(), repo_root=ROOT,
    )
    assert res["status"] == history.EXEC_BLOCKED
    assert res["reason"] == "PREVIEW_NOT_EXECUTION_GRADE"
    assert scene["refresh_state"].store_digests(str(scene["data_dir"])) == scene["before_hashes"]

    # 2. 过期预览摘要 / 过期 generation / 保护库摘要变更
    bad_sha_res = history.execute_historical_settlement(
        data_dir=scene["data_dir"], evidence_dir=scene["evidence_dir"],
        preview_path=scene["preview_path"], expected_preview_sha256="0" * 64,
        target_manifest_path=scene["target_manifest_path"],
        expected_target_manifest_sha256=scene["target_manifest_sha256"],
        replay_manifest_path=scene["replay_manifest_path"],
        expected_replay_manifest_sha256=scene["replay_manifest_sha256"],
        expected_generation=scene["generation"],
        expected_store_hashes_path=scene["hashes_file"],
        confirm_production_write=True, code_sha=cli._code_sha(), repo_root=ROOT,
    )
    assert bad_sha_res["reason"] == "PREVIEW_DIGEST_MISMATCH"

    bad_gen_res = history.execute_historical_settlement(
        data_dir=scene["data_dir"], evidence_dir=scene["evidence_dir"],
        preview_path=scene["preview_path"], expected_preview_sha256=scene["preview"]["preview_sha256"],
        target_manifest_path=scene["target_manifest_path"],
        expected_target_manifest_sha256=scene["target_manifest_sha256"],
        replay_manifest_path=scene["replay_manifest_path"],
        expected_replay_manifest_sha256=scene["replay_manifest_sha256"],
        expected_generation=scene["generation"] - 1,
        expected_store_hashes_path=scene["hashes_file"],
        confirm_production_write=True, code_sha=cli._code_sha(), repo_root=ROOT,
    )
    assert bad_gen_res["reason"] == "PREVIEW_GENERATION_MISMATCH"

    # 修改受保护库 calibrated.json 导致运行摘要与标记不符 → 零写入拒绝
    (scene["data_dir"] / "calibrated.json").write_text('{"ids":["tampered"]}', encoding="utf-8")
    cal_bad = cli.main(_exec_cli_args(scene, receipt=tmp_path / "r-cal.json", extra=["--output", str(out)]))
    assert cal_bad == cli.EXIT_BLOCKED
    assert json.loads(out.read_text(encoding="utf-8"))["reason"] == "INCONSISTENT_RUNTIME"


def test_execute_rejects_snapshot_and_store_conflicts_zero_writes(tmp_path, monkeypatch):
    """快照篡改、竞争物理赛事、既有比分/结算/评估行冲突均在提交前零写入拒绝。"""
    # 1. 快照篡改（非严格赛前 / 摘要不符）
    s1 = _setup_exec_scene(tmp_path / "case1", monkeypatch)
    snaps = json.loads((s1["data_dir"] / "prediction_snapshots.json").read_text(encoding="utf-8"))
    snaps["snapshots"][s1["snapshots"][0]["snapshot_id"]]["home_elo"] = 1999.0
    (s1["data_dir"] / "prediction_snapshots.json").write_text(json.dumps(snaps), encoding="utf-8")
    # 同步刷新哈希仅用于隔离测试目标级校验（绕过七库前置拦截直接测目标级重校验）
    owner = s1["refresh_state"].owner_record("t")
    gen = s1["refresh_state"].begin(str(s1["data_dir"]), owner=owner)
    s1["refresh_state"].complete(str(s1["data_dir"]), owner=owner, generation=gen, outcome="COMPLETED")
    # 预期摘要与预览仍绑定旧快照，测试 PREVIEW_STORE_HASHES_MISMATCH；改用同步后的新摘要测试目标级冲突
    (s1["hashes_file"]).write_text(
        json.dumps(s1["refresh_state"].store_digests(str(s1["data_dir"]))), encoding="utf-8"
    )
    prev_json = json.loads(s1["preview_path"].read_text(encoding="utf-8"))
    prev_json["preview"]["store_hashes"] = s1["refresh_state"].store_digests(str(s1["data_dir"]))
    prev_json["preview"]["generation"] = gen
    prev_json["preview_sha256"] = history.canonical_digest(prev_json["preview"])
    s1["preview_path"].write_text(json.dumps(prev_json), encoding="utf-8")
    s1["preview"] = prev_json
    s1["generation"] = gen
    before = s1["refresh_state"].store_digests(str(s1["data_dir"]))
    out1 = tmp_path / "case1" / "out.json"
    assert cli.main(_exec_cli_args(s1, receipt=tmp_path / "case1" / "r.json", extra=["--output", str(out1)])) == cli.EXIT_PREVIEW_BLOCKED
    r1_json = json.loads(out1.read_text(encoding="utf-8"))
    assert r1_json["status"] == history.EXEC_REJECTED
    assert r1_json["reason"] == "SNAPSHOT_DIGEST_MISMATCH"
    assert s1["refresh_state"].store_digests(str(s1["data_dir"])) == before

    # 2. 既有结算结果冲突 → CONFLICT 零写入
    s2 = _setup_exec_scene(tmp_path / "case2", monkeypatch)
    sid0 = s2["snapshots"][0]["snapshot_id"]
    settle_id0 = settlement_id_for(sid0)
    (s2["data_dir"] / "settlements.json").write_text(json.dumps({
        "version": 1,
        "settlements": {
            settle_id0: {
                "settlement_id": settle_id0, "snapshot_id": sid0, "match_id": s2["matches"][0]["id"],
                "final_score": {"home": 3, "away": 0}, "actual_outcome": "home_win",
                "result_fingerprint": s2["st_mod"].result_fingerprint({"home": 3, "away": 0}),
                "prediction_generated_at": s2["snapshots"][0]["generated_at"],
                "kickoff_at": s2["snapshots"][0]["kickoff_at"],
            }
        },
    }), encoding="utf-8")
    owner2 = s2["refresh_state"].owner_record("t2")
    gen2 = s2["refresh_state"].begin(str(s2["data_dir"]), owner=owner2)
    s2["refresh_state"].complete(str(s2["data_dir"]), owner=owner2, generation=gen2, outcome="COMPLETED")
    d2 = s2["refresh_state"].store_digests(str(s2["data_dir"]))
    s2["hashes_file"].write_text(json.dumps(d2), encoding="utf-8")
    prev2 = json.loads(s2["preview_path"].read_text(encoding="utf-8"))
    prev2["preview"]["store_hashes"] = d2
    prev2["preview"]["generation"] = gen2
    prev2["preview_sha256"] = history.canonical_digest(prev2["preview"])
    s2["preview_path"].write_text(json.dumps(prev2), encoding="utf-8")
    s2["preview"] = prev2
    s2["generation"] = gen2
    out2 = tmp_path / "case2" / "out.json"
    assert cli.main(_exec_cli_args(s2, receipt=tmp_path / "case2" / "r.json", extra=["--output", str(out2)])) == cli.EXIT_PREVIEW_BLOCKED
    r2_json = json.loads(out2.read_text(encoding="utf-8"))
    assert r2_json["status"] == history.EXEC_CONFLICT
    assert r2_json["reason"] == "CONFLICTING_EXISTING_SETTLEMENT"
    assert s2["refresh_state"].store_digests(str(s2["data_dir"])) == d2


def test_execute_partial_write_preserves_backups_and_per_target_outcomes(tmp_path, monkeypatch):
    """提交中途写入失败时必须报告 PARTIAL_WRITE、保全原始备份字节与逐目标结果，绝不静默回滚。"""
    scene = _setup_exec_scene(tmp_path, monkeypatch)
    real_capture = scene["er_mod"].capture_evaluation_row
    seen_calls = []

    def fail_second(snapshot, settlement, *, now=None):
        seen_calls.append(settlement["match_id"])
        if len(seen_calls) == 2:
            raise OSError("simulated disk error on second evaluation row")
        return real_capture(snapshot, settlement, now=now)

    monkeypatch.setattr(scene["er_mod"], "capture_evaluation_row", fail_second)
    receipt = tmp_path / "partial-receipt.json"
    backup_dir = tmp_path / "partial-backups"
    out = tmp_path / "partial-out.json"
    with scene["override_now"]:
        code = cli.main(_exec_cli_args(scene, receipt=receipt, backup_dir=backup_dir, extra=["--output", str(out)]))
    assert code == cli.EXIT_PARTIAL_WRITE
    res = json.loads(out.read_text(encoding="utf-8"))
    assert res["status"] == history.EXEC_PARTIAL_WRITE
    assert res["backups_intact"] is True
    assert res["rollback_attempted"] is False
    assert res["automatic_retry"] is False
    assert res["recovery_review_required"] is True
    assert res["canonical_scores_updated"] == 2
    assert res["settlement_records_created"] == 2
    assert res["evaluation_rows_created"] == 1
    assert [o["classification"] for o in res["per_target_outcomes"]] == [
        history.EXEC_CREATED, history.EXEC_PARTIAL_WRITE
    ]
    # 备份逐字节完好；其余四库字节不变；回执同步落地
    for name in history.WRITE_SCOPE:
        assert _sha256_file(backup_dir / f"{name}.bak") == scene["before_hashes"][name]
    after_hashes = scene["refresh_state"].store_digests(str(scene["data_dir"]))
    for name in history.UNCHANGED_PROTECTED_STORES:
        assert after_hashes[name] == scene["before_hashes"][name]
    assert json.loads(receipt.read_text(encoding="utf-8"))["status"] == history.EXEC_PARTIAL_WRITE


def test_ordinary_preview_and_run_never_execute_settlement(tmp_path, monkeypatch):
    """普通 preview 与 run 绝不执行生产结算（即使 RUNTIME_WRITES_ENABLED=True）。"""
    scene = _setup_exec_scene(tmp_path, monkeypatch)
    from utils import fetcher_500
    raw_bytes = (scene["evidence_dir"] / "wanchang-2026-10-28.raw.html").read_bytes()
    rows, _ = history._load_rows_with_meta(scene["evidence_dir"] / "wanchang-2026-10-28.rows.json")
    monkeypatch.setattr(fetcher_500, "fetch_finished_matches", lambda date=None: rows)
    monkeypatch.setattr(fetcher_500, "last_wanchang_raw_observation", lambda: {
        "request_started_at": "2026-10-29T09:59:59+08:00",
        "response_observed_at": "2026-10-29T10:00:00+08:00",
        "http_status": 200, "error_type": None,
        "final_url": "https://live.500.com/wanchang.php?e=2026-10-28",
        "redirect_count": 0,
        "response_sha256": _sha256_file(scene["evidence_dir"] / "wanchang-2026-10-28.raw.html"),
        "response_byte_count": len(raw_bytes),
    })
    monkeypatch.setattr(fetcher_500, "wanchang_raw_response_bytes", lambda: raw_bytes)
    monkeypatch.setattr(fetcher_500, "source_diagnostics", lambda: {"wanchang": {"status": "ok"}})

    run_ev = tmp_path / "run-ev"
    run_ev.mkdir()
    run_out = tmp_path / "run-out.json"
    code = cli.main([
        "run", "--data-dir", str(scene["data_dir"]),
        "--evidence-dir", str(run_ev),
        "--date", "2026-10-28", "--allow-network", "--max-requests", "1",
        "--match-id", scene["matches"][0]["id"], "--match-id", scene["matches"][1]["id"],
        "--output", str(run_out),
    ])
    assert code == 0
    assert scene["refresh_state"].store_digests(str(scene["data_dir"])) == scene["before_hashes"]


def test_execute_idempotent_already_identical_and_rejects_competing_event_and_parser_mismatch(tmp_path, monkeypatch):
    """验证 ALREADY_IDENTICAL 幂等短回路、COMPETING_PHYSICAL_EVENT_IDENTITY 与 PARSER_VERSION_MISMATCH 零写入拒绝。"""
    # 1. ALREADY_IDENTICAL：当三库已写入完全相同的比分/结算/评估行且新预览绑到当前代摘要时，执行零改写返回 ALREADY_IDENTICAL
    s_idem = _setup_exec_scene(tmp_path / "idem", monkeypatch)
    with s_idem["override_now"]:
        first_code = cli.main(_exec_cli_args(s_idem, receipt=tmp_path / "idem" / "r1.json"))
    assert first_code == 0

    owner = s_idem["refresh_state"].owner_record("sync-after-idem")
    gen_after = s_idem["refresh_state"].begin(str(s_idem["data_dir"]), owner=owner)
    s_idem["refresh_state"].complete(str(s_idem["data_dir"]), owner=owner, generation=gen_after, outcome="COMPLETED")
    hashes_after = s_idem["refresh_state"].store_digests(str(s_idem["data_dir"]))
    s_idem["hashes_file"].write_text(json.dumps(hashes_after), encoding="utf-8")
    prev_idem = copy.deepcopy(s_idem["preview"])
    prev_idem["preview"]["store_hashes"] = hashes_after
    prev_idem["preview"]["generation"] = gen_after
    prev_idem["preview_sha256"] = history.canonical_digest(prev_idem["preview"])
    s_idem["preview_path"].write_text(json.dumps(prev_idem), encoding="utf-8")
    s_idem["preview"] = prev_idem
    s_idem["generation"] = gen_after

    from datetime import datetime
    from utils.daily_loader import BEIJING_TZ, override_beijing_now
    out_idem = tmp_path / "idem" / "out2.json"
    receipt_idem = tmp_path / "idem" / "r2.json"
    with override_beijing_now(datetime(2026, 10, 29, 21, 0, tzinfo=BEIJING_TZ)):
        second_code = cli.main(_exec_cli_args(s_idem, receipt=receipt_idem, extra=["--output", str(out_idem)]))
    assert second_code == 0
    res_idem = json.loads(out_idem.read_text(encoding="utf-8"))
    assert res_idem["status"] == history.EXEC_ALREADY_IDENTICAL
    assert res_idem["execution_completed"] is True
    assert res_idem["already_identical_records"] == 2
    assert res_idem["canonical_scores_updated"] == 0
    assert res_idem["settlement_records_created"] == 0
    assert res_idem["evaluation_rows_created"] == 0
    assert s_idem["refresh_state"].store_digests(str(s_idem["data_dir"])) == hashes_after

    # 2. COMPETING_PHYSICAL_EVENT_IDENTITY：插入同日同队对的第二条 Canonical 赛事并同步快照后，目标级重校验拒绝
    s_comp = _setup_exec_scene(tmp_path / "comp", monkeypatch)
    dm_data = json.loads((s_comp["data_dir"] / "daily_matches.json").read_text(encoding="utf-8"))
    dup_match = copy.deepcopy(dm_data["matches"][0])
    dup_match["id"] = "500l-2026-10-29-3999"
    dm_data["matches"].append(dup_match)
    (s_comp["data_dir"] / "daily_matches.json").write_text(json.dumps(dm_data), encoding="utf-8")
    owner_c = s_comp["refresh_state"].owner_record("sync-comp")
    gen_c = s_comp["refresh_state"].begin(str(s_comp["data_dir"]), owner=owner_c)
    s_comp["refresh_state"].complete(str(s_comp["data_dir"]), owner=owner_c, generation=gen_c, outcome="COMPLETED")
    hashes_c = s_comp["refresh_state"].store_digests(str(s_comp["data_dir"]))
    s_comp["hashes_file"].write_text(json.dumps(hashes_c), encoding="utf-8")
    prev_c = copy.deepcopy(s_comp["preview"])
    prev_c["preview"]["store_hashes"] = hashes_c
    prev_c["preview"]["generation"] = gen_c
    prev_c["preview_sha256"] = history.canonical_digest(prev_c["preview"])
    s_comp["preview_path"].write_text(json.dumps(prev_c), encoding="utf-8")
    s_comp["preview"] = prev_c
    s_comp["generation"] = gen_c

    out_comp = tmp_path / "comp" / "out.json"
    assert cli.main(_exec_cli_args(s_comp, receipt=tmp_path / "comp" / "r.json", extra=["--output", str(out_comp)])) == cli.EXIT_PREVIEW_BLOCKED
    res_comp = json.loads(out_comp.read_text(encoding="utf-8"))
    assert res_comp["status"] == history.EXEC_REJECTED
    assert res_comp["reason"] == history.STATUS_COMPETING_EVENT
    assert s_comp["refresh_state"].store_digests(str(s_comp["data_dir"])) == hashes_c

    # 3. PARSER_VERSION_MISMATCH：旧解析版本预览必须被拦截且零写入
    s_pv = _setup_exec_scene(tmp_path / "pv", monkeypatch)
    res_pv = history.execute_historical_settlement(
        data_dir=s_pv["data_dir"],
        evidence_dir=s_pv["evidence_dir"],
        preview_path=s_pv["preview_path"],
        expected_preview_sha256=s_pv["preview"]["preview_sha256"],
        target_manifest_path=s_pv["target_manifest_path"],
        expected_target_manifest_sha256=s_pv["target_manifest_sha256"],
        expected_generation=s_pv["generation"],
        expected_store_hashes_path=s_pv["hashes_file"],
        expected_parser_version="wanchang-parser-1",
        confirm_production_write=True,
        code_sha=cli._code_sha(),
        repo_root=ROOT,
    )
    assert res_pv["status"] == history.EXEC_BLOCKED
    assert res_pv["reason"] == "PARSER_VERSION_MISMATCH"
    assert s_pv["refresh_state"].store_digests(str(s_pv["data_dir"])) == s_pv["before_hashes"]


