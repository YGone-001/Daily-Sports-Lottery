# -*- coding: utf-8 -*-
"""NBA historical pagination resumability regressions (Workstream D, mocked).

Covers:
    NBA_CURSOR_RESUME / NBA_PAGINATION_EVIDENCE_CHAIN /
    NBA_REQUEST_FAILURE_CHECKPOINT / NBA_NO_AUTOMATIC_RETRY /
    NBA_REQUEST_BUDGET_ENFORCED / NBA_TIME_BUDGET_ENFORCED /
    COMPLETE_PARTITION_REQUIRES_CURSOR_EXHAUSTION /
    DUPLICATE_PROVIDER_GAME_IDS_HANDLED / CONFLICTING_PAGE_EVIDENCE_REJECTED

All provider responses are deterministic mocks; no network, no credentials,
no production stores. Pacing is made deterministic via monkeypatched clock.
"""
from __future__ import annotations

import pytest

import utils.nba_schedule as ns
import utils.nba_history as nh


PLAN = {
    "plan_sha256": "plan-digest-0001",
    "season": 2025,
    "historical_cutoff": "2026-11-29T12:00:00+00:00",
    "per_page": 2,
    "max_requests": 10,
    "max_elapsed_seconds": 300.0,
    "partitions": [
        {"partition_id": "ALL_NON_PRESEASON_TYPES", "season_type": None,
         "url": "https://api.balldontlie.io/v1/games?seasons[]=2025&per_page=2"},
    ],
}


def _game(gid: int, home: int = 14, away: int = 30) -> dict:
    return {"id": gid, "date": "2025-10-21", "datetime": "2025-10-21T23:30:00.000Z",
            "status": "Final", "home_team": {"id": home, "name": "a"},
            "visitor_team": {"id": away, "name": "b"}, "home_team_score": 1,
            "visitor_team_score": 2, "period": 4, "postseason": False,
            "season": 2025, "ist_stage": None}


def _payload(data, next_cursor):
    return {"data": data, "meta": {"next_cursor": next_cursor}}


class FakeResponse:
    def __init__(self, payload=None, status_code=200, headers=None, exc=None):
        self._payload = payload
        self.status_code = status_code
        self.headers = headers or {}
        self._exc = exc

    def json(self):
        if self._exc is not None:
            raise self._exc
        return self._payload


@pytest.fixture()
def deterministic(monkeypatch):
    calls = []
    clock = [1000.0]
    monkeypatch.setattr(ns.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(ns.time, "sleep",
                        lambda s: clock.__setitem__(0, clock[0] + max(0.0, s)))
    monkeypatch.setattr(ns, "_LAST_BDL_REQUEST_MONO", None)
    monkeypatch.setattr(ns, "_BDL_RETRY_NOT_BEFORE", 0.0)

    def _install(responses):
        call_records = []

        def fake_get(url, headers=None, timeout=None, allow_redirects=None):
            assert allow_redirects is False, "NBA history requests must pass allow_redirects=False"
            calls.append(url)
            call_records.append({"url": url, "allow_redirects": allow_redirects})
            item = responses.pop(0) if responses else FakeResponse(
                payload=_payload([], None))
            if isinstance(item, FakeResponse) and item._exc is not None:
                raise item._exc
            return item
        monkeypatch.setattr(nh.requests, "get", fake_get)
        return call_records

    def pacing_on():
        clock[0] = 1000.0

    return {"install": _install, "pacing_on": pacing_on, "calls": calls,
            "clock": clock}


def _first_run(deterministic, monkeypatch):
    """3 页主分区：cursor 11 → 22 → 耗尽（None）。"""
    deterministic["pacing_on"]()
    deterministic["install"]([
        FakeResponse(payload=_payload([_game(1), _game(2)], 11)),
        FakeResponse(payload=_payload([_game(3), _game(4)], 22)),
        FakeResponse(payload=_payload([_game(5)], None)),
    ])
    part = PLAN["partitions"][0]
    run = nh._paginate_games(part["url"], api_key="k", timeout=5,
                             max_requests=10, deadline=__import__("time").monotonic() + 300)
    assert run["complete"] is True and run["failure"] is None
    checkpoint = nh.build_partition_checkpoint(
        {**run, "partition_id": part["partition_id"], "conflicting_game_ids": sorted(run["conflicts"]),
         "duplicates_deduplicated": run["duplicates"]},
        plan=PLAN, partition=part)
    return run, checkpoint


def test_valid_checkpoint_resumes_and_does_not_refetch(deterministic, monkeypatch):
    """NBA_CURSOR_RESUME + NBA_PAGINATION_EVIDENCE_CHAIN:
    校验通过的检查点从 next_cursor 续取，绝不重取已留存页。"""
    # 首轮只取两页即失败（模拟连接中断）：cursor 停在 22
    deterministic["pacing_on"]()
    deterministic["install"]([
        FakeResponse(payload=_payload([_game(1), _game(2)], 11)),
        FakeResponse(payload=_payload([_game(3), _game(4)], 22)),
        FakeResponse(status_code=0, exc=__import__("requests").exceptions.ConnectionError("boom")),
    ])
    part = PLAN["partitions"][0]
    run1 = nh._paginate_games(part["url"], api_key="k", timeout=5,
                              max_requests=10,
                              deadline=__import__("time").monotonic() + 300,
                              no_auto_retry=True)
    assert run1["failure"] == "CONNECTION_ERROR" and run1["complete"] is False
    assert run1["next_cursor_remaining"] == 22
    checkpoint = nh.build_partition_checkpoint(
        {**run1, "partition_id": part["partition_id"],
         "conflicting_game_ids": [], "duplicates_deduplicated": 0},
        plan=PLAN, partition=part)
    ok, reasons = nh.verify_partition_checkpoint(checkpoint, plan=PLAN, partition=part)
    assert ok is True and reasons == []

    # 续传：只请求 cursor=22 之后的页；calls 不含无 cursor 首页
    deterministic["calls"].clear()
    deterministic["install"]([
        FakeResponse(payload=_payload([_game(5)], None)),
    ])
    run2 = nh.fetch_history_window(PLAN, allow_network=True, api_key="k",
                                   resume=checkpoint, no_auto_retry=True,
                                   timeout=5)
    assert run2["status"] == "ok"
    part_result = run2["partitions"][0]
    assert part_result["complete"] is True
    assert part_result["resumed_from_checkpoint"] is True
    assert part_result["unique_games_observed"] == 5
    # 关键断言：本次运行的请求 URL 只包含 cursor=22（页 0/1 未被重取）
    resumed_urls = [u for u in deterministic["calls"]]
    assert len(resumed_urls) == 1 and "cursor=22" in resumed_urls[0]


def test_cursor_chain_and_digest_tampering_rejected(deterministic, monkeypatch):
    """CONFLICTING_PAGE_EVIDENCE_REJECTED + 链完整性：摘要被改 / 游标链断裂 → 拒绝。"""
    run, checkpoint = _first_run(deterministic, monkeypatch)
    # 篡改留存页载荷
    tampered = json.loads(json.dumps(checkpoint))
    tampered["previous_pages"][0]["payload"]["data"][0]["home_team_score"] = 99
    ok, reasons = nh.verify_partition_checkpoint(tampered, plan=PLAN,
                                                 partition=PLAN["partitions"][0])
    assert ok is False and any("PAGE_PAYLOAD_DIGEST_MISMATCH" in r for r in reasons)
    # 游标链断裂
    broken = json.loads(json.dumps(checkpoint))
    broken["previous_request_cursors"][1] = 999
    ok2, reasons2 = nh.verify_partition_checkpoint(broken, plan=PLAN,
                                                   partition=PLAN["partitions"][0])
    assert ok2 is False and any("CURSOR_CHAIN_BROKEN" in r for r in reasons2)
    # 计划摘要不匹配（不同窗口/查询）
    other_plan = dict(PLAN, plan_sha256="other-plan")
    ok3, reasons3 = nh.verify_partition_checkpoint(checkpoint, plan=other_plan,
                                                   partition=PLAN["partitions"][0])
    assert ok3 is False and any("ORIGINAL_PLAN_SHA256_MISMATCH" in r for r in reasons3)
    # 裸游标不是检查点
    naked = {"next_cursor_remaining": run["next_cursor_remaining"]}
    ok4, reasons4 = nh.verify_partition_checkpoint(naked, plan=PLAN,
                                                   partition=PLAN["partitions"][0])
    assert ok4 is False


def test_duplicate_game_ids_handled_across_resume(deterministic, monkeypatch):
    """DUPLICATE_PROVIDER_GAME_IDS_HANDLED：同 id 相同记录 → 去重计数；
    同 id 不同内容 → 冲突拒绝。"""
    deterministic["pacing_on"]()
    deterministic["install"]([
        FakeResponse(payload=_payload([_game(1)], 11)),
        FakeResponse(payload=_payload([_game(1), _game(2)], None)),  # game 1 重复（相同）
    ])
    part = PLAN["partitions"][0]
    run = nh._paginate_games(part["url"], api_key="k", timeout=5,
                             max_requests=10, deadline=deterministic["clock"][0] + 300)
    assert run["complete"] is True and run["duplicates"] >= 1 and not run["conflicts"]
    # 冲突：同 id 不同内容（同一次运行内出现）
    conflicting = dict(_game(1), home_team_score=77)
    deterministic["install"]([
        FakeResponse(payload=_payload([_game(1)], 33)),
        FakeResponse(payload=_payload([conflicting], None)),
    ])
    run2 = nh._paginate_games(part["url"], api_key="k", timeout=5,
                              max_requests=10, deadline=deterministic["clock"][0] + 300)
    assert run2["failure"] == "CONFLICTING_PROVIDER_GAME_ID" and run2["conflicts"]


def test_http_429_no_automatic_retry(deterministic, monkeypatch):
    """NBA_NO_AUTOMATIC_RETRY：429 → 立即终止（1 次尝试），Retry-After 留存。"""
    deterministic["pacing_on"]()
    deterministic["install"]([
        FakeResponse(status_code=429, headers={"Retry-After": "7"}),
    ])
    part = PLAN["partitions"][0]
    run = nh._paginate_games(part["url"], api_key="k", timeout=5,
                             max_requests=10, deadline=__import__("time").monotonic() + 300,
                             no_auto_retry=True)
    assert run["failure"] == "HTTP_429_RATE_LIMITED"
    assert run["attempts"] == 1
    assert run["retry_after_seconds"] is not None


def test_request_budget_and_time_budget_enforced(deterministic, monkeypatch):
    """NBA_REQUEST_BUDGET_ENFORCED + NBA_TIME_BUDGET_ENFORCED。"""
    deterministic["pacing_on"]()
    deterministic["install"]([
        FakeResponse(payload=_payload([_game(i) for i in range(10, 20)], 100 + i))
        for i in range(5)
    ])
    part = PLAN["partitions"][0]
    run = nh._paginate_games(part["url"], api_key="k", timeout=5,
                             max_requests=2, deadline=deterministic["clock"][0] + 300,
                             no_auto_retry=True)
    assert run["attempts"] == 2 and run["failure"] == "REQUEST_BUDGET_EXHAUSTED"
    # 时间预算：deadline 已过 → TIME_BUDGET_EXHAUSTED
    deterministic["install"]([FakeResponse(payload=_payload([_game(1)], 11))])
    run2 = nh._paginate_games(part["url"], api_key="k", timeout=5,
                              max_requests=10, deadline=deterministic["clock"][0] - 1,
                              no_auto_retry=True)
    assert run2["failure"] == "TIME_BUDGET_EXHAUSTED"


def test_complete_partition_requires_cursor_exhaustion(deterministic, monkeypatch):
    """COMPLETE_PARTITION_REQUIRES_CURSOR_EXHAUSTED：预算尽而游标未尽 → 不完整。"""
    deterministic["pacing_on"]()
    deterministic["install"]([
        FakeResponse(payload=_payload([_game(1)], 11)),
    ])
    part = PLAN["partitions"][0]
    run = nh._paginate_games(part["url"], api_key="k", timeout=5,
                             max_requests=1, deadline=__import__("time").monotonic() + 300,
                             no_auto_retry=True)
    assert run["complete"] is False and run["next_cursor_remaining"] == 11


def test_failure_preserves_checkpoint_for_later_resume(deterministic, monkeypatch):
    """NBA_REQUEST_FAILURE_CHECKPOINT：失败后留存检查点仍可校验并续传。"""
    deterministic["pacing_on"]()
    deterministic["install"]([
        FakeResponse(payload=_payload([_game(1), _game(2)], 11)),
        FakeResponse(status_code=0, exc=__import__("requests").exceptions.ReadTimeout("t")),
    ])
    part = PLAN["partitions"][0]
    run1 = nh._paginate_games(part["url"], api_key="k", timeout=5,
                              max_requests=10, deadline=__import__("time").monotonic() + 300,
                              no_auto_retry=True)
    assert run1["failure"] == "READ_TIMEOUT"
    checkpoint = nh.build_partition_checkpoint(
        {**run1, "partition_id": part["partition_id"], "conflicting_game_ids": [],
         "duplicates_deduplicated": 0}, plan=PLAN, partition=part)
    ok, _ = nh.verify_partition_checkpoint(checkpoint, plan=PLAN, partition=part)
    assert ok is True
    # 稍后从检查点续传成功
    deterministic["calls"].clear()
    deterministic["install"]([FakeResponse(payload=_payload([_game(3)], None))])
    run2 = nh.fetch_history_window(PLAN, allow_network=True, api_key="k",
                                   resume=checkpoint, no_auto_retry=True, timeout=5)
    assert run2["partitions"][0]["complete"] is True
    assert run2["network_requests_made"] == 1


import json  # noqa: E402


def test_dataset_certification_requires_complete_partitions(deterministic, monkeypatch):
    """NBA_DATASET_CERTIFICATION：分区未耗尽 → 认证 UNRESOLVED 且理由精确。"""
    deterministic["pacing_on"]()
    deterministic["install"]([
        FakeResponse(payload=_payload([_game(1)], 11)),
        FakeResponse(status_code=0, exc=__import__("requests").exceptions.ConnectionError("x")),
    ])
    part = PLAN["partitions"][0]
    plan = dict(PLAN, historical_cutoff="2026-06-30T00:00:00+00:00",
                historical_cutoff_utc="2026-06-30T00:00:00+00:00")
    fetched = nh.fetch_history_window(plan, allow_network=True, api_key="k",
                                      no_auto_retry=True, timeout=5)
    assert fetched["status"] == "unavailable"
    cert = nh.certify_history_window(plan, fetched)
    assert cert.get("CURRENT_SEASON_WINDOW_COMPLETE") in ("UNRESOLVED", None) or \
        "PARTITION_INCOMPLETE" in json.dumps(cert.get("reasons") or [])
    assert any("PARTITION_INCOMPLETE" in str(r) for r in (cert.get("reasons") or []))


@pytest.mark.parametrize("no_auto_retry", [True, False])
def test_paginate_passes_allow_redirects_false_both_paths(deterministic, no_auto_retry):
    """Both no-retry and bounded-retry paths must explicitly pass allow_redirects=False."""
    deterministic["pacing_on"]()
    records = deterministic["install"]([
        FakeResponse(payload=_payload([_game(1)], 11)),
        FakeResponse(payload=_payload([_game(2)], None)),
    ])
    part = PLAN["partitions"][0]
    run = nh._paginate_games(
        part["url"], api_key="k", timeout=5, max_requests=10,
        deadline=deterministic["clock"][0] + 300, no_auto_retry=no_auto_retry,
    )
    assert run["complete"] is True
    assert len(records) == 2
    assert all(r["allow_redirects"] is False for r in records)
    assert run["attempts"] == len(deterministic["calls"]) == 2


@pytest.mark.parametrize("status_code", [301, 302])
@pytest.mark.parametrize("no_auto_retry", [True, False])
def test_redirect_301_302_blocked_single_attempt_and_sanitized(
    deterministic, status_code, no_auto_retry
):
    """HTTP 301/302 is never followed or retried, preserves status, sanitizes Location,
    and counts the physical request exactly once."""
    deterministic["pacing_on"]()
    secret_redirect = "https://evil.example.invalid/redirect?api_key=LEAKED_KEY_999"
    records = deterministic["install"]([
        FakeResponse(
            status_code=status_code,
            headers={"Location": secret_redirect},
        ),
        FakeResponse(payload=_payload([_game(99)], None)),
    ])
    part = PLAN["partitions"][0]
    run = nh._paginate_games(
        part["url"], api_key="SECRET_BDL_KEY", timeout=5, max_requests=10,
        deadline=deterministic["clock"][0] + 300, no_auto_retry=no_auto_retry,
    )
    assert run["complete"] is False
    assert run["last_http_status"] == status_code
    assert run["failure"] == f"HTTP_{status_code}_REDIRECT_BLOCKED"
    assert run["attempts"] == 1
    assert len(deterministic["calls"]) == 1
    assert len(records) == 1 and records[0]["allow_redirects"] is False
    serialized = json.dumps({k: v for k, v in run.items() if k != "received_at"}, default=str)
    assert "evil.example.invalid" not in serialized
    assert "LEAKED_KEY_999" not in serialized
    assert "SECRET_BDL_KEY" not in serialized


def test_redirect_preserves_verified_checkpoint_and_next_cursor(deterministic, monkeypatch):
    """Redirect failure during resume keeps verified checkpoint & next_cursor_remaining intact."""
    deterministic["pacing_on"]()
    deterministic["install"]([
        FakeResponse(payload=_payload([_game(1), _game(2)], 11)),
        FakeResponse(payload=_payload([_game(3), _game(4)], 22)),
        FakeResponse(status_code=0, exc=__import__("requests").exceptions.ConnectionError("net")),
    ])
    part = PLAN["partitions"][0]
    run1 = nh._paginate_games(
        part["url"], api_key="k", timeout=5, max_requests=10,
        deadline=deterministic["clock"][0] + 300, no_auto_retry=True,
    )
    assert run1["attempts"] == 3 == len(deterministic["calls"])
    assert run1["next_cursor_remaining"] == 22
    checkpoint = nh.build_partition_checkpoint(
        {**run1, "partition_id": part["partition_id"], "conflicting_game_ids": [],
         "duplicates_deduplicated": 0},
        plan=PLAN, partition=part,
    )
    ok, reasons = nh.verify_partition_checkpoint(checkpoint, plan=PLAN, partition=part)
    assert ok is True and reasons == []

    # Resume encounters HTTP 302 redirect on cursor=22: only 1 physical request, cursor stays 22
    deterministic["calls"].clear()
    deterministic["install"]([
        FakeResponse(status_code=302, headers={"Location": "https://other.host/games?token=abc"}),
    ])
    run2 = nh.fetch_history_window(
        PLAN, allow_network=True, api_key="k",
        resume=checkpoint, no_auto_retry=True, timeout=5,
    )
    assert run2["status"] == "unavailable"
    assert run2["network_requests_made"] == 1
    assert len(deterministic["calls"]) == 1 and "cursor=22" in deterministic["calls"][0]
    p0 = run2["partitions"][0]
    assert p0["complete"] is False
    assert p0["last_http_status"] == 302
    assert p0["failure"] == "HTTP_302_REDIRECT_BLOCKED"
    assert p0["next_cursor_remaining"] == 22
    assert p0["attempts"] == 1
    assert len(p0["pages"]) == 2
    assert "other.host" not in json.dumps(run2)
    # Original checkpoint remains valid and resumable afterward
    ok_after, reasons_after = nh.verify_partition_checkpoint(checkpoint, plan=PLAN, partition=part)
    assert ok_after is True and reasons_after == []
    deterministic["calls"].clear()
    deterministic["install"]([FakeResponse(payload=_payload([_game(5)], None))])
    run3 = nh.fetch_history_window(
        PLAN, allow_network=True, api_key="k",
        resume=checkpoint, no_auto_retry=True, timeout=5,
    )
    assert run3["status"] == "ok"
    assert run3["partitions"][0]["complete"] is True
    assert run3["partitions"][0]["unique_games_observed"] == 5
    assert run3["network_requests_made"] == len(deterministic["calls"]) == 1


def test_failed_connection_still_counts_as_physical_attempt(deterministic):
    """Physical HTTP attempt is counted once even when connection raises an exception."""
    deterministic["pacing_on"]()
    deterministic["install"]([
        FakeResponse(status_code=0, exc=__import__("requests").exceptions.ConnectTimeout("timeout")),
    ])
    part = PLAN["partitions"][0]
    run = nh._paginate_games(
        part["url"], api_key="k", timeout=5, max_requests=10,
        deadline=deterministic["clock"][0] + 300, no_auto_retry=True,
    )
    assert run["failure"] == "CONNECT_TIMEOUT"
    assert run["attempts"] == 1
    assert len(deterministic["calls"]) == 1
    assert run["last_http_status"] is None


@pytest.mark.parametrize("status_code", [301, 302])
def test_fetch_historical_games_blocks_redirects_without_retry(deterministic, status_code):
    """Public fetch_historical_games path passes allow_redirects=False and stops on 3xx."""
    deterministic["pacing_on"]()
    records = deterministic["install"]([
        FakeResponse(
            status_code=status_code,
            headers={"Location": "https://redirect.invalid/?token=SECRET_Q"},
        ),
        FakeResponse(payload=_payload([_game(1)], None)),
    ])
    games, diag = nh.fetch_historical_games(
        seasons=[2026], allow_network=True, api_key="SECRET_BDL_KEY",
        max_elapsed_seconds=10000,
    )
    assert games == []
    assert diag["pagination_complete"] is False
    assert diag["last_http_status"] == status_code
    assert diag["pagination_failure_reason"] == f"HTTP_{status_code}_REDIRECT_BLOCKED"
    assert diag["network_requests_made"] == 1
    assert len(deterministic["calls"]) == 1
    assert records[0]["allow_redirects"] is False
    dumped = json.dumps(diag)
    assert "redirect.invalid" not in dumped
    assert "SECRET_Q" not in dumped
    assert "SECRET_BDL_KEY" not in dumped
