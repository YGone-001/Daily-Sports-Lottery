"""Football historical result matching and preview (read-only).

Reuses the existing ``fetcher_500.fetch_finished_matches`` source adapter and the
existing immutable prediction/settlement/evaluation identity functions. It does
not write any protected store and does not create a second settlement engine.

The finished feed (``wanchang.php``) assigns row-position IDs, which are not
stable identities. Source rows are therefore matched to existing Canonical
records by the exact ``(sport, date, home, away)`` team key only; reversed or
ambiguous pairs are rejected rather than auto-swapped.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import config
from utils import evaluation_rows, refresh_state, settlements
from utils.atomic_json import atomic_write_json
from utils.basketball_identity_evidence import (
    team_relation,
    RELATION_EXACT,
    RELATION_NORMALIZED_EQUAL,
)
from utils.concurrency import RefreshBusyError, SidecarLockBusy, acquire_refresh_lock, acquire_sidecar_lock
from utils.daily_loader import get_beijing_now, get_match_datetime
from utils.evaluation_rows import evaluation_id_for
from utils.match_lifecycle import (
    MatchLifecycleConflict,
    is_finalized_match,
    resolve_match_update,
    valid_full_time_score,
)
from utils.prediction_snapshots import snapshot_id_for
from utils.settlements import is_valid_prematch, outcome_from_score, result_fingerprint, settlement_id_for

BEIJING = timezone(timedelta(hours=8), name="Asia/Shanghai")
PROVIDER = "500_com_wanchang"
WRITE_SCOPE = ("daily_matches.json", "settlements.json", "evaluation_rows.json")
UNCHANGED_PROTECTED_STORES = (
    "prediction_snapshots.json",
    "odds_snapshots.json",
    "team_strength.json",
    "calibrated.json",
)
STORE_NAMES = (
    "daily_matches.json",
    "prediction_snapshots.json",
    "odds_snapshots.json",
    "settlements.json",
    "evaluation_rows.json",
    "team_strength.json",
    "calibrated.json",
)

STATUS_ELIGIBLE = "ELIGIBLE"
STATUS_UNMATCHED = "SOURCE_ROW_UNMATCHED"
STATUS_AMBIGUOUS = "AMBIGUOUS_CANONICAL_MATCH"
STATUS_ORIENTATION = "ORIENTATION_CONFLICT"
STATUS_NOT_FINAL = "SOURCE_NOT_FINAL"
STATUS_INVALID_SCORE = "INVALID_FINAL_SCORE"
STATUS_ALREADY_SETTLED = "ALREADY_SETTLED"
STATUS_ALREADY_FINAL = "ALREADY_FINAL_UNSETTLED"
STATUS_NO_SNAPSHOT = "NO_VALID_PREGAME_SNAPSHOT"
STATUS_RESULT_CONFLICT = "RESULT_CONFLICT"
STATUS_DUPLICATE_SOURCE = "DUPLICATE_SOURCE_ROW"
STATUS_NOT_FOOTBALL = "NOT_FOOTBALL"
# Phase 6-B：目标集绑定与更严格的赛前证据校验
STATUS_OUT_OF_SCOPE = "OUT_OF_SCOPE_TARGET"
STATUS_KICKOFF_CONFLICT = "KICKOFF_EVIDENCE_CONFLICT"
STATUS_KICKOFF_UNAVAILABLE = "KICKOFF_EVIDENCE_UNAVAILABLE"
STATUS_COMPETITION_CONFLICT = "COMPETITION_LABEL_CONFLICT"
STATUS_SNAPSHOT_IDENTITY = "SNAPSHOT_IDENTITY_MISMATCH"
STATUS_NOT_STRICTLY_PREGAME = "PREDICTION_NOT_STRICTLY_BEFORE_KICKOFF"
STATUS_COMPETING_EVENT = "COMPETING_PHYSICAL_EVENT_IDENTITY"

# 执行期分类与状态常量
EXEC_CREATED = "CREATED"
EXEC_ALREADY_IDENTICAL = "ALREADY_IDENTICAL"
EXEC_REJECTED = "REJECTED"
EXEC_CONFLICT = "CONFLICT"
EXEC_BLOCKED = "BLOCKED"
EXEC_PARTIAL_WRITE = "PARTIAL_WRITE"

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

#: 完场解析器版本：解析逻辑变更时递增，便于证据溯源。
PARSER_VERSION = "wanchang-parser-2-pk-fulltime"
#: 显式目标集合的数量上限（与自动选择共用；不为提高上限而修改此值）。
MAX_TARGETS_LIMIT = 40


def canonical_digest(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _load(name: str, data_dir: Path) -> dict:
    path = Path(data_dir) / name
    if not path.is_file():
        return {}
    with path.open(encoding="utf-8-sig") as fh:
        value = json.load(fh)
    return value if isinstance(value, dict) else {}


def _sha256_bytes(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def store_hashes(data_dir: Path) -> dict:
    out = {}
    for name in STORE_NAMES:
        path = Path(data_dir) / name
        out[name] = _sha256_bytes(path.read_bytes()) if path.is_file() else None
    return out


def _snapshots_for(match_id: str, snapshots: dict) -> list[dict]:
    return [s for s in snapshots.values() if isinstance(s, dict) and s.get("match_id") == match_id]


def _valid_pregame_snapshots(match: dict, snapshots: dict) -> list[dict]:
    out = []
    for snap in _snapshots_for(match.get("id"), snapshots):
        if not snap.get("snapshot_id"):
            continue
        generated = snap.get("generated_at")
        snap_kickoff = snap.get("kickoff_at")
        if not isinstance(generated, str) or not generated:
            continue
        if not isinstance(snap_kickoff, str) or not snap_kickoff:
            continue
        if not is_valid_prematch(snap):
            continue
        out.append(snap)
    return out


def select_pending_targets(
    matches: list[dict],
    snapshots: dict,
    settlements: dict,
    *,
    max_targets: int | None = None,
    match_ids: list[str] | None = None,
) -> dict:
    """Select finished football records missing a valid score but having a pregame snapshot."""
    requested = {str(mid) for mid in (match_ids or [])}
    settled_match_ids = {s.get("match_id") for s in settlements.values() if isinstance(s, dict)}
    targets, rejected = [], []
    for match in matches:
        if not isinstance(match, dict) or match.get("sport") != "football":
            continue
        mid = str(match.get("id") or "")
        if requested and mid not in requested:
            continue
        if match.get("status") != "finished" or valid_full_time_score(match.get("score")):
            continue
        if mid in settled_match_ids:
            rejected.append({"match_id": mid, "reason": STATUS_ALREADY_SETTLED})
            continue
        snaps = _valid_pregame_snapshots(match, snapshots)
        if not snaps:
            rejected.append({"match_id": mid, "reason": STATUS_NO_SNAPSHOT})
            continue
        kickoff = get_match_datetime(match)
        targets.append({
            "match_id": mid,
            "date": match.get("date"),
            "league": match.get("league"),
            "home": match.get("home"),
            "away": match.get("away"),
            "kickoff_at": kickoff.isoformat() if kickoff else None,
            "snapshot_ids": [s.get("snapshot_id") for s in snaps],
            "current_status": match.get("status"),
            "current_score": match.get("score"),
        })
    targets.sort(key=lambda t: (t.get("date") or "", t.get("match_id") or ""))
    selected = targets if max_targets is None else targets[:max_targets]
    return {
        "status": "OK",
        "target_count": len(selected),
        "eligible_total": len(targets),
        "not_selected_eligible": max(0, len(targets) - len(selected)),
        "requested_dates": sorted({t["date"] for t in selected if t.get("date")}),
        "targets": selected,
        "rejected": rejected,
        "counts": {
            "finished_missing_score": len(targets) + len(rejected),
            "eligible": len(targets),
            "already_settled": sum(1 for r in rejected if r["reason"] == STATUS_ALREADY_SETTLED),
            "no_pregame_snapshot": sum(1 for r in rejected if r["reason"] == STATUS_NO_SNAPSHOT),
        },
    }


def _team_index(matches: list[dict]):
    exact = defaultdict(list)
    reverse = defaultdict(list)
    for match in matches:
        if not isinstance(match, dict) or match.get("sport") != "football":
            continue
        key = (match.get("date"), match.get("home"), match.get("away"))
        exact[key].append(match)
        reverse[(match.get("date"), match.get("away"), match.get("home"))].append(match)
    return exact, reverse


def competing_physical_event_ids(match: dict, matches: list[dict]) -> list[str]:
    """返回同一足球物理赛事（同日或同开赛时刻 + 同双方队名，无论主客顺序）的竞争 Canonical ID。"""
    mid = str(match.get("id") or "")
    m_date = str(match.get("date") or "").strip()
    m_teams = tuple(sorted([str(match.get("home") or "").strip(), str(match.get("away") or "").strip()]))
    m_kickoff = get_match_datetime(match)
    competing: list[str] = []
    for other in matches:
        if not isinstance(other, dict) or other.get("sport") != "football":
            continue
        other_id = str(other.get("id") or "")
        if other_id == mid:
            continue
        o_teams = tuple(sorted([str(other.get("home") or "").strip(), str(other.get("away") or "").strip()]))
        if o_teams != m_teams:
            continue
        if str(other.get("date") or "").strip() == m_date:
            competing.append(other_id)
            continue
        if m_kickoff is not None:
            o_kickoff = get_match_datetime(other)
            if o_kickoff is not None and o_kickoff == m_kickoff:
                competing.append(other_id)
    return sorted(set(competing))


def match_source_rows(
    source_rows: list[dict],
    matches: list[dict],
    snapshots: dict,
    settlements: dict,
    target_match_ids: set[str] | None = None,
) -> dict:
    """Match finished-feed rows to Canonical records and build settlement candidates.

    ``target_match_ids``（Phase 6-B）：授权目标集绑定。提供时，所有解析到目标集
    之外的 Canonical 记录一律 ``OUT_OF_SCOPE_TARGET`` 拒绝——不扩大、不改写授权
    范围。同时执行更严格的候选证据门：
    - 源行联赛标签与 Canonical 联赛必须一致（变体一律拒绝，不断言别名）；
    - 双方开赛时间必须可比且一致（任一侧未知 → ``KICKOFF_EVIDENCE_UNAVAILABLE``，
      不一致 → ``KICKOFF_EVIDENCE_CONFLICT``）；
    - 快照 sport / 主客队 / 联赛必须与 Canonical 一致
      （``SNAPSHOT_IDENTITY_MISMATCH``）；
    - ``prediction_generated_at < kickoff_at`` **严格**成立且两者均为带时区的
      可解析时间（缺失 / naive / 相等都不通过；
      ``PREDICTION_NOT_STRICTLY_BEFORE_KICKOFF``）。既有 ``is_valid_prematch``
      的宽松语义仅作兼容，不再单独作为预览依据。
    """
    exact, reverse = _team_index(matches)
    settled_snapshot_ids = {
        s.get("snapshot_id") for s in settlements.values() if isinstance(s, dict)
    }
    settled_match_ids = {
        s.get("match_id") for s in settlements.values() if isinstance(s, dict)
    }

    grouped: dict[tuple, list[dict]] = defaultdict(list)
    preliminary = []
    for row in source_rows:
        if not isinstance(row, dict):
            continue
        if row.get("sport") not in (None, "football"):
            preliminary.append({"source_row": row, "reason": STATUS_NOT_FOOTBALL})
            continue
        if row.get("status") != "finished":
            preliminary.append({"source_row": row, "reason": STATUS_NOT_FINAL})
            continue
        if not valid_full_time_score(row.get("score")):
            preliminary.append({"source_row": row, "reason": STATUS_INVALID_SCORE})
            continue
        grouped[(row.get("date"), row.get("home"), row.get("away"))].append(row)

    rejected = list(preliminary)
    candidates = []
    for key, rows in sorted(grouped.items(), key=lambda item: tuple(str(x) for x in item[0])):
        scores = {tuple(r["score"]["ft"][:2]) for r in rows}
        if len(scores) > 1:
            rejected.append({"source_rows": rows, "reason": STATUS_RESULT_CONFLICT})
            continue
        if len(rows) > 1:
            rejected.append({"source_rows": rows, "reason": STATUS_DUPLICATE_SOURCE})
            continue
        row = rows[0]
        exact_matches = exact.get(key, [])
        reverse_matches = reverse.get(key, [])
        if len(exact_matches) > 1:
            rejected.append({"source_row": row, "reason": STATUS_AMBIGUOUS,
                             "canonical_ids": sorted(str(m.get("id")) for m in exact_matches)})
            continue
        if not exact_matches:
            if reverse_matches:
                rejected.append({"source_row": row, "reason": STATUS_ORIENTATION,
                                 "canonical_ids": sorted(str(m.get("id")) for m in reverse_matches)})
            else:
                rejected.append({"source_row": row, "reason": STATUS_UNMATCHED})
            continue
        match = exact_matches[0]
        mid = str(match.get("id"))
        if target_match_ids is not None and mid not in target_match_ids:
            rejected.append({"source_row": row, "match_id": mid,
                             "reason": STATUS_OUT_OF_SCOPE,
                             "approved_target_count": len(target_match_ids)})
            continue
        competing = competing_physical_event_ids(match, matches)
        if competing:
            rejected.append({"source_row": row, "match_id": mid,
                             "reason": STATUS_COMPETING_EVENT,
                             "competing_canonical_ids": competing})
            continue
        source_score = [int(row["score"]["ft"][0]), int(row["score"]["ft"][1])]
        if valid_full_time_score(match.get("score")):
            canonical_score = [int(match["score"]["ft"][0]), int(match["score"]["ft"][1])]
            if canonical_score != source_score:
                rejected.append({"source_row": row, "match_id": mid, "reason": STATUS_RESULT_CONFLICT,
                                 "canonical_score": canonical_score, "source_score": source_score})
                continue
        if mid in settled_match_ids:
            rejected.append({"source_row": row, "match_id": mid, "reason": STATUS_ALREADY_SETTLED})
            continue
        # Phase 6-B：比赛（竞赛标签）与开赛证据必须可比且一致
        league_rel = team_relation(row.get("league"), match.get("league"))
        if league_rel not in (RELATION_EXACT, RELATION_NORMALIZED_EQUAL):
            rejected.append({"source_row": row, "match_id": mid,
                             "reason": STATUS_COMPETITION_CONFLICT,
                             "league_relation": league_rel,
                             "source_league": row.get("league"),
                             "canonical_league": match.get("league")})
            continue
        row_kickoff = get_match_datetime(row) if row.get("kickoff_time_known") else None
        canonical_kickoff = get_match_datetime(match)
        if row_kickoff is None or canonical_kickoff is None:
            rejected.append({"source_row": row, "match_id": mid,
                             "reason": STATUS_KICKOFF_UNAVAILABLE,
                             "source_time_known": bool(row.get("kickoff_time_known")),
                             "canonical_time": match.get("time")})
            continue
        if row_kickoff != canonical_kickoff:
            rejected.append({"source_row": row, "match_id": mid,
                             "reason": STATUS_KICKOFF_CONFLICT,
                             "source_kickoff": row_kickoff.isoformat(),
                             "canonical_kickoff": canonical_kickoff.isoformat()})
            continue
        snaps = _valid_pregame_snapshots(match, snapshots)
        if not snaps:
            rejected.append({"source_row": row, "match_id": mid, "reason": STATUS_NO_SNAPSHOT})
            continue
        for snap in snaps:
            snapshot_id = str(snap["snapshot_id"])
            settlement_id = settlement_id_for(snapshot_id)
            if settlement_id in settlements or snapshot_id in settled_snapshot_ids:
                rejected.append({"source_row": row, "match_id": mid,
                                 "reason": STATUS_ALREADY_SETTLED,
                                 "snapshot_id": snapshot_id})
                continue
            # Phase 6-B：快照身份与严格赛前时序校验（不依赖宽松 is_valid_prematch）
            identity_bad = (
                snap.get("sport") != match.get("sport")
                or snap.get("home_team") != match.get("home")
                or snap.get("away_team") != match.get("away")
                or team_relation(snap.get("league"), match.get("league"))
                not in (RELATION_EXACT, RELATION_NORMALIZED_EQUAL)
            )
            generated = _parse_aware(snap.get("generated_at"))
            kickoff = _parse_aware(snap.get("kickoff_at"))
            if identity_bad:
                rejected.append({"source_row": row, "match_id": mid,
                                 "reason": STATUS_SNAPSHOT_IDENTITY,
                                 "snapshot_id": snapshot_id})
                continue
            if generated is None or kickoff is None or not (generated < kickoff):
                rejected.append({"source_row": row, "match_id": mid,
                                 "reason": STATUS_NOT_STRICTLY_PREGAME,
                                 "snapshot_id": snapshot_id,
                                 "generated_at": snap.get("generated_at"),
                                 "kickoff_at": snap.get("kickoff_at")})
                continue
            home, away = source_score
            actual_outcome = "home_win" if home > away else ("draw" if home == away else "away_win")
            candidates.append({
                "match_id": mid,
                "snapshot_id": snapshot_id,
                "snapshot_digest": canonical_digest(snap),
                "settlement_id": settlement_id,
                "evaluation_id": evaluation_id_for(snapshot_id, settlement_id),
                "source_row_id": row.get("id"),
                "source_row_id_stability": "ROW_POSITION_UNSTABLE",
                "source_date": row.get("date"),
                "league": match.get("league"),
                "home": match.get("home"),
                "away": match.get("away"),
                "final_score": {"home": home, "away": away},
                "actual_outcome": actual_outcome,
                "current_status": match.get("status"),
                "current_score": match.get("score"),
                "already_final": valid_full_time_score(match.get("score")),
                "prediction_generated_at": snap.get("generated_at"),
                "kickoff_at": snap.get("kickoff_at"),
            })
    candidates.sort(key=lambda c: (c.get("source_date") or "", c["match_id"], c["snapshot_id"]))
    return {
        "status": "OK" if candidates else "BLOCKED",
        "reason": None if candidates else "NO_ELIGIBLE_CANDIDATES",
        "candidates": candidates,
        "rejected": rejected,
        "target_match_ids": sorted({c["match_id"] for c in candidates}),
        "counts": {
            "source_rows": len(source_rows),
            "candidates": len(candidates),
            "target_matches": len({c["match_id"] for c in candidates}),
            "rejected": len(rejected),
            "rejected_by_reason": dict(Counter(r["reason"] for r in rejected)),
        },
    }


def _parse_aware(value) -> "datetime | None":
    """解析 ISO 时间；naive（无时区）或非法一律 None（失败关闭）。"""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


def build_preview(source_rows: list[dict], data_dir: Path, *,
                  source_observed_at: str | None = None,
                  target_match_ids: set[str] | None = None,
                  consumed_evidence: list[dict] | None = None) -> dict:
    """Build a deterministic, read-only settlement preview.

    ``target_match_ids``：授权目标集绑定（BOUND / UNBOUND 显式陈述）；
    ``consumed_evidence``：本次预览实际消费的证据文件及其 SHA-256（由调用方
    按 manifest 校验后传入），进入 preview 摘要。
    """
    data_dir = Path(data_dir)
    matches_doc = _load("daily_matches.json", data_dir)
    snap_doc = _load("prediction_snapshots.json", data_dir)
    settle_doc = _load("settlements.json", data_dir)
    matches = matches_doc.get("matches") or []
    snapshots = snap_doc.get("snapshots") or {}
    settlements = settle_doc.get("settlements") or {}
    matching = match_source_rows(source_rows, matches, snapshots, settlements,
                                 target_match_ids=target_match_ids)
    marker = _load(".refresh_state.json", data_dir)
    generation = marker.get("generation")
    payload = {
        "preview": {
            "provider": PROVIDER,
            "parser_version": PARSER_VERSION,
            "source_observed_at": source_observed_at,
            "generation": generation,
            "store_hashes": store_hashes(data_dir),
            "write_scope": list(WRITE_SCOPE),
            "network_requests": 0,
            "canonical_reconciliation": False,
            "target_scope": "BOUND" if target_match_ids is not None else "UNBOUND",
            "approved_target_match_ids": sorted(target_match_ids) if target_match_ids is not None else None,
            "consumed_evidence": consumed_evidence or [],
            "candidates": matching["candidates"],
            "rejected": matching["rejected"],
            "counts": matching["counts"],
        },
        "status": "PASS" if matching["candidates"] else "BLOCKED",
        "reason": None if matching["candidates"] else matching["reason"],
        "target_match_ids": matching["target_match_ids"],
        "target_count": len(matching["candidates"]),
    }
    digest_payload = dict(payload["preview"])
    payload["preview_sha256"] = canonical_digest(digest_payload)
    return payload


def evidence_endpoint(date: str) -> str:
    return f"https://live.500.com/wanchang.php?e={date}"


def valid_date(value: str) -> bool:
    try:
        datetime.strptime(str(value), "%Y-%m-%d")
        return True
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# 受控历史结算执行（Phase 7-C Workstream A）
# ---------------------------------------------------------------------------

def _blocked_exec(
    reason: str,
    *,
    status: str = EXEC_BLOCKED,
    detail: str | None = None,
    authorized_targets: int = 0,
    per_target_outcomes: list[dict] | None = None,
    before_hashes: dict[str, str | None] | None = None,
    after_hashes: dict[str, str | None] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    outcomes = per_target_outcomes or []
    rejected_count = sum(1 for item in outcomes if item.get("classification") == EXEC_REJECTED)
    conflict_count = sum(1 for item in outcomes if item.get("classification") == EXEC_CONFLICT)
    identical_count = sum(1 for item in outcomes if item.get("classification") == EXEC_ALREADY_IDENTICAL)
    payload: dict[str, Any] = {
        "status": status,
        "reason": reason,
        "detail": detail,
        "execution_completed": False,
        "authorized_targets": authorized_targets,
        "settlement_records_created": 0,
        "evaluation_rows_created": 0,
        "canonical_scores_updated": 0,
        "already_identical_records": identical_count,
        "rejected_targets": rejected_count,
        "conflicting_targets": conflict_count,
        "unchanged_protected_stores": list(STORE_NAMES) if before_hashes == after_hashes else [],
        "per_target_outcomes": outcomes,
        "store_hashes_before": before_hashes,
        "store_hashes_after": after_hashes if after_hashes is not None else before_hashes,
        "write_scope": list(WRITE_SCOPE),
        "writes_performed": 0,
        "automatic_retry": False,
        "rollback_attempted": False,
        "canonical_reconciliation": False,
    }
    if extra:
        payload.update(extra)
    return payload


def _read_json_strict(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _is_safe_path(path: Path, data_dir: Path, repo_root: Path) -> tuple[bool, str | None]:
    p = Path(path)
    if p.is_symlink():
        return False, "UNSAFE_SYMLINK_PATH"
    try:
        real_p = os.path.normcase(os.path.realpath(p))
        real_d = os.path.normcase(os.path.realpath(data_dir))
        if os.path.commonpath([real_p, real_d]) == real_d:
            return False, "UNSAFE_PATH_IN_DATA_DIR"
        cred = os.path.normcase(os.path.realpath(repo_root / ".DSL_BDL_API_KEY"))
        if real_p == cred:
            return False, "UNSAFE_CREDENTIAL_PATH"
    except ValueError:
        pass
    if p.exists():
        for name in (*STORE_NAMES, ".refresh_state.json", ".refresh.lock", ".snapshots.lock"):
            candidate = data_dir / name
            if candidate.exists():
                try:
                    if os.path.samefile(p, candidate):
                        return False, f"PROTECTED_PATH_ALIAS:{name}"
                except OSError:
                    continue
    return True, None


def _extract_store_hashes(raw: Any) -> dict[str, str] | None:
    if not isinstance(raw, dict):
        return None
    candidate = raw.get("store_digests")
    if not isinstance(candidate, dict):
        candidate = raw.get("stores")
    if not isinstance(candidate, dict):
        candidate = raw
    if set(candidate.keys()) != set(STORE_NAMES):
        return None
    out: dict[str, str] = {}
    for name in STORE_NAMES:
        val = candidate.get(name)
        if not isinstance(val, str) or not _SHA256_HEX_RE.match(val):
            return None
        out[name] = val
    return out


def _load_rows_with_meta(path: Path) -> tuple[list[dict], str | None]:
    value = _read_json_strict(path)
    if isinstance(value, list):
        return [r for r in value if isinstance(r, dict)], None
    if isinstance(value, dict):
        rows = value.get("rows")
        if not isinstance(rows, list):
            return [], None
        return [r for r in rows if isinstance(r, dict)], value.get("source_observed_at")
    return [], None


def _rows_match_replay(saved_rows: list[dict], replayed_rows: list[dict], observed_at: str | None) -> bool:
    """验证修正解析器对原始 HTML 的重放是否确定性复现已存解析行。"""
    if len(saved_rows) != len(replayed_rows):
        return False
    if saved_rows == replayed_rows:
        return True
    obs_dt = _parse_aware(observed_at)
    obs_year = obs_dt.astimezone(BEIJING).year if obs_dt else None
    for saved, replayed in zip(saved_rows, replayed_rows):
        keys = ("id", "sport", "league", "round", "time", "kickoff_time_known",
                "status", "home", "away", "home_rank", "away_rank", "score", "odds")
        for key in keys:
            if saved.get(key) != replayed.get(key):
                return False
        s_date = str(saved.get("date") or "")
        r_date = str(replayed.get("date") or "")
        if s_date == r_date:
            continue
        # 跨年窗口保护：若重放日期仅因执行年份不同而年段偏移，仍需月日完全一致
        if obs_year is not None and len(s_date) == 10 and len(r_date) == 10 and s_date[4:] == r_date[4:]:
            continue
        return False
    return True


def _validate_manifest_and_evidence(
    *,
    inner_preview: dict[str, Any],
    target_manifest_path: Path,
    expected_target_manifest_sha256: str,
    replay_manifest_path: Path | None,
    expected_replay_manifest_sha256: str | None,
    expected_parser_version: str,
    data_dir: Path,
    repo_root: Path,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[tuple[str, str, str], list[dict]], dict[str, Any] | None]:
    """校验目标清单、重放清单、原始响应与解析行，返回 `(target_manifest, active_manifest, row_index, error_result)`。"""
    try:
        tm_bytes = target_manifest_path.read_bytes()
    except OSError as exc:
        return None, None, {}, _blocked_exec("TARGET_MANIFEST_UNREADABLE", detail=str(exc))
    if _sha256_bytes(tm_bytes) != expected_target_manifest_sha256:
        return None, None, {}, _blocked_exec("TARGET_MANIFEST_DIGEST_MISMATCH")
    try:
        target_manifest = json.loads(tm_bytes.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, None, {}, _blocked_exec("TARGET_MANIFEST_MALFORMED", detail=str(exc))
    if not isinstance(target_manifest, dict):
        return None, None, {}, _blocked_exec("TARGET_MANIFEST_MALFORMED")

    tm_ids = target_manifest.get("approved_target_match_ids")
    if not isinstance(tm_ids, list) or not tm_ids or any(not isinstance(x, str) or not x.strip() for x in tm_ids):
        return None, None, {}, _blocked_exec("TARGET_MANIFEST_MISSING_TARGETS")
    if len(tm_ids) != len(set(tm_ids)):
        return None, None, {}, _blocked_exec("TARGET_MANIFEST_DUPLICATE_TARGETS")
    if target_manifest.get("approved_target_count") is not None and target_manifest.get("approved_target_count") != len(tm_ids):
        return None, None, {}, _blocked_exec("TARGET_MANIFEST_COUNT_MISMATCH")

    active_manifest = target_manifest
    using_separate_replay = (
        replay_manifest_path is not None
        and os.path.normcase(os.path.realpath(replay_manifest_path))
        != os.path.normcase(os.path.realpath(target_manifest_path))
    )
    if using_separate_replay:
        if not replay_manifest_path.is_file():
            return None, None, {}, _blocked_exec("REPLAY_MANIFEST_NOT_FOUND")
        if not expected_replay_manifest_sha256:
            return None, None, {}, _blocked_exec("EXPECTED_REPLAY_MANIFEST_SHA256_REQUIRED")
        rm_bytes = replay_manifest_path.read_bytes()
        if _sha256_bytes(rm_bytes) != expected_replay_manifest_sha256:
            return None, None, {}, _blocked_exec("REPLAY_MANIFEST_DIGEST_MISMATCH")
        try:
            active_manifest = json.loads(rm_bytes.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return None, None, {}, _blocked_exec("REPLAY_MANIFEST_MALFORMED", detail=str(exc))
        if not isinstance(active_manifest, dict):
            return None, None, {}, _blocked_exec("REPLAY_MANIFEST_MALFORMED")
        if active_manifest.get("original_acquisition_manifest_sha256") != expected_target_manifest_sha256:
            return None, None, {}, _blocked_exec("REPLAY_MANIFEST_BINDING_MISMATCH")
        if set(active_manifest.get("approved_target_match_ids") or []) != set(tm_ids):
            return None, None, {}, _blocked_exec("REPLAY_MANIFEST_TARGETS_MISMATCH")
    elif expected_replay_manifest_sha256:
        if expected_replay_manifest_sha256 != expected_target_manifest_sha256:
            return None, None, {}, _blocked_exec("REPLAY_MANIFEST_DIGEST_MISMATCH")

    if active_manifest.get("parser_version") != expected_parser_version:
        return None, None, {}, _blocked_exec(
            "PARSER_VERSION_MISMATCH",
            detail=f"manifest={active_manifest.get('parser_version')!r} expected={expected_parser_version!r}",
        )

    consumed = inner_preview.get("consumed_evidence")
    if not isinstance(consumed, list) or not consumed:
        return None, None, {}, _blocked_exec("NO_CONSUMED_EVIDENCE_IN_PREVIEW")

    requests_list = active_manifest.get("requests")
    if not isinstance(requests_list, list) or not requests_list:
        return None, None, {}, _blocked_exec("MANIFEST_REQUESTS_MISSING")
    orig_requests = target_manifest.get("requests") or []
    orig_by_date = {r.get("date"): r for r in orig_requests if isinstance(r, dict) and r.get("date")}

    row_index: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
    from utils.fetcher_500 import _parse_wanchang

    for entry in consumed:
        if not isinstance(entry, dict) or entry.get("verified_against_manifest") is not True:
            return None, None, {}, _blocked_exec("UNVERIFIED_EVIDENCE_IN_PREVIEW")
        epath_str = entry.get("path")
        expected_sha = entry.get("sha256")
        if not isinstance(epath_str, str) or not isinstance(expected_sha, str):
            return None, None, {}, _blocked_exec("MALFORMED_CONSUMED_EVIDENCE")
        epath = Path(epath_str)
        safe, safe_err = _is_safe_path(epath, data_dir, repo_root)
        if not safe:
            return None, None, {}, _blocked_exec(safe_err or "UNSAFE_EVIDENCE_PATH")
        if not epath.is_file():
            return None, None, {}, _blocked_exec("EVIDENCE_FILE_MISSING", detail=epath_str)
        actual_sha = _sha256_bytes(epath.read_bytes())
        if actual_sha != expected_sha:
            return None, None, {}, _blocked_exec("EVIDENCE_DIGEST_MISMATCH", detail=epath_str)

        req = next(
            (
                r for r in requests_list
                if isinstance(r, dict)
                and (r.get("evidence_path") == epath_str or r.get("parsed_rows_path") == epath_str)
            ),
            None,
        )
        if req is None:
            return None, None, {}, _blocked_exec("EVIDENCE_NOT_REGISTERED_IN_MANIFEST", detail=epath_str)
        reg_sha = req.get("evidence_sha256") if req.get("evidence_path") == epath_str else req.get("parsed_rows_sha256")
        if not reg_sha or reg_sha != actual_sha:
            return None, None, {}, _blocked_exec("MANIFEST_EVIDENCE_DIGEST_MISMATCH", detail=epath_str)
        if req.get("parser_version") != expected_parser_version:
            return None, None, {}, _blocked_exec(
                "PARSER_VERSION_MISMATCH",
                detail=f"request={req.get('parser_version')!r} expected={expected_parser_version!r}",
            )

        raw_path_str = req.get("raw_evidence_path") or req.get("raw_response_path")
        raw_sha_reg = req.get("raw_evidence_sha256") or req.get("raw_response_sha256") or req.get("response_sha256")
        if not isinstance(raw_path_str, str) or not isinstance(raw_sha_reg, str) or not raw_sha_reg:
            return None, None, {}, _blocked_exec("MISSING_RAW_RESPONSE_EVIDENCE", detail=epath_str)
        raw_path = Path(raw_path_str)
        safe_raw, safe_raw_err = _is_safe_path(raw_path, data_dir, repo_root)
        if not safe_raw:
            return None, None, {}, _blocked_exec(safe_raw_err or "UNSAFE_RAW_EVIDENCE_PATH")
        if not raw_path.is_file():
            return None, None, {}, _blocked_exec("RAW_RESPONSE_FILE_MISSING", detail=raw_path_str)
        raw_bytes = raw_path.read_bytes()
        actual_raw_sha = _sha256_bytes(raw_bytes)
        if actual_raw_sha != raw_sha_reg:
            return None, None, {}, _blocked_exec("RAW_RESPONSE_DIGEST_MISMATCH", detail=raw_path_str)
        if req.get("original_response_sha256") is not None and req.get("original_response_sha256") != actual_raw_sha:
            return None, None, {}, _blocked_exec("ORIGINAL_RESPONSE_DIGEST_MISMATCH", detail=raw_path_str)
        if using_separate_replay:
            orig_req = orig_by_date.get(req.get("date"))
            orig_raw_sha = (orig_req or {}).get("raw_evidence_sha256") or (orig_req or {}).get("response_sha256")
            if not orig_req or orig_raw_sha != actual_raw_sha:
                return None, None, {}, _blocked_exec("ORIGINAL_RAW_RESPONSE_MISMATCH", detail=raw_path_str)

        try:
            rows, obs_at = _load_rows_with_meta(epath)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            return None, None, {}, _blocked_exec("EVIDENCE_FILE_UNREADABLE", detail=str(exc))
        if not rows:
            return None, None, {}, _blocked_exec("NO_EVIDENCE_ROWS", detail=epath_str)
        if _parse_aware(obs_at) is None or (req.get("observed_at") and obs_at != req.get("observed_at")):
            return None, None, {}, _blocked_exec("INVALID_EVIDENCE_OBSERVATION_TIMESTAMP", detail=epath_str)

        if req.get("derived_from_original_response") is True:
            replayed = _parse_wanchang(raw_bytes.decode("gb18030", errors="replace"))
            if not _rows_match_replay(rows, replayed, obs_at):
                return None, None, {}, _blocked_exec("PARSER_REPLAY_MISMATCH", detail=epath_str)

        for row in rows:
            row_index[(str(row.get("date") or ""), str(row.get("home") or ""), str(row.get("away") or ""))].append(row)

    return target_manifest, active_manifest, row_index, None


def _stage_targets_in_memory(
    *,
    candidates: list[dict[str, Any]],
    matches: list[dict[str, Any]],
    snapshots: dict[str, Any],
    settlement_store: dict[str, Any],
    eval_store: dict[str, Any],
    row_index: dict[tuple[str, str, str], list[dict]],
    exec_now: datetime,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """在内存对全部目标逐项执行期重校验与暂存；发现任何拒绝或冲突时零写入返回。"""
    match_index: dict[str, tuple[int, dict[str, Any]]] = {}
    for idx, m in enumerate(matches):
        if isinstance(m, dict) and m.get("id"):
            match_index[str(m["id"])] = (idx, m)

    settlements_by_snap = {
        s.get("snapshot_id"): s
        for s in settlement_store.values()
        if isinstance(s, dict) and s.get("snapshot_id")
    }
    evals_by_snap = {
        r.get("snapshot_id"): r
        for r in eval_store.values()
        if isinstance(r, dict) and r.get("snapshot_id")
    }

    staged: list[dict[str, Any]] = []
    outcomes: list[dict[str, Any]] = []
    updated_matches = copy.deepcopy(matches)

    for cand in candidates:
        mid = str(cand.get("match_id") or "")
        sid = str(cand.get("snapshot_id") or "")
        expected_settle_id = settlement_id_for(sid)
        expected_eval_id = evaluation_id_for(sid, expected_settle_id)

        def _reject(reason: str, *, classification: str = EXEC_REJECTED, detail: str | None = None) -> None:
            outcomes.append({
                "match_id": mid,
                "snapshot_id": sid,
                "settlement_id": expected_settle_id,
                "evaluation_id": expected_eval_id,
                "classification": classification,
                "reason": reason,
                "detail": detail,
            })

        entry = match_index.get(mid)
        if entry is None:
            _reject("CANONICAL_MATCH_NOT_FOUND")
            continue
        match_idx, match = entry

        if match.get("sport") != "football":
            _reject(STATUS_NOT_FOOTBALL)
            continue

        competing = competing_physical_event_ids(match, matches)
        if competing:
            _reject(STATUS_COMPETING_EVENT, detail=",".join(competing))
            continue

        snap = snapshots.get(sid)
        if not isinstance(snap, dict):
            _reject(STATUS_NO_SNAPSHOT)
            continue
        if snap.get("match_id") != mid or snap.get("sport") != "football":
            _reject(STATUS_SNAPSHOT_IDENTITY)
            continue
        if not snap.get("model_version") or snapshot_id_for(mid, str(snap["model_version"])) != sid:
            _reject("SNAPSHOT_ID_MISMATCH")
            continue
        if not cand.get("snapshot_digest") or canonical_digest(snap) != cand.get("snapshot_digest"):
            _reject("SNAPSHOT_DIGEST_MISMATCH")
            continue

        if (
            match.get("home") != cand.get("home")
            or match.get("away") != cand.get("away")
            or snap.get("home_team") != match.get("home")
            or snap.get("away_team") != match.get("away")
        ):
            _reject("TEAM_ORIENTATION_MISMATCH")
            continue
        if (
            match.get("league") != cand.get("league")
            or team_relation(snap.get("league"), match.get("league")) not in (RELATION_EXACT, RELATION_NORMALIZED_EQUAL)
        ):
            _reject(STATUS_COMPETITION_CONFLICT)
            continue
        if match.get("date") != cand.get("source_date"):
            _reject("MATCH_DATE_MISMATCH")
            continue

        match_kickoff = get_match_datetime(match)
        cand_kickoff = _parse_aware(cand.get("kickoff_at"))
        snap_kickoff = _parse_aware(snap.get("kickoff_at"))
        snap_generated = _parse_aware(snap.get("generated_at"))
        if match_kickoff is None or cand_kickoff is None or snap_kickoff is None:
            _reject(STATUS_KICKOFF_UNAVAILABLE)
            continue
        if match_kickoff != cand_kickoff or match_kickoff != snap_kickoff:
            _reject(STATUS_KICKOFF_CONFLICT)
            continue
        if snap_generated is None or cand.get("prediction_generated_at") != snap.get("generated_at") or not (snap_generated < snap_kickoff):
            _reject(STATUS_NOT_STRICTLY_PREGAME)
            continue

        row_key = (str(cand.get("source_date") or ""), str(cand.get("home") or ""), str(cand.get("away") or ""))
        matched_rows = row_index.get(row_key) or []
        if len(matched_rows) != 1:
            cls = EXEC_CONFLICT if len(matched_rows) > 1 else EXEC_REJECTED
            _reject("SOURCE_ROW_AMBIGUOUS_OR_MISSING", classification=cls)
            continue
        src_row = matched_rows[0]
        if src_row.get("status") != "finished":
            _reject(STATUS_NOT_FINAL)
            continue
        if not valid_full_time_score(src_row.get("score")):
            _reject(STATUS_INVALID_SCORE)
            continue
        src_kickoff = get_match_datetime(src_row) if src_row.get("kickoff_time_known") else None
        if src_kickoff is None or src_kickoff != match_kickoff:
            _reject(STATUS_KICKOFF_CONFLICT)
            continue
        if team_relation(src_row.get("league"), match.get("league")) not in (RELATION_EXACT, RELATION_NORMALIZED_EQUAL):
            _reject(STATUS_COMPETITION_CONFLICT)
            continue

        cand_score = cand.get("final_score")
        if not isinstance(cand_score, dict) or type(cand_score.get("home")) is not int or type(cand_score.get("away")) is not int:
            _reject(STATUS_INVALID_SCORE)
            continue
        ft = [int(src_row["score"]["ft"][0]), int(src_row["score"]["ft"][1])]
        if ft != [cand_score["home"], cand_score["away"]]:
            _reject(STATUS_RESULT_CONFLICT, classification=EXEC_CONFLICT)
            continue
        final_score = {"home": ft[0], "away": ft[1]}
        expected_outcome = outcome_from_score(final_score)
        expected_fp = result_fingerprint(final_score)
        if cand.get("actual_outcome") != expected_outcome:
            _reject("ACTUAL_OUTCOME_MISMATCH")
            continue
        if cand.get("settlement_id") != expected_settle_id or cand.get("evaluation_id") != expected_eval_id:
            _reject("DERIVED_ID_MISMATCH")
            continue

        # Canonical 比分冲突 / 幂等检查
        existing_score = match.get("score")
        score_already_identical = False
        if existing_score is not None:
            if (
                match.get("status") == "finished"
                and valid_full_time_score(existing_score)
                and list(existing_score["ft"][:2]) == ft
            ):
                score_already_identical = True
                resolved_match = copy.deepcopy(match)
            else:
                _reject("CONFLICTING_EXISTING_FINAL_SCORE", classification=EXEC_CONFLICT)
                continue
        else:
            incoming = copy.deepcopy(match)
            incoming["status"] = "finished"
            incoming["score"] = {"ft": ft}
            try:
                resolved_match = resolve_match_update(copy.deepcopy(match), incoming)
            except MatchLifecycleConflict as exc:
                _reject("MATCH_LIFECYCLE_CONFLICT", classification=EXEC_CONFLICT, detail=str(exc))
                continue
            if resolved_match.get("status") != "finished" or resolved_match.get("score") != {"ft": ft}:
                _reject("RESOLVED_SCORE_NOT_ACCEPTED")
                continue

        # 既有结算检查（同 ID 幂等，内容冲突或同场矛盾结算一律拒绝）
        existing_settlement = settlement_store.get(expected_settle_id)
        other_snap_settle = settlements_by_snap.get(sid)
        if other_snap_settle and other_snap_settle.get("settlement_id") != expected_settle_id:
            _reject("CONFLICTING_EXISTING_SETTLEMENT", classification=EXEC_CONFLICT)
            continue
        if existing_settlement is not None:
            if not isinstance(existing_settlement, dict) or (
                existing_settlement.get("result_fingerprint") != expected_fp
                or existing_settlement.get("final_score") != final_score
                or existing_settlement.get("actual_outcome") != expected_outcome
                or existing_settlement.get("match_id") != mid
                or existing_settlement.get("snapshot_id") != sid
                or existing_settlement.get("prediction_generated_at") != snap.get("generated_at")
                or existing_settlement.get("kickoff_at") != snap.get("kickoff_at")
            ):
                _reject("CONFLICTING_EXISTING_SETTLEMENT", classification=EXEC_CONFLICT)
                continue
            settlement_identical = True
            staged_settlement = existing_settlement
        else:
            settlement_identical = False
            staged_settlement = settlements.build_settlement(snap, resolved_match, final_score, settled_at=exec_now)

        # 既有评估行检查（验证快照×结算绑定与 source_fingerprint）
        existing_eval = eval_store.get(expected_eval_id)
        other_snap_eval = evals_by_snap.get(sid)
        if other_snap_eval and other_snap_eval.get("evaluation_id") != expected_eval_id:
            _reject("CONFLICTING_EXISTING_EVALUATION_ROW", classification=EXEC_CONFLICT)
            continue
        try:
            expected_eval = evaluation_rows.build_evaluation_row(snap, staged_settlement, materialized_at=exec_now)
        except evaluation_rows.EvaluationIntegrityError as exc:
            _reject("EVALUATION_INTEGRITY_ERROR", classification=EXEC_CONFLICT, detail=str(exc))
            continue

        if existing_eval is not None:
            if existing_settlement is None:
                _reject("ORPHAN_EVALUATION_ROW_CONFLICT", classification=EXEC_CONFLICT)
                continue
            if not isinstance(existing_eval, dict) or (
                existing_eval.get("source_fingerprint") != expected_eval["source_fingerprint"]
                or existing_eval.get("result_fingerprint") != expected_fp
                or existing_eval.get("snapshot_id") != sid
                or existing_eval.get("settlement_id") != expected_settle_id
                or existing_eval.get("match_id") != mid
            ):
                _reject("CONFLICTING_EXISTING_EVALUATION_ROW", classification=EXEC_CONFLICT)
                continue
            eval_identical = True
        else:
            eval_identical = False

        if not score_already_identical:
            updated_matches[match_idx] = resolved_match

        staged.append({
            "match_id": mid,
            "match_index": match_idx,
            "snapshot_id": sid,
            "settlement_id": expected_settle_id,
            "evaluation_id": expected_eval_id,
            "snapshot": snap,
            "resolved_match": resolved_match,
            "expected_fp": expected_fp,
            "expected_source_fp": expected_eval["source_fingerprint"],
            "score_already_identical": score_already_identical,
            "settlement_identical": settlement_identical,
            "eval_identical": eval_identical,
        })
        outcomes.append({
            "match_id": mid,
            "snapshot_id": sid,
            "settlement_id": expected_settle_id,
            "evaluation_id": expected_eval_id,
            "classification": (
                EXEC_ALREADY_IDENTICAL
                if (score_already_identical and settlement_identical and eval_identical)
                else EXEC_CREATED
            ),
            "reason": None,
        })

    return staged, outcomes, updated_matches


def _build_refresh_marker_state(
    data_dir: Path,
    *,
    expected_generation: int,
    before_hashes: dict[str, str | None],
    after_hashes: dict[str, str | None],
    partial_write: bool = False,
) -> dict[str, Any]:
    consistency_after = refresh_state.consistency(str(data_dir))
    changed_stores = sorted(n for n in STORE_NAMES if after_hashes.get(n) != before_hashes.get(n))
    if partial_write and changed_stores:
        mutation_state = "PARTIAL_WRITE_REQUIRES_RECOVERY_REVIEW"
        integrity_verdict = "PARTIAL_WRITE_RECOVERY_REVIEW_REQUIRED"
    elif changed_stores:
        mutation_state = "STALE_EXPECTED_TARGETED_MUTATION"
        integrity_verdict = "EXPECTED_TARGETED_MUTATION_MARKER_STALE"
    else:
        mutation_state = "CONSISTENT_NO_MUTATION"
        integrity_verdict = "PASS"
    return {
        "generation_before": expected_generation,
        "generation_after": (refresh_state.read_state(str(data_dir)) or {}).get("generation"),
        "lease_begin_called": False,
        "lease_complete_called": False,
        "consistency_before": True,
        "consistency_after": bool(consistency_after.get("consistent")),
        "consistency_reason_after": consistency_after.get("reason"),
        "mismatched_stores_against_marker": consistency_after.get("mismatched") or [],
        "changed_stores": changed_stores,
        "expected_targeted_mutation_state": mutation_state,
        "protected_runtime_integrity": integrity_verdict,
        "subsequent_normal_refresh_recommended": bool(changed_stores),
    }


def _execute_in_lock(
    *,
    data_dir: Path,
    root: Path,
    run_id: str,
    code_sha: str,
    expected_preview_sha256: str,
    expected_target_manifest_sha256: str,
    expected_replay_manifest_sha256: str | None,
    expected_generation: int,
    expected_store_hashes: dict[str, str],
    candidates: list[dict[str, Any]],
    row_index: dict[tuple[str, str, str], list[dict]],
    eff_receipt: Path,
    eff_backup_dir: Path,
) -> dict[str, Any]:
    # 持锁后复核运行态、代号与七库摘要，不调用 lease.begin() / complete()
    before_hashes = refresh_state.store_digests(str(data_dir))
    if set(before_hashes.keys()) != set(STORE_NAMES):
        return _blocked_exec("STORE_MISSING", before_hashes=before_hashes, authorized_targets=len(candidates))
    state_info = refresh_state.inspect_state(str(data_dir))
    consistency_before = refresh_state.consistency(str(data_dir))
    if state_info["error"] or not state_info["state"]:
        return _blocked_exec("REFRESH_STATE_UNAVAILABLE", before_hashes=before_hashes, authorized_targets=len(candidates))
    if state_info["state"].get("status") != refresh_state.STATUS_COMPLETED:
        return _blocked_exec("REFRESH_STATE_NOT_COMPLETED", before_hashes=before_hashes, authorized_targets=len(candidates))
    if state_info["state"].get("generation") != expected_generation:
        return _blocked_exec("GENERATION_MISMATCH", before_hashes=before_hashes, authorized_targets=len(candidates))
    if not consistency_before.get("consistent"):
        return _blocked_exec("INCONSISTENT_RUNTIME", before_hashes=before_hashes, authorized_targets=len(candidates))
    if before_hashes != expected_store_hashes:
        return _blocked_exec("STALE_STORES", before_hashes=before_hashes, authorized_targets=len(candidates))

    try:
        daily_doc = _read_json_strict(data_dir / "daily_matches.json")
        snap_doc = _read_json_strict(data_dir / config.PREDICTION_SNAPSHOT_FILE)
        settle_doc = _read_json_strict(data_dir / config.SETTLEMENT_FILE)
        eval_doc = _read_json_strict(data_dir / config.EVALUATION_ROW_FILE)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return _blocked_exec("PROTECTED_STORE_UNREADABLE", detail=str(exc), before_hashes=before_hashes, authorized_targets=len(candidates))

    matches = daily_doc.get("matches") if isinstance(daily_doc, dict) else None
    snapshots = snap_doc.get("snapshots") if isinstance(snap_doc, dict) else None
    settlement_store = settle_doc.get("settlements") if isinstance(settle_doc, dict) else None
    eval_store = eval_doc.get("rows") if isinstance(eval_doc, dict) else None
    if (
        not isinstance(matches, list)
        or not isinstance(snapshots, dict)
        or not isinstance(settlement_store, dict)
        or not isinstance(eval_store, dict)
    ):
        return _blocked_exec("PROTECTED_STORE_MALFORMED", before_hashes=before_hashes, authorized_targets=len(candidates))

    canonical_ids = [m.get("id") for m in matches if isinstance(m, dict)]
    if len(canonical_ids) != len(set(canonical_ids)):
        return _blocked_exec("CANONICAL_IDS_NOT_UNIQUE", before_hashes=before_hashes, authorized_targets=len(candidates))

    exec_now = get_beijing_now()
    staged, outcomes, updated_matches = _stage_targets_in_memory(
        candidates=candidates,
        matches=matches,
        snapshots=snapshots,
        settlement_store=settlement_store,
        eval_store=eval_store,
        row_index=row_index,
        exec_now=exec_now,
    )

    bad_outcomes = [o for o in outcomes if o["classification"] in (EXEC_REJECTED, EXEC_CONFLICT)]
    if bad_outcomes:
        all_conflict = all(o["classification"] == EXEC_CONFLICT for o in bad_outcomes)
        return _blocked_exec(
            bad_outcomes[0]["reason"] or "TARGET_REVALIDATION_FAILED",
            status=EXEC_CONFLICT if all_conflict else EXEC_REJECTED,
            authorized_targets=len(candidates),
            per_target_outcomes=outcomes,
            before_hashes=before_hashes,
            after_hashes=before_hashes,
        )

    needs_daily_write = any(not t["score_already_identical"] for t in staged)
    needs_any_write = needs_daily_write or any(
        not t["settlement_identical"] or not t["eval_identical"] for t in staged
    )

    if not needs_any_write:
        marker_state = _build_refresh_marker_state(
            data_dir,
            expected_generation=expected_generation,
            before_hashes=before_hashes,
            after_hashes=before_hashes,
        )
        result = {
            "status": EXEC_ALREADY_IDENTICAL,
            "reason": None,
            "execution_completed": True,
            "code_sha": code_sha,
            "preview_sha256": expected_preview_sha256,
            "target_manifest_sha256": expected_target_manifest_sha256,
            "authorized_targets": len(candidates),
            "settlement_records_created": 0,
            "evaluation_rows_created": 0,
            "canonical_scores_updated": 0,
            "already_identical_records": len(staged),
            "rejected_targets": 0,
            "conflicting_targets": 0,
            "unchanged_protected_stores": list(STORE_NAMES),
            "refresh_marker_state": marker_state,
            "per_target_outcomes": outcomes,
            "store_hashes_before": before_hashes,
            "store_hashes_after": before_hashes,
            "write_scope": list(WRITE_SCOPE),
            "writes_performed": 0,
            "receipt_path": str(eff_receipt),
            "backups": {},
            "automatic_retry": False,
            "rollback_attempted": False,
            "canonical_reconciliation": False,
        }
        eff_receipt.parent.mkdir(parents=True, exist_ok=True)
        with eff_receipt.open("x", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False, indent=2, sort_keys=True)
        return result

    # 1. 创建并校验三库字节精确备份
    eff_backup_dir.mkdir(parents=True, exist_ok=True)
    backups: dict[str, dict[str, str]] = {}
    for name in WRITE_SCOPE:
        orig_bytes = (data_dir / name).read_bytes()
        orig_sha = _sha256_bytes(orig_bytes)
        if orig_sha != before_hashes[name]:
            return _blocked_exec("STALE_STORES", before_hashes=before_hashes, authorized_targets=len(candidates))
        bak_path = eff_backup_dir / f"{name}.bak"
        safe_bak, safe_bak_err = _is_safe_path(bak_path, data_dir, root)
        if not safe_bak:
            return _blocked_exec(safe_bak_err or "UNSAFE_BACKUP_PATH", before_hashes=before_hashes, authorized_targets=len(candidates))
        with bak_path.open("wb") as fh:
            fh.write(orig_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        if _sha256_bytes(bak_path.read_bytes()) != orig_sha:
            return _blocked_exec("BACKUP_VERIFICATION_FAILED", before_hashes=before_hashes, authorized_targets=len(candidates))
        backups[name] = {"path": str(bak_path), "sha256": orig_sha}

    # 2. 独占创建执行回执（禁止复用）
    receipt_base: dict[str, Any] = {
        "status": "STARTED",
        "run_id": run_id,
        "started_at": exec_now.isoformat(),
        "code_sha": code_sha,
        "preview_sha256": expected_preview_sha256,
        "target_manifest_sha256": expected_target_manifest_sha256,
        "replay_manifest_sha256": expected_replay_manifest_sha256,
        "expected_generation": expected_generation,
        "authorized_targets": len(candidates),
        "write_scope": list(WRITE_SCOPE),
        "store_hashes_before": before_hashes,
        "backups": backups,
    }
    eff_receipt.parent.mkdir(parents=True, exist_ok=True)
    with eff_receipt.open("x", encoding="utf-8") as fh:
        json.dump(receipt_base, fh, ensure_ascii=False, indent=2, sort_keys=True)

    # 3. 逐库原子提交（仅三库），全程捕获部分失败且绝不静默回滚
    live_outcomes: list[dict[str, Any]] = []
    scores_updated = 0
    settlements_created = 0
    evals_created = 0
    identical_records = 0

    try:
        if needs_daily_write:
            new_daily_doc = copy.deepcopy(daily_doc)
            new_daily_doc["matches"] = updated_matches
            atomic_write_json(str(data_dir / "daily_matches.json"), new_daily_doc)
            scores_updated = sum(1 for t in staged if not t["score_already_identical"])

        for t in staged:
            t_score_updated = not t["score_already_identical"]
            t_sc = False
            t_ec = False
            try:
                settlement, t_sc = settlements.settle_snapshot(
                    t["snapshot"], t["resolved_match"], now=exec_now
                )
                if t_sc:
                    settlements_created += 1
                if settlement is None or settlement.get("result_fingerprint") != t["expected_fp"]:
                    raise RuntimeError(f"settlement verification failed for {t['match_id']}")
                eval_row, t_ec = evaluation_rows.capture_evaluation_row(
                    t["snapshot"], settlement, now=exec_now
                )
                if t_ec:
                    evals_created += 1
                if eval_row is None or eval_row.get("result_fingerprint") != t["expected_fp"]:
                    raise RuntimeError(f"evaluation verification failed for {t['match_id']}")
            except Exception as item_exc:
                live_outcomes.append({
                    "match_id": t["match_id"],
                    "snapshot_id": t["snapshot_id"],
                    "settlement_id": t["settlement_id"],
                    "evaluation_id": t["evaluation_id"],
                    "classification": EXEC_PARTIAL_WRITE,
                    "canonical_score_updated": t_score_updated,
                    "settlement_created": t_sc,
                    "evaluation_created": t_ec,
                    "error": f"{type(item_exc).__name__}: {item_exc}",
                })
                raise

            cls = EXEC_CREATED if (t_score_updated or t_sc or t_ec) else EXEC_ALREADY_IDENTICAL
            if cls == EXEC_ALREADY_IDENTICAL:
                identical_records += 1
            live_outcomes.append({
                "match_id": t["match_id"],
                "snapshot_id": t["snapshot_id"],
                "settlement_id": t["settlement_id"],
                "evaluation_id": t["evaluation_id"],
                "classification": cls,
                "canonical_score_updated": t_score_updated,
                "settlement_created": t_sc,
                "evaluation_created": t_ec,
            })

        after_hashes = refresh_state.store_digests(str(data_dir))
        for protected_name in UNCHANGED_PROTECTED_STORES:
            if after_hashes.get(protected_name) != before_hashes.get(protected_name):
                raise RuntimeError(f"UNEXPECTED_STORE_MUTATION:{protected_name}")

        post_daily = _read_json_strict(data_dir / "daily_matches.json")
        post_matches = post_daily.get("matches") or []
        if [m.get("id") for m in post_matches] != canonical_ids:
            raise RuntimeError("CANONICAL_SET_CHANGED_POST_WRITE")
        target_ids_set = {t["match_id"] for t in staged}
        for orig_m, post_m in zip(matches, post_matches):
            if orig_m.get("id") not in target_ids_set:
                if orig_m != post_m:
                    raise RuntimeError(f"UNRELATED_CANONICAL_MODIFIED:{orig_m.get('id')}")
            else:
                unchanged_keys = {k: v for k, v in orig_m.items() if k not in {"status", "score", "market_tracked"}}
                post_unchanged = {k: v for k, v in post_m.items() if k not in {"status", "score", "market_tracked"}}
                if unchanged_keys != post_unchanged:
                    raise RuntimeError(f"TARGET_UNRELATED_FIELDS_MODIFIED:{orig_m.get('id')}")

        post_settlements = (_read_json_strict(data_dir / config.SETTLEMENT_FILE)).get("settlements") or {}
        post_evals = (_read_json_strict(data_dir / config.EVALUATION_ROW_FILE)).get("rows") or {}
        for t in staged:
            ps = post_settlements.get(t["settlement_id"])
            pe = post_evals.get(t["evaluation_id"])
            if not isinstance(ps, dict) or ps.get("result_fingerprint") != t["expected_fp"]:
                raise RuntimeError(f"POST_WRITE_SETTLEMENT_MISSING:{t['settlement_id']}")
            if not isinstance(pe, dict) or pe.get("result_fingerprint") != t["expected_fp"]:
                raise RuntimeError(f"POST_WRITE_EVALUATION_MISSING:{t['evaluation_id']}")

    except Exception as write_exc:
        after_hashes = refresh_state.store_digests(str(data_dir))
        backups_intact = all(
            Path(info["path"]).is_file()
            and _sha256_bytes(Path(info["path"]).read_bytes()) == info["sha256"]
            for info in backups.values()
        )
        processed_ids = {item["match_id"] for item in live_outcomes}
        for t in staged:
            if t["match_id"] not in processed_ids:
                live_outcomes.append({
                    "match_id": t["match_id"],
                    "snapshot_id": t["snapshot_id"],
                    "settlement_id": t["settlement_id"],
                    "evaluation_id": t["evaluation_id"],
                    "classification": EXEC_BLOCKED,
                    "canonical_score_updated": needs_daily_write and not t["score_already_identical"],
                    "settlement_created": False,
                    "evaluation_created": False,
                    "reason": "ABORTED_AFTER_PARTIAL_WRITE",
                })
        unchanged = [n for n in STORE_NAMES if after_hashes.get(n) == before_hashes.get(n)]
        marker_state = _build_refresh_marker_state(
            data_dir,
            expected_generation=expected_generation,
            before_hashes=before_hashes,
            after_hashes=after_hashes,
            partial_write=True,
        )
        partial_payload = {
            **receipt_base,
            "status": EXEC_PARTIAL_WRITE,
            "reason": "PARTIAL_WRITE",
            "error": f"{type(write_exc).__name__}: {write_exc}",
            "execution_completed": False,
            "settlement_records_created": settlements_created,
            "evaluation_rows_created": evals_created,
            "canonical_scores_updated": scores_updated,
            "already_identical_records": identical_records,
            "rejected_targets": 0,
            "conflicting_targets": 0,
            "unchanged_protected_stores": unchanged,
            "refresh_marker_state": marker_state,
            "per_target_outcomes": live_outcomes,
            "store_hashes_after": after_hashes,
            "backups_intact": backups_intact,
            "recovery_review_required": True,
            "rollback_attempted": False,
            "automatic_retry": False,
            "canonical_reconciliation": False,
            "receipt_path": str(eff_receipt),
        }
        try:
            atomic_write_json(str(eff_receipt), partial_payload)
        except OSError:
            pass
        return partial_payload

    unchanged_stores = [n for n in STORE_NAMES if after_hashes.get(n) == before_hashes.get(n)]
    marker_state = _build_refresh_marker_state(
        data_dir,
        expected_generation=expected_generation,
        before_hashes=before_hashes,
        after_hashes=after_hashes,
    )
    overall_status = (
        EXEC_CREATED
        if (scores_updated or settlements_created or evals_created)
        else EXEC_ALREADY_IDENTICAL
    )
    completed_payload = {
        **receipt_base,
        "status": overall_status,
        "reason": None,
        "finished_at": get_beijing_now().isoformat(),
        "execution_completed": True,
        "settlement_records_created": settlements_created,
        "evaluation_rows_created": evals_created,
        "canonical_scores_updated": scores_updated,
        "already_identical_records": identical_records,
        "rejected_targets": 0,
        "conflicting_targets": 0,
        "unchanged_protected_stores": unchanged_stores,
        "refresh_marker_state": marker_state,
        "per_target_outcomes": live_outcomes,
        "store_hashes_after": after_hashes,
        "receipt_path": str(eff_receipt),
        "automatic_retry": False,
        "rollback_attempted": False,
        "canonical_reconciliation": False,
    }
    atomic_write_json(str(eff_receipt), completed_payload)
    return completed_payload


def execute_historical_settlement(
    *,
    data_dir: Path,
    evidence_dir: Path,
    preview_path: Path,
    expected_preview_sha256: str,
    target_manifest_path: Path,
    expected_target_manifest_sha256: str,
    expected_generation: int,
    expected_store_hashes_path: Path,
    confirm_production_write: bool,
    code_sha: str,
    expected_code_sha: str | None = None,
    replay_manifest_path: Path | None = None,
    expected_replay_manifest_sha256: str | None = None,
    expected_target_scope: str = "BOUND_MANIFEST",
    expected_parser_version: str = PARSER_VERSION,
    cli_match_ids: list[str] | None = None,
    receipt_path: Path | None = None,
    backup_dir: Path | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """受控历史足球结算执行入口：显式门禁、全量重校验、仅写三库、绝不伪造刷新标记。"""
    root = repo_root or Path(__file__).resolve().parents[1]
    data_dir = Path(data_dir).resolve()
    evidence_dir = Path(evidence_dir).resolve()
    preview_path = Path(preview_path).resolve()
    target_manifest_path = Path(target_manifest_path).resolve()
    expected_store_hashes_path = Path(expected_store_hashes_path).resolve()

    if not confirm_production_write:
        return _blocked_exec("PRODUCTION_WRITE_CONFIRMATION_REQUIRED")
    if not config.RUNTIME_WRITES_ENABLED:
        return _blocked_exec("RUNTIME_WRITES_DISABLED")
    if not data_dir.is_dir():
        return _blocked_exec("DATA_DIR_NOT_FOUND")
    if not evidence_dir.is_dir():
        return _blocked_exec("EVIDENCE_DIR_NOT_FOUND")
    for p, err in (
        (preview_path, "PREVIEW_NOT_FOUND"),
        (target_manifest_path, "TARGET_MANIFEST_NOT_FOUND"),
        (expected_store_hashes_path, "EXPECTED_STORE_HASHES_NOT_FOUND"),
    ):
        if not p.is_file():
            return _blocked_exec(err)

    if not code_sha or code_sha == "UNKNOWN":
        return _blocked_exec("CODE_SHA_UNAVAILABLE")
    if expected_code_sha and expected_code_sha != code_sha:
        return _blocked_exec("CODE_SHA_MISMATCH", detail=f"actual={code_sha} expected={expected_code_sha}")

    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    eff_receipt = Path(receipt_path).resolve() if receipt_path else (evidence_dir / f"execution-receipt-{run_id}.json")
    eff_backup_dir = Path(backup_dir).resolve() if backup_dir else (evidence_dir / f"backups-{run_id}")
    for p in (evidence_dir, eff_receipt, eff_backup_dir):
        ok, err = _is_safe_path(p, data_dir, root)
        if not ok:
            return _blocked_exec(err or "UNSAFE_OUTPUT_PATH")
    if eff_receipt.exists():
        return _blocked_exec("RECEIPT_ALREADY_EXISTS")

    try:
        preview = _read_json_strict(preview_path)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return _blocked_exec("PREVIEW_MALFORMED", detail=str(exc))
    if not isinstance(preview, dict):
        return _blocked_exec("PREVIEW_MALFORMED")
    if preview.get("status") != "PASS":
        return _blocked_exec("PREVIEW_STATUS_NOT_PASS", detail=str(preview.get("status")))
    if preview.get("preview_grade") != "EXECUTION_GRADE" or preview.get("execution_eligible") is not True:
        return _blocked_exec(
            "PREVIEW_NOT_EXECUTION_GRADE",
            detail=f"preview_grade={preview.get('preview_grade')!r} execution_eligible={preview.get('execution_eligible')!r}",
        )
    if preview.get("unverified_evidence_paths"):
        return _blocked_exec("UNVERIFIED_EVIDENCE_IN_PREVIEW")
    if preview.get("target_scope") not in ("BOUND_MANIFEST", "BOUND_EXPLICIT_WITHIN_MANIFEST"):
        return _blocked_exec("UNBOUND_PREVIEW_REJECTED")
    if expected_target_scope and preview.get("target_scope") != expected_target_scope:
        return _blocked_exec("TARGET_SCOPE_MISMATCH")

    inner = preview.get("preview")
    if not isinstance(inner, dict):
        return _blocked_exec("PREVIEW_MALFORMED")
    if (
        inner.get("target_scope") != "BOUND"
        or inner.get("write_scope") != list(WRITE_SCOPE)
        or inner.get("canonical_reconciliation") is not False
        or inner.get("network_requests") != 0
    ):
        return _blocked_exec("PREVIEW_CONTRACT_MISMATCH")

    recomputed_preview_sha = canonical_digest(inner)
    if recomputed_preview_sha != preview.get("preview_sha256") or recomputed_preview_sha != expected_preview_sha256:
        return _blocked_exec("PREVIEW_DIGEST_MISMATCH")
    if inner.get("parser_version") != expected_parser_version:
        return _blocked_exec(
            "PARSER_VERSION_MISMATCH",
            detail=f"preview={inner.get('parser_version')!r} expected={expected_parser_version!r}",
        )
    if inner.get("generation") != expected_generation:
        return _blocked_exec("PREVIEW_GENERATION_MISMATCH")
    if _parse_aware(inner.get("source_observed_at")) is None:
        return _blocked_exec("MISSING_OBSERVATION_TIMESTAMP")

    try:
        expected_hashes_raw = _read_json_strict(expected_store_hashes_path)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return _blocked_exec("EXPECTED_STORE_HASHES_MALFORMED", detail=str(exc))
    expected_store_hashes = _extract_store_hashes(expected_hashes_raw)
    if expected_store_hashes is None:
        return _blocked_exec("INVALID_EXPECTED_STORE_HASHES")
    if inner.get("store_hashes") != expected_store_hashes:
        return _blocked_exec("PREVIEW_STORE_HASHES_MISMATCH")

    eff_replay = replay_manifest_path
    if eff_replay is None:
        candidate_manifest = evidence_dir / "manifest.json"
        if (
            candidate_manifest.is_file()
            and os.path.normcase(os.path.realpath(candidate_manifest))
            != os.path.normcase(os.path.realpath(target_manifest_path))
        ):
            eff_replay = candidate_manifest

    target_manifest, active_manifest, row_index, manifest_err = _validate_manifest_and_evidence(
        inner_preview=inner,
        target_manifest_path=target_manifest_path,
        expected_target_manifest_sha256=expected_target_manifest_sha256,
        replay_manifest_path=eff_replay,
        expected_replay_manifest_sha256=expected_replay_manifest_sha256,
        expected_parser_version=expected_parser_version,
        data_dir=data_dir,
        repo_root=root,
    )
    if manifest_err is not None or target_manifest is None or active_manifest is None:
        return manifest_err or _blocked_exec("MANIFEST_VALIDATION_FAILED")

    candidates = inner.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return _blocked_exec("NO_CANDIDATES_IN_PREVIEW")
    if len(candidates) != preview.get("target_count"):
        return _blocked_exec("TARGET_COUNT_MISMATCH")

    manifest_target_set = set(target_manifest["approved_target_match_ids"])
    preview_bound_set = set(inner.get("approved_target_match_ids") or [])
    if not preview_bound_set or not (preview_bound_set <= manifest_target_set):
        return _blocked_exec("PREVIEW_SCOPE_OUTSIDE_MANIFEST")
    if preview.get("target_scope") == "BOUND_MANIFEST" and preview_bound_set != manifest_target_set:
        return _blocked_exec("PREVIEW_MANIFEST_TARGET_SET_MISMATCH")

    cand_match_ids = [str(c.get("match_id") or "") for c in candidates]
    cand_snap_ids = [str(c.get("snapshot_id") or "") for c in candidates]
    if len(cand_match_ids) != len(set(cand_match_ids)) or len(cand_snap_ids) != len(set(cand_snap_ids)):
        return _blocked_exec("DUPLICATE_TARGET")
    if set(cand_match_ids) != set(preview.get("target_match_ids") or []):
        return _blocked_exec("TARGET_IDENTITIES_MISMATCH")
    if not (set(cand_match_ids) <= preview_bound_set and set(cand_match_ids) <= manifest_target_set):
        return _blocked_exec("OUT_OF_SCOPE_TARGET")

    if cli_match_ids:
        cli_set = {str(x).strip() for x in cli_match_ids if str(x).strip()}
        if cli_set - manifest_target_set or cli_set - preview_bound_set:
            return _blocked_exec("UNAUTHORIZED_TARGET_EXPANSION", authorized_targets=len(candidates))
        if cli_set != set(cand_match_ids):
            return _blocked_exec("TARGET_SCOPE_MISMATCH", authorized_targets=len(candidates))

    prev_data_dir = config.DATA_DIR
    config.DATA_DIR = str(data_dir)
    try:
        try:
            with acquire_refresh_lock(action="football_historical_settlement"):
                with acquire_sidecar_lock(".snapshots.lock", data_dir=str(data_dir)):
                    return _execute_in_lock(
                        data_dir=data_dir,
                        root=root,
                        run_id=run_id,
                        code_sha=code_sha,
                        expected_preview_sha256=expected_preview_sha256,
                        expected_target_manifest_sha256=expected_target_manifest_sha256,
                        expected_replay_manifest_sha256=expected_replay_manifest_sha256,
                        expected_generation=expected_generation,
                        expected_store_hashes=expected_store_hashes,
                        candidates=candidates,
                        row_index=row_index,
                        eff_receipt=eff_receipt,
                        eff_backup_dir=eff_backup_dir,
                    )
        except (RefreshBusyError, SidecarLockBusy) as lock_exc:
            return _blocked_exec(
                "REFRESH_WRITER_BUSY",
                detail=str(lock_exc),
                authorized_targets=len(candidates),
            )
    finally:
        config.DATA_DIR = prev_data_dir
