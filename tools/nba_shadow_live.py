"""前瞻影子采集的只读网络层（tools 侧，默认关闭）。

为什么放在 ``tools/`` 而不是 ``research/``
------------------------------------------
``research/`` 有一条长期不变量：**不导入任何 HTTP 客户端**（由
``tests/test_research_splits_isolation.py::test_research_sources_do_not_import_http_clients``
守护）。网络访问因此集中在本模块，研究层只消费它返回的纯数据。

安全边界
--------
- 只调用**只读**端点：赛程列表与单场比分。
- 默认拒绝网络；必须同时满足：
  ``DSL_SHADOW_LIVE_CAPTURE=1`` 环境变量 **且** 调用方显式传入 ``authorize=True``。
- ``allow_redirects=False``、不自动重试、失败即返回原因，不静默降级。
- 绝不调用会写生产存储的刷新/结算流程。
"""
from __future__ import annotations

import os
from datetime import datetime, timezone

import config  # noqa: F401 - 载入 .DSL_BDL_API_KEY
from utils.nba_schedule import (
    BALLDONTLIE_GAMES_URL,
    PROVIDER_BALLDONTLIE_NBA_GAMES,
    fetch_nba_schedule_observations,
)

LIVE_FLAG_ENV = "DSL_SHADOW_LIVE_CAPTURE"

STATUS_DISABLED = "DISABLED_NOT_AUTHORIZED"
STATUS_ACTIVE = "ACTIVE"
STATUS_BLOCKED = "BLOCKED"


def live_capture_enabled() -> bool:
    return os.environ.get(LIVE_FLAG_ENV, "").strip() == "1"


def authorization_state(*, authorize: bool) -> dict:
    env_on = live_capture_enabled()
    return {
        "env_flag": LIVE_FLAG_ENV,
        "env_flag_set": env_on,
        "cli_authorized": bool(authorize),
        "live_capture_status": STATUS_ACTIVE if (env_on and authorize) else STATUS_DISABLED,
    }


def _api_key() -> str | None:
    return os.environ.get("DSL_BDL_API_KEY")


def fetch_schedule(*, dates: list[str] | None = None, authorize: bool,
                   timeout: float = 15.0, max_requests: int = 6) -> dict:
    """只读获取赛程观测。未授权时返回 ``DISABLED_NOT_AUTHORIZED``，绝不发请求。"""
    state = authorization_state(authorize=authorize)
    if state["live_capture_status"] != STATUS_ACTIVE:
        return {"status": STATUS_DISABLED, "authorization": state, "observations": [],
                "diagnostics": {}, "network_requests": 0}
    key = _api_key()
    if not key:
        return {"status": STATUS_BLOCKED, "reason": "MISSING_DSL_BDL_API_KEY",
                "authorization": state, "observations": [], "diagnostics": {},
                "network_requests": 0}
    observations, diagnostics = fetch_nba_schedule_observations(
        dates or [],
        timeout=timeout,
        now=datetime.now(timezone.utc),
        allow_network=True,
        provider=PROVIDER_BALLDONTLIE_NBA_GAMES,
        api_key=key,
        max_requests=max_requests,
    )
    return {
        "status": STATUS_ACTIVE,
        "authorization": state,
        "provider": PROVIDER_BALLDONTLIE_NBA_GAMES,
        "observations": observations,
        "diagnostics": diagnostics,
        "network_requests": diagnostics.get("network_requests_made", 0),
    }


def fetch_result(*, provider_game_id: str, authorize: bool, timeout: float = 15.0) -> dict:
    """只读获取单场比分（``GET /v1/games/{id}``，与既有赛果工作流同一端点）。"""
    state = authorization_state(authorize=authorize)
    if state["live_capture_status"] != STATUS_ACTIVE:
        return {"status": STATUS_DISABLED, "authorization": state, "game": None,
                "network_requests": 0}
    key = _api_key()
    if not key:
        return {"status": STATUS_BLOCKED, "reason": "MISSING_DSL_BDL_API_KEY",
                "authorization": state, "game": None, "network_requests": 0}
    import requests

    url = f"{BALLDONTLIE_GAMES_URL}/{provider_game_id}"
    try:
        response = requests.get(url, headers={"Authorization": key}, timeout=timeout,
                                allow_redirects=False)
    except requests.RequestException as exc:  # noqa: BLE001
        return {"status": STATUS_BLOCKED, "reason": f"TRANSPORT_ERROR:{type(exc).__name__}",
                "authorization": state, "game": None, "network_requests": 1}
    if response.status_code != 200:
        return {"status": STATUS_BLOCKED, "reason": f"HTTP_{response.status_code}",
                "authorization": state, "game": None, "network_requests": 1}
    try:
        payload = response.json()
    except ValueError:
        return {"status": STATUS_BLOCKED, "reason": "MALFORMED_PAYLOAD",
                "authorization": state, "game": None, "network_requests": 1}
    game = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(game, dict):
        return {"status": STATUS_BLOCKED, "reason": "MALFORMED_PAYLOAD",
                "authorization": state, "game": None, "network_requests": 1}
    return {
        "status": STATUS_ACTIVE,
        "authorization": state,
        "game": {
            "provider_game_id": str(game.get("id")),
            "status_state": game.get("status_state"),
            "postponed": game.get("postponed"),
            "home_final_score": game.get("home_team_score"),
            "away_final_score": game.get("visitor_team_score"),
            "result_source": "BALLDONTLIE_SINGLE_GAME",
        },
        "network_requests": 1,
    }
