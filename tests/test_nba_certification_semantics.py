"""认证语义回归测试：IST 空分区语义与截止后计数口径（Workstream H / I5）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from utils.nba_history import (
    IST_EVIDENCE_NON_EMPTY_WITH_CONFLICT,
    IST_EVIDENCE_PARTITION_FAILED,
    IST_EVIDENCE_PARTITION_NOT_EXHAUSTED,
    IST_EVIDENCE_PARTITION_NOT_REQUESTED,
    IST_EVIDENCE_POSITIVE_MATCH,
    IST_EVIDENCE_UNEXPECTED_EMPTY,
    IST_EVIDENCE_VACUOUS_EMPTY,
    PARTITION_IST_CROSSCHECK,
    PARTITION_STATUS_EXHAUSTED,
    PARTITION_STATUS_FAILED,
    PARTITION_STATUS_NOT_EXHAUSTED,
    PARTITION_STATUS_NOT_REQUESTED,
    PARTITION_ALL_NON_PRESEASON,
    REASON_IST_UNEXPECTED_EMPTY,
    WINDOW_UNRESOLVED,
    WINDOW_VERIFIED,
    certify_history_window,
)

CUTOFF = datetime(2026, 11, 14, 12, 0, tzinfo=timezone(timedelta(hours=8)))   # 2026-11-14T04:00Z
PLAN_SHA = "b" * 64


def _raw(gid, *, utc="2026-11-10T00:00:00.000Z", home_id=2, away_id=20, hs=110, aws=100,
         season=2026, state="final", ist_stage=None, postponed=False):
    return {
        "id": gid,
        "date": utc[:10],
        "season": season,
        "status": "Final" if state == "final" else "7:00 pm ET",
        "status_state": state,
        "period": 4 if state == "final" else 0,
        "time": "Final",
        "postseason": False,
        "postponed": postponed,
        "home_team_score": hs if state == "final" else 0,
        "visitor_team_score": aws if state == "final" else 0,
        "datetime": utc,
        "ist_stage": ist_stage,
        "home_team": {"id": home_id, "full_name": "Boston Celtics", "abbreviation": "BOS"},
        "visitor_team": {"id": away_id, "full_name": "New York Knicks", "abbreviation": "NYK"},
    }


def _page(games, *, next_cursor=None, received="2026-11-15T00:00:00+08:00"):
    meta = {"per_page": 100}
    if next_cursor is not None:
        meta["next_cursor"] = next_cursor
    return {"payload": {"data": games, "meta": meta}, "url": "https://example.invalid/games",
            "received_at": received, "page_index": 0, "row_count": len(games)}


def _plan(*, include_ist=True):
    partitions = [{"partition_id": PARTITION_ALL_NON_PRESEASON, "season_type": None}]
    if include_ist:
        partitions.append({"partition_id": PARTITION_IST_CROSSCHECK, "season_type": "ist"})
    return {
        "season": 2026,
        "season_label": "2026-27",
        "historical_cutoff": CUTOFF.isoformat(),
        "historical_cutoff_utc": CUTOFF.astimezone(timezone.utc).isoformat(),
        "plan_sha256": PLAN_SHA,
        "partitions": partitions,
    }


def _partition(partition_id, season_type, pages, *, complete=True, failure=None,
               next_cursor=None, conflicts=None):
    return {
        "partition_id": partition_id,
        "season_type": season_type,
        "complete": complete,
        "failure": failure,
        "pages": pages,
        "conflicting_game_ids": conflicts or [],
        "next_cursor_remaining": next_cursor,
    }


def _fetched(primary_pages, ist_partition):
    partitions = [_partition(PARTITION_ALL_NON_PRESEASON, None, primary_pages)]
    if ist_partition is not None:
        partitions.append(ist_partition)
    return {"plan_sha256": PLAN_SHA, "partitions": partitions, "errors": []}


GROUP_GAME = _raw(201, ist_stage="East Group A")


# ---------------------------------------------------------------------------
# 合法空分区
# ---------------------------------------------------------------------------

def test_legal_empty_ist_partition_is_vacuous_not_positive():
    cert = certify_history_window(
        _plan(),
        _fetched([_page([GROUP_GAME, _raw(202)])],
                 _partition(PARTITION_IST_CROSSCHECK, "ist", [_page([])])))
    assert cert["CURRENT_SEASON_WINDOW_COMPLETE"] == WINDOW_VERIFIED
    assert cert["ist_crosscheck_evidence_status"] == IST_EVIDENCE_VACUOUS_EMPTY
    assert cert["ist_crosscheck"]["vacuous_evidence"] is True
    assert cert["ist_crosscheck"]["empty_partition_reason"] == "WINDOW_CONTAINS_NO_IST_SEASON_TYPE_GAME"
    assert cert["coverage_evidence_basis"] == "CUP_GROUP_STAGE_STRUCTURE"
    assert cert["cup_group_stage_evidence"]["group_stage_games"] == 1
    assert cert["cup_group_stage_evidence"]["present"] is True
    # 空分区不产生失败原因
    assert REASON_IST_UNEXPECTED_EMPTY not in cert["reasons"]


def test_empty_ist_without_group_stage_has_no_coverage_basis():
    cert = certify_history_window(
        _plan(),
        _fetched([_page([_raw(202)])],
                 _partition(PARTITION_IST_CROSSCHECK, "ist", [_page([])])))
    assert cert["ist_crosscheck_evidence_status"] == IST_EVIDENCE_VACUOUS_EMPTY
    assert cert["coverage_evidence_basis"] == "NONE"


# ---------------------------------------------------------------------------
# 应出现却为空 -> fail closed
# ---------------------------------------------------------------------------

def test_unexpected_empty_ist_partition_fails_closed():
    championship = _raw(203, ist_stage="Championship")
    cert = certify_history_window(
        _plan(),
        _fetched([_page([GROUP_GAME, championship])],
                 _partition(PARTITION_IST_CROSSCHECK, "ist", [_page([])])))
    assert cert["CURRENT_SEASON_WINDOW_COMPLETE"] == WINDOW_UNRESOLVED
    assert cert["ist_crosscheck_evidence_status"] == IST_EVIDENCE_UNEXPECTED_EMPTY
    assert REASON_IST_UNEXPECTED_EMPTY in cert["reasons"]
    assert cert["coverage_evidence_basis"] == "CONFLICTING_EMPTY_PARTITION"
    assert cert["ist_crosscheck"]["primary_cup_championship_ids"] == ["203"]


# ---------------------------------------------------------------------------
# 非空分区
# ---------------------------------------------------------------------------

def test_non_empty_consistent_partition_is_positive_evidence():
    cert = certify_history_window(
        _plan(),
        _fetched([_page([GROUP_GAME])],
                 _partition(PARTITION_IST_CROSSCHECK, "ist", [_page([GROUP_GAME])])))
    assert cert["CURRENT_SEASON_WINDOW_COMPLETE"] == WINDOW_VERIFIED
    assert cert["ist_crosscheck_evidence_status"] == IST_EVIDENCE_POSITIVE_MATCH
    assert cert["coverage_evidence_basis"] == "IST_PARTITION_POSITIVE_MATCH"
    assert cert["ist_crosscheck"]["ist_observed_count"] == 1
    assert cert["ist_crosscheck"]["overlap_deduplicated"] == 1


def test_non_empty_conflicting_partition_is_not_positive():
    altered = dict(GROUP_GAME, home_team_score=99)
    cert = certify_history_window(
        _plan(),
        _fetched([_page([GROUP_GAME])],
                 _partition(PARTITION_IST_CROSSCHECK, "ist", [_page([altered])])))
    assert cert["CURRENT_SEASON_WINDOW_COMPLETE"] == WINDOW_UNRESOLVED
    assert cert["ist_crosscheck_evidence_status"] == IST_EVIDENCE_NON_EMPTY_WITH_CONFLICT
    assert "OVERLAPPING_CATEGORY_CONFLICT" in cert["reasons"]


# ---------------------------------------------------------------------------
# 未请求 / 失败 / 未耗尽
# ---------------------------------------------------------------------------

def test_partition_not_requested_is_distinguished():
    cert = certify_history_window(_plan(include_ist=False),
                                  _fetched([_page([_raw(202)])], None))
    assert cert["CURRENT_SEASON_WINDOW_COMPLETE"] == WINDOW_VERIFIED
    assert cert["ist_crosscheck_evidence_status"] == IST_EVIDENCE_PARTITION_NOT_REQUESTED
    assert cert["ist_crosscheck"] is None
    assert cert["partition_completion_status"][PARTITION_ALL_NON_PRESEASON]["completion_status"] \
        == PARTITION_STATUS_EXHAUSTED
    assert PARTITION_IST_CROSSCHECK not in cert["partition_completion_status"]


def test_partition_request_failed_is_not_an_empty_partition():
    cert = certify_history_window(
        _plan(),
        _fetched([_page([_raw(202)])],
                 _partition(PARTITION_IST_CROSSCHECK, "ist", [],
                            complete=False, failure="HTTP_429")))
    assert cert["CURRENT_SEASON_WINDOW_COMPLETE"] == WINDOW_UNRESOLVED
    assert cert["ist_crosscheck_evidence_status"] == IST_EVIDENCE_PARTITION_FAILED
    assert cert["coverage_evidence_basis"] == "PARTITION_REQUEST_FAILED"
    assert cert["partition_completion_status"][PARTITION_IST_CROSSCHECK]["completion_status"] \
        == PARTITION_STATUS_FAILED


def test_partition_not_exhausted_is_not_complete():
    cert = certify_history_window(
        _plan(),
        _fetched([_page([_raw(202)])],
                 _partition(PARTITION_IST_CROSSCHECK, "ist", [_page([GROUP_GAME])],
                            complete=False, next_cursor=777)))
    assert cert["CURRENT_SEASON_WINDOW_COMPLETE"] == WINDOW_UNRESOLVED
    assert cert["ist_crosscheck_evidence_status"] == IST_EVIDENCE_PARTITION_NOT_EXHAUSTED
    assert cert["partition_completion_status"][PARTITION_IST_CROSSCHECK]["completion_status"] \
        == PARTITION_STATUS_NOT_EXHAUSTED
    assert cert["partition_completion_status"][PARTITION_IST_CROSSCHECK]["next_cursor_remaining"] == 777


def test_primary_not_requested_status():
    fetched = {"plan_sha256": PLAN_SHA, "partitions": [
        _partition(PARTITION_IST_CROSSCHECK, "ist", [_page([])])]}
    cert = certify_history_window(_plan(), fetched)
    assert cert["partition_completion_status"][PARTITION_ALL_NON_PRESEASON]["completion_status"] \
        == PARTITION_STATUS_NOT_REQUESTED
    assert cert["CURRENT_SEASON_WINDOW_COMPLETE"] == WINDOW_UNRESOLVED


# ---------------------------------------------------------------------------
# 截止后计数口径
# ---------------------------------------------------------------------------

def test_post_cutoff_counters_separate_raw_final_and_non_final():
    before = _raw(301, utc="2026-11-13T00:00:00.000Z")
    after_final = _raw(302, utc="2026-11-15T00:00:00.000Z")
    after_scheduled = _raw(303, utc="2026-11-15T02:00:00.000Z", state="scheduled")
    cert = certify_history_window(
        _plan(include_ist=False),
        _fetched([_page([before, after_final, after_scheduled])], None))

    assert cert["post_cutoff_games_excluded"] == 2
    assert cert["post_cutoff_raw_records"] == 2
    assert cert["post_cutoff_final_games"] == 1
    assert cert["post_cutoff_non_final_records"] == 1
    assert cert["post_cutoff_raw_records"] == (cert["post_cutoff_final_games"]
                                              + cert["post_cutoff_non_final_records"])
    # 认证器按开赛时刻预过滤，装配阶段的计数器必然为 0——不是统计缺陷，是口径不同
    assert cert["dataset_excluded_post_cutoff_count"] == 0
    assert "pre-filters" in cert["post_cutoff_count_semantics"]["dataset_excluded_post_cutoff_count"]
    assert cert["regular_season_games"] == 1


def test_post_cutoff_final_game_never_enters_dataset():
    before = _raw(311, utc="2026-11-13T00:00:00.000Z")
    after_final = _raw(312, utc="2026-11-15T00:00:00.000Z")
    cert = certify_history_window(_plan(include_ist=False),
                                  _fetched([_page([before, after_final])], None))
    ids = {g["provider_game_id"] for g in cert["dataset"]["games"]}
    assert ids == {"311"}


# ---------------------------------------------------------------------------
# 既有结论不被改变（回归钉）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("ist_rows,expected", [
    ([], IST_EVIDENCE_VACUOUS_EMPTY),
    ([GROUP_GAME], IST_EVIDENCE_POSITIVE_MATCH),
])
def test_verdict_stable_for_group_stage_windows(ist_rows, expected):
    cert = certify_history_window(
        _plan(),
        _fetched([_page([GROUP_GAME])],
                 _partition(PARTITION_IST_CROSSCHECK, "ist", [_page(ist_rows)])))
    assert cert["CURRENT_SEASON_WINDOW_COMPLETE"] == WINDOW_VERIFIED
    assert cert["reasons"] == []
    assert cert["ist_crosscheck_evidence_status"] == expected
    assert cert["regular_season_games"] == 1
