"""自动化影子运营的只读网络层（tools 侧，默认关闭）。

为什么单独一层
--------------
``research/ops.py`` 只做状态与编排，不导入 HTTP 客户端。本模块实现
``fetch(dates=[...], authorize=bool)`` 端口，供运营周期调用。

与既有 ``tools/nba_shadow_live.py`` 的区别
------------------------------------------
1. 单次尝试，**不隐式重试**：429 只返回结果与 ``Retry-After``，由运营层的持久化
   预算与退避决定下一次何时可以再请求。
2. 明确区分 ``HTTP_429`` / ``HTTP_3XX_BLOCKED`` / ``AUTH_ERROR`` / ``HTTP_5XX`` /
   ``TRANSPORT_ERROR``，全部计入预算。
3. 归一化复用 ``utils.nba_schedule.parse_balldontlie_nba_games``，不重复实现解析。
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

import config  # noqa: F401 - 载入 .DSL_BDL_API_KEY
from utils.nba_schedule import (
    BALLDONTLIE_GAMES_URL,
    parse_balldontlie_nba_games,
)

LIVE_FLAG_ENV = "DSL_SHADOW_LIVE_CAPTURE"

STATUS_ACTIVE = "ACTIVE"
STATUS_DISABLED = "DISABLED_NOT_AUTHORIZED"
STATUS_BLOCKED = "BLOCKED"

OUTCOME_OK = "OK"
OUTCOME_429 = "HTTP_429"
OUTCOME_3XX = "HTTP_3XX_BLOCKED"
OUTCOME_4XX = "HTTP_4XX"
OUTCOME_5XX = "HTTP_5XX"
OUTCOME_AUTH = "AUTH_ERROR"
OUTCOME_TRANSPORT = "TRANSPORT_ERROR"
OUTCOME_MALFORMED = "MALFORMED_PAYLOAD"

#: 单个日期最多取几页。NBA 单日赛程远小于 100 场，正常只需 1 页。
MAX_PAGES_PER_DATE = 2
PER_PAGE = 100

#: 只采集与配额相关的响应头，用于 G3 授权证据；不保存任何请求头或凭据。
RATE_LIMIT_HEADERS = (
    "retry-after",
    "x-ratelimit-limit",
    "x-ratelimit-remaining",
    "x-ratelimit-reset",
    "ratelimit-limit",
    "ratelimit-remaining",
    "ratelimit-reset",
    "x-request-id",
)


def _rate_limit_headers(response) -> dict:
    headers = getattr(response, "headers", None) or {}
    captured = {}
    for name in RATE_LIMIT_HEADERS:
        try:
            value = headers.get(name)
        except AttributeError:
            value = None
        if value is not None:
            captured[name] = str(value)
    return captured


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


def _retry_after_seconds(value: Any) -> float | None:
    try:
        seconds = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if seconds < 0 or seconds != seconds:  # NaN 保护
        return None
    return min(seconds, 3600.0)


class LiveSchedulePort:
    """只读赛程端口。未授权时零请求，返回 ``DISABLED_NOT_AUTHORIZED``。"""

    def __init__(self, *, timeout: float = 15.0) -> None:
        self.timeout = timeout

    def fetch(self, *, dates: list[str] | None = None, authorize: bool) -> dict:
        state = authorization_state(authorize=authorize)
        if state["live_capture_status"] != STATUS_ACTIVE:
            return {"status": STATUS_DISABLED, "authorization": state,
                    "observations": [], "network_requests": 0, "outcome": None}
        key = os.environ.get("DSL_BDL_API_KEY")
        if not key:
            return {"status": STATUS_BLOCKED, "reason": "MISSING_DSL_BDL_API_KEY",
                    "authorization": state, "observations": [], "network_requests": 0,
                    "outcome": None}
        return self._fetch_dates(dates or [], key=key, authorization=state)

    def _fetch_dates(self, dates: list[str], *, key: str, authorization: dict) -> dict:
        import requests

        if not dates:
            # 不带日期过滤的 /v1/games 会从赛季最早一场开始翻页（实测返回 800k 段旧赛事
            # 且 datetime 为 null）。运营层必须显式给出日期窗口，否则直接拒绝。
            return {"status": STATUS_BLOCKED, "reason": "DATES_REQUIRED",
                    "authorization": authorization, "observations": [],
                    "network_requests": 0, "outcome": None}
        targets = list(dates)
        observations: list[dict] = []
        requests_made = 0
        errors: list[str] = []
        last_status_code: int | None = None
        outcome = OUTCOME_OK
        retry_after = None
        detail = None
        rate_limit_headers: dict = {}

        for _target in (targets[0],):
            cursor: str | None = None
            for _page in range(MAX_PAGES_PER_DATE):
                params: dict[str, Any] = {"per_page": PER_PAGE,
                                          "dates[]": targets}
                if cursor:
                    params["cursor"] = cursor
                try:
                    response = requests.get(
                        BALLDONTLIE_GAMES_URL,
                        headers={"Authorization": key},
                        params=params,
                        timeout=self.timeout,
                        allow_redirects=False,
                    )
                except requests.RequestException as exc:  # noqa: BLE001
                    requests_made += 1
                    outcome = OUTCOME_TRANSPORT
                    detail = f"{type(exc).__name__}:{target}"
                    errors.append(detail)
                    return self._result(observations, requests_made, outcome, None,
                                        errors, retry_after, detail, authorization)

                requests_made += 1
                last_status_code = response.status_code
                if not rate_limit_headers:
                    rate_limit_headers = _rate_limit_headers(response)
                if 300 <= response.status_code < 400:
                    return self._result(observations, requests_made, OUTCOME_3XX,
                                        last_status_code, ["HTTP_3XX_BLOCKED"], None,
                                        f"redirect_to={response.headers.get('Location')}",
                                        authorization, rate_limit_headers)
                if response.status_code in (401, 403):
                    return self._result(observations, requests_made, OUTCOME_AUTH,
                                        last_status_code, ["AUTH_REJECTED"], None, None,
                                        authorization, rate_limit_headers)
                if response.status_code == 429:
                    retry_after = _retry_after_seconds(
                        getattr(response, "headers", {}).get("Retry-After"))
                    return self._result(observations, requests_made, OUTCOME_429,
                                        last_status_code, ["RATE_LIMITED"], retry_after, None,
                                        authorization, rate_limit_headers)
                if response.status_code >= 500:
                    return self._result(observations, requests_made, OUTCOME_5XX,
                                        last_status_code, [f"HTTP_{response.status_code}"],
                                        None, None, authorization, rate_limit_headers)
                if response.status_code != 200:
                    return self._result(observations, requests_made, OUTCOME_4XX,
                                        last_status_code, [f"HTTP_{response.status_code}"],
                                        None, None, authorization, rate_limit_headers)

                try:
                    payload = response.json()
                except ValueError:
                    return self._result(observations, requests_made, OUTCOME_MALFORMED,
                                        last_status_code, ["MALFORMED_PAYLOAD"], None, None,
                                        authorization, rate_limit_headers)

                parsed, parse_errors = parse_balldontlie_nba_games(
                    payload, observed_at=datetime.now(timezone.utc))
                observations.extend(parsed)
                errors.extend(parse_errors)
                meta = payload.get("meta") if isinstance(payload, dict) else None
                cursor = meta.get("next_cursor") if isinstance(meta, dict) else None
                if not cursor:
                    break

        return self._result(observations, requests_made, outcome, last_status_code, errors,
                            retry_after, detail, authorization, rate_limit_headers)

    @staticmethod
    def _result(observations, requests_made, outcome, status_code, errors,
                retry_after, detail, authorization, rate_limit_headers=None) -> dict:
        return {
            "rate_limit_headers": dict(rate_limit_headers or {}),
            "status": STATUS_ACTIVE,
            "authorization": authorization,
            "observations": observations,
            "network_requests": requests_made,
            "outcome": outcome,
            "status_code": status_code,
            "retry_after_seconds": retry_after,
            "detail": detail,
            "parse_errors": errors,
        }
