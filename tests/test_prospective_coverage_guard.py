# -*- coding: utf-8 -*-
"""Phase 6-C Workstream D: prospective market coverage guard regressions.

Mission-required scenarios beyond the Phase 6-B 13-scenario suite:

    ARRIVAL_ORDER_LIVE_FIRST          — live fixture before XML fixture
    ARRIVAL_ORDER_XML_FIRST           — XML fixture before live fixture
    PREDICTABLE_REPRESENTATION_VISIBILITY — duplicate evidence exposes the
                                        predictive-representation outcome
    SCHEDULE_EVIDENCE_LATER_UNIQUE    — verified NBA schedule evidence enriches
                                        a unique tracked record (guard not involved)
    SCHEDULE_EVIDENCE_LATER_PAIR      — an existing reversed-orientation pair
                                        fails closed on enrichment; no duplicate
                                        prediction capture is introduced

All records are synthetic; no production store is read or written; no network.
"""
import copy

from utils import scraper
from utils.nba_schedule import (
    PROVIDER_BALLDONTLIE_NBA_GAMES,
    apply_nba_schedule_time_enrichment,
)
from utils.daily_loader import BEIJING_TZ
from datetime import datetime


def xml_row(number="6401", date="2026-12-05", home="华盛顿奇才", away="奥兰多魔术",
            time="00:00", odds=None):
    return {
        "id": f"500j-{date}-{number}",
        "sport": "basketball",
        "league": "美国职业篮球联盟",
        "round": number,
        "date": date,
        "time": time,
        "kickoff_time_known": time not in ("", "00:00"),
        "status": "upcoming",
        "home": home,
        "away": away,
        "score": None,
        "odds": odds if odds is not None else {"home_win": 1.7, "away_win": 1.7,
                                               "total_line": 221.5, "over": 1.66, "under": 1.74},
        "jczq_no": number,
    }


def live_row(number="周六401", date="2026-12-05", home="奥兰多魔术", away="华盛顿奇才",
             time="08:00", odds=None):
    return {
        "id": f"500lq-{date}-{number}",
        "sport": "basketball",
        "league": "NBA",
        "round": "",
        "date": date,
        "time": time,
        "kickoff_time_known": time not in ("", "00:00"),
        "status": "upcoming",
        "home": home,
        "away": away,
        "score": None,
        "odds": odds if odds is not None else {"home_win": 1.65, "away_win": 1.75},
        "jczq_no": number,
    }


# ---------------------------------------------------------------------------
# 1. 到达顺序一：known-kickoff live 先于 XML 兜底候选（生产流水线的固定顺序）
# ---------------------------------------------------------------------------

def test_arrival_order_live_first_preserves_predictable_representation():
    live = live_row()
    xml = xml_row()
    diagnostics = {}
    admitted, rejected = scraper._admit_market_candidates([live, xml], [],
                                                          diagnostics=diagnostics)
    # live（开赛已知）先到先存活；XML 跨源重复候选被拒
    assert [a["id"] for a in admitted] == [live["id"]]
    assert rejected == 1
    assert admitted[0]["kickoff_time_known"] is True
    # 唯一合法可预测表示保留
    evidence = diagnostics["cross_source_duplicate_evidence"][0]
    assert evidence["counterpart_kickoff_time_known"] is True
    assert evidence["predictive_representation"] == "PRESERVED_BY_COUNTERPART"


# ---------------------------------------------------------------------------
# 2. 到达顺序二：unknown-kickoff XML 先于 live 候选
# ---------------------------------------------------------------------------

def test_arrival_order_xml_first_suppression_is_visible():
    xml = xml_row()
    live = live_row()
    diagnostics = {}
    admitted, rejected = scraper._admit_market_candidates([xml, live], [],
                                                          diagnostics=diagnostics)
    # 先到者存活（确定性，不选择「更强」记录）；live 候选被拒
    assert [a["id"] for a in admitted] == [xml["id"]]
    assert rejected == 1
    # 存活记录开赛未知：唯一合法可预测表示被守卫抑制——该结果必须可见，
    # 绝不静默（生产流水线固定 live 先于 XML，本顺序在实践中不可达；
    # 此测试钉住该情况一旦发生时的诚实结果）。
    assert admitted[0]["kickoff_time_known"] is False
    evidence = diagnostics["cross_source_duplicate_evidence"][0]
    assert evidence["rejected_candidate_id"] == live["id"]
    assert evidence["candidate_kickoff_time_known"] is True
    assert evidence["counterpart_kickoff_time_known"] is False
    assert evidence["predictive_representation"] == "SUPPRESSED_NO_KNOWN_KICKOFF_RECORD"
    # 守卫不归并、不删除、不改写既有记录
    assert live.get("market_tracked") is None
    assert xml["odds"]["home_win"] == 1.7  # 自带盘口原样保留，未与 live 互换


# ---------------------------------------------------------------------------
# 3. 既歧义对 + 后到赛程证据：只核验方向一致侧，反向侧 fail closed
#    （赛程证据绝不引入重复预测捕获）
# ---------------------------------------------------------------------------

def _observation(beijing_date="2026-12-05"):
    return {
        "provider": PROVIDER_BALLDONTLIE_NBA_GAMES,
        "provider_game_id": "2075631",
        "season": "2026",
        "league_uid": "balldontlie_nba",
        "game_status": "scheduled",
        "status_state": "scheduled",
        "postponed": False,
        "source_date": "2026-12-04",
        "home_team_identifier": "bdl:22",   # Orlando Magic
        "away_team_identifier": "bdl:30",   # Washington Wizards
        "home_team_name": "Orlando Magic",
        "away_team_name": "Washington Wizards",
        "home_tricode": "ORL",
        "away_tricode": "WAS",
        "scheduled_start_utc": "2026-12-05T00:00:00+00:00",
        "beijing_date": beijing_date,
        "beijing_time": "08:00",
        "time_parse_status": "VALID_UTC",
        "observed_at": "2026-12-04T12:00:00+08:00",
    }


def _now():
    return datetime(2026, 12, 4, 12, 0, tzinfo=BEIJING_TZ)


def test_schedule_evidence_later_enriches_unique_record_without_guard():
    """已跟踪唯一记录后续收到已核验赛程证据：时间补全路径不经过准入守卫，
    开赛从未知变为已知 → 该记录成为可预测（快照捕获资格成立）。"""
    unique = live_row(time="", odds={"home_win": 1.65, "away_win": 1.75})
    unique["kickoff_time_known"] = False
    before = copy.deepcopy(unique)
    result = apply_nba_schedule_time_enrichment([unique], [_observation()], now=_now())
    decision = result["decisions"][0]
    assert decision["bound"] is True
    assert unique["kickoff_time_known"] is True
    assert unique["time"] == "08:00"
    # 只更新时间与溯源；身份 / 盘口 / 状态不动
    assert unique["id"] == before["id"]
    assert unique["home"] == before["home"] and unique["away"] == before["away"]
    assert unique["odds"] == before["odds"]
    assert unique["status"] == "upcoming"
    prov = unique["kickoff_provenance"]
    assert prov["kickoff_verification_status"] == "SCHEDULE_PROVIDER_VERIFIED"
    assert prov["kickoff_source_event_id"] == "2075631"
    # 快照捕获资格（既有预测门禁）：upcoming + 开赛已知 + now < kickoff
    eligible = (unique["status"] == "upcoming"
                and unique["kickoff_time_known"] is True
                and _now() < datetime(2026, 12, 5, 8, 0, tzinfo=BEIJING_TZ))
    assert eligible is True


def test_schedule_evidence_later_on_ambiguous_pair_fails_closed_one_sided():
    """既有反向对 + 单侧方向一致观测：匹配侧获得已核验时间；反向侧
    HOME_AWAY_ORIENTATION_CONFLICT（绝不自动交换主客、绝不整体归并）。
    结果：对内可预测表示数量不变——赛程证据不引入重复预测捕获。"""
    live = live_row(time="08:00")           # 既有已知开赛表示
    xml_twin = xml_row()                    # 反向孪生（开赛未知）
    before_pair = copy.deepcopy([live, xml_twin])
    result = apply_nba_schedule_time_enrichment([live, xml_twin], [_observation()], now=_now())
    decisions = {d["match_id"]: d for d in result["decisions"]}
    # 匹配侧（与观测同向）：绑定确认（时间一致 → unchanged / 首次溯源）
    d_live = decisions[live["id"]]
    assert d_live["bound"] is True
    assert live["kickoff_time_known"] is True
    assert live["time"] == "08:00"
    # 反向侧：fail closed
    d_xml = decisions[xml_twin["id"]]
    assert d_xml["bound"] is False
    assert d_xml["reason"] == "HOME_AWAY_ORIENTATION_CONFLICT"
    assert xml_twin["kickoff_time_known"] is False
    assert "kickoff_provenance" not in xml_twin or xml_twin["kickoff_provenance"] is None
    # 可预测表示数量不变：仍是 1（500lq 侧），孪生没有借赛程证据变成第二条可预测记录
    pair_eligible = [m for m in (live, xml_twin)
                     if m["status"] == "upcoming" and m["kickoff_time_known"] is True]
    assert len(pair_eligible) == 1
    assert pair_eligible[0]["id"] == live["id"]
    # 身份 / 盘口 / 编号全程未被改写
    assert xml_twin["jczq_no"] == "6401"
    assert xml_twin["home"] == "华盛顿奇才" and xml_twin["away"] == "奥兰多魔术"
    assert live["odds"]["home_win"] == 1.65
